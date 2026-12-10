"""Recover notifications for actual parked-pool disqualifications."""
import logging

from django.conf import settings
from django.utils import timezone
from stores.db import transaction

from .delivery import (
    DeliveryDecision,
    account_matches_cycle,
    deliver_delivery_record,
    deliver_intent_batch,
)

log = logging.getLogger(__name__)


def _recovery_enabled():
    return (getattr(settings, 'GRAB_RESULT_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))


def _record(order, source, people, kind):
    from .grab_cycle import schedule
    title = '本次抢单未成功'
    preview = f'「{order.service_name_snapshot}」接单资格已变化'
    if not _recovery_enabled():
        for account_id, cycle in people:
            schedule(account_id=account_id, cycle=cycle, title=title, preview=preview, order_id=order.pk)
        return
    source.disqualification_notice_intents = [
        {'account_id': account_id, 'business_cycle': cycle, 'title': title, 'preview': preview}
        for account_id, cycle in people]
    source.save(update_fields=['disqualification_notice_intents'])
    transaction.on_commit(lambda: deliver(kind, source.pk), robust=True)


def record_single(order, admission):
    from .grab_cycle import receipt_cycle
    cycle = receipt_cycle(admission.receipt, admission.account_id, round_id=admission.round_id, kind='SINGLE')
    _record(order, admission, [(admission.account_id, cycle)], 'single')


def record_team(order, team):
    from .grab_cycle import team_cycle
    _record(order, team, [(account_id, team_cycle(team, account_id))
                          for account_id in (team.captain_id, team.partner_id)], 'team')


def _source(kind):
    from orders.models import OrderGrabSingleAdmission, OrderGrabTeamDraft
    return {'single': OrderGrabSingleAdmission, 'team': OrderGrabTeamDraft}[kind]


def _deliver_one(kind, source_id, position, intent):
    from club_accounts.models import ClubAccount
    from .grab_cycle import receipt_cycle, team_cycle
    from .models import GrabDisqualificationNoticeBatch, GrabDisqualificationNoticeDelivery

    def lock_and_get_or_create():
        account_id = intent.get('account_id') if isinstance(intent, dict) else None
        account = (ClubAccount.objects.select_for_update().filter(pk=account_id).first()
                   if type(account_id) is int and account_id > 0 else None)
        source = _source(kind).objects.select_for_update().select_related('round__pool__order').filter(
            pk=source_id, status='DISQUALIFIED').first()
        if (not source or not isinstance(source.disqualification_notice_intents, list)
                or position >= len(source.disqualification_notice_intents)
                or source.disqualification_notice_intents[position] != intent):
            return None, False, None
        batch, _ = GrabDisqualificationNoticeBatch.objects.get_or_create(
            **{kind if kind == 'team' else 'admission': source})
        delivery, created = GrabDisqualificationNoticeDelivery.objects.get_or_create(batch=batch, position=position)
        return delivery, created, (account_id, account, source)

    def evaluate(ctx):
        account_id, account, source = ctx
        cycle = intent.get('business_cycle') if isinstance(intent, dict) else None
        if kind == 'single':
            source_ok = (source.phase == 'PARKED' and source.account_id == account_id
                         and receipt_cycle(source.receipt, account_id, round_id=source.round_id, kind='SINGLE') == cycle)
        else:
            source_ok = (account_id in (source.captain_id, source.partner_id)
                         and team_cycle(source, account_id) == cycle)
        if not source_ok or not account_matches_cycle(account, cycle, account_type='PROVIDER'):
            return DeliveryDecision.skip('原抢单来源不可核验或收件账号周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='ORDER',
            title=str(intent.get('title', '')),
            preview=str(intent.get('preview', '')),
            related_order_id=source.round.pool.order_id,
        )

    deliver_delivery_record(lock_and_get_or_create=lock_and_get_or_create, evaluate=evaluate)


def deliver(kind, source_id):
    from .models import GrabDisqualificationNoticeBatch, GrabDisqualificationNoticeDelivery
    source = _source(kind).objects.filter(pk=source_id, status='DISQUALIFIED').first()
    intents = source.disqualification_notice_intents if source else None

    def finalize_batch():
        locked = _source(kind).objects.select_for_update().filter(pk=source_id, status='DISQUALIFIED').first()
        if not locked or locked.disqualification_notice_intents != intents:
            return
        batch = GrabDisqualificationNoticeBatch.objects.filter(
            **{kind if kind == 'team' else 'admission': locked}).first()
        if batch and set(GrabDisqualificationNoticeDelivery.objects.filter(batch=batch).values_list(
                'position', flat=True)) == set(range(len(intents))):
            batch.completed_at = timezone.now()
            batch.save(update_fields=['completed_at'])

    deliver_intent_batch(
        intents=intents,
        deliver_item=lambda position, intent: _deliver_one(kind, source_id, position, intent),
        finalize_batch=finalize_batch,
        logger=log,
        item_error_message='抢单失格通知待恢复 kind=%s source=%s position=%s',
        item_error_args=lambda position, _intent: (kind, source_id, position),
        batch_error_message='抢单失格通知批次待恢复 kind=%s source=%s',
        batch_error_args=(kind, source_id),
    )
