"""Append exact pre-service assignment versions without changing the paid split."""
import hashlib
import json

from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.models import Wallet

from .models import OrderPlatformSubsidy, OrderPointsFundingAllocation, OrderPrestartHandoff, OrderStatusLog, OrderTransferSeat, Reservation
from .precise_settlement_models import OrderPreciseSettlementShare
from .settlement import SettlementError, compute_provider_income
from .state_machine import IllegalTransitionError


class HandoffRequestConflict(IllegalTransitionError):
    pass


class HandoffReceiptReview(IllegalTransitionError):
    pass


def request_id_value(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise IllegalTransitionError('请提供可用于核对原改派的操作凭证')
    return value


def confirms_precise_handoff(data):
    units = data.get('coin_units_per_coin')
    return data.get('prestart_handoff') is True and type(units) is int and units == COIN_HUNDREDTHS


def fingerprint(operator_id, commands, reason):
    value = [operator_id, commands, reason]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _sources(order, plan):
    payment = plan.payment
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        sources = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise SettlementError('改派的原付款和本金来源待核对') from exc
    if (snapshot.coin_units_per_coin != COIN_HUNDREDTHS or payment.coin_units_per_coin != COIN_HUNDREDTHS
            or payment.wallet.user_id != order.customer_id or payment.amount != -plan.paid_amount
            or not sources or any(row.kind != 'PREPAID' for row in sources)):
        raise SettlementError('改派的原付款和本金来源待核对')
    return [[row.pk, row.allocation_id, row.allocation.lot_id, row.amount] for row in sources]


def _ordinary_shape(order):
    return (order.required_provider_count == 1 and order.funding_terms is None
            and order.commission_type == 'PERCENT'
            and order.settlement_mode == order.SettlementMode.REPORT_APPROVAL
            and not order.inviter_id and not order.inviter_account_id and not order.inviter_commission
            and not order.is_gift_snapshot and not order.experience_kind and not order.room_required_snapshot
            and not order.source_order_id and not order.addon_intents.filter(payment__isnull=False).exists()
            and not Reservation.objects.filter(order=order).exists()
            and not OrderPlatformSubsidy.objects.filter(order=order).exists()
            and not OrderPointsFundingAllocation.objects.filter(service_order=order).exists())


def check_new_handoff(order, plan, assignments, profile):
    from .precise_settlement import verify_plan

    if (not _ordinary_shape(order) or plan.vip_discount_terms is not None or plan.discount_terms is not None
            or profile.deposit_mode != 'CASH'
            or profile.deposit_paid < profile.effective_deposit_required
            or not Wallet.objects.filter(account_id=profile.account_id, user_id=profile.user_id,
                                          coin_units_per_coin=COIN_HUNDREDTHS, is_active=True).exists()):
        raise IllegalTransitionError('当前订单或接替陪玩的百分位改派条件待核对')
    try:
        verify_plan(order, plan, assignments)
        return _sources(order, plan)
    except SettlementError as exc:
        raise IllegalTransitionError(str(exc)) from exc


def record_version(plan, previous, incoming, handoff, seat_event, sources):
    if (incoming.commission_type != 'PERCENT' or seat_event.sequence != previous.version + 1
            or not incoming.provider_business_cycle):
        raise IllegalTransitionError('百分位改派须使用可核对的原席位和比例抽成')
    share = OrderPreciseSettlementShare.objects.create(settlement=plan, assignment=incoming,
        version=seat_event.sequence, handoff=handoff, transfer_event=seat_event, provider_id=incoming.provider_id,
        provider_account_id=incoming.provider_account_id, provider_business_cycle=incoming.provider_business_cycle,
        settlement_base=plan.paid_amount, commission_rate=incoming.commission_rate,
        provider_income=compute_provider_income(plan.paid_amount, commission_rate=incoming.commission_rate))
    handoff.new_snapshot['original_sources'] = sources
    handoff.save(update_fields=['new_snapshot'])
    return share


def _matches_snapshot(snapshot, share):
    return (isinstance(snapshot, dict) and snapshot.get('provider_account_id') == share.provider_account_id
            and snapshot.get('assignment_id') == share.assignment_id
            and snapshot.get('provider_id') == share.provider_id
            and snapshot.get('provider_business_cycle') == share.provider_business_cycle
            and snapshot.get('commission_type') == 'PERCENT' and snapshot.get('commission_rate') == share.commission_rate
            and snapshot.get('commission_fixed') == 0
            and snapshot.get('settlement_base') == convert_coin_units(share.settlement_base, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
            and snapshot.get('provider_income') == compute_provider_income(snapshot.get('settlement_base'),
                                                                         commission_rate=share.commission_rate))


def verified_versions(order, plan, assignments, shares):
    """Return the same append-only seats used by posting, display and replay."""
    handoff_count = order.prestart_handoffs.count()
    if not handoff_count and not any(share.version for share in shares):
        return None
    if (not _ordinary_shape(order) or handoff_count not in (1, 2) or len(shares) != handoff_count + 1
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).count() != handoff_count):
        raise SettlementError('百分位改派版本或原订单待核对')
    sources = _sources(order, plan)
    rows = sorted(shares, key=lambda row: row.version)
    original = rows[0]
    if (original.version or original.handoff_id or original.transfer_event_id
            or original.provider_income + plan.shop_income != plan.paid_amount):
        raise SettlementError('原百分位改派前分账待核对')
    seat = OrderTransferSeat.objects.filter(order=order, slot=1).first()
    if (not seat or order.transfer_limit_seats.count() != 1 or seat.transfer_count != handoff_count
            or seat.initial_account_id != original.provider_account_id or seat.events.count() != handoff_count):
        raise SettlementError('改派原席位计数待核对')
    by_id = {assignment.pk: assignment for assignment in assignments}
    if set(by_id) != {share.assignment_id for share in rows}:
        raise SettlementError('原订单陪玩记录与改派凭证不一致')
    for row in rows:
        if (row.settlement_base != plan.paid_amount or row.provider_income != compute_provider_income(
                row.settlement_base, commission_rate=row.commission_rate)
                or (row.provider_id, row.provider_account_id) != (
                    by_id[row.assignment_id].provider_id, by_id[row.assignment_id].provider_account_id)):
            raise SettlementError('改派对应的原金额或陪玩待核对')
    for version, (previous, current) in enumerate(zip(rows, rows[1:]), start=1):
        handoff, event = current.handoff, current.transfer_event
        if (previous.posted_at or previous.income_transaction_id or current.version != version
                or not handoff or not event or handoff.order_id != order.pk or not handoff.client_request_id
                or not handoff.request_fingerprint or event.seat_id != seat.pk or event.sequence != version
                or (event.old_account_id, event.new_account_id) != (previous.provider_account_id, current.provider_account_id)
                or (handoff.old_provider_id, handoff.new_provider_id) != (event.old_account_id, event.new_account_id)
                or handoff.request_fingerprint != fingerprint(handoff.operator_id,
                    [(event.old_account_id, event.new_account_id)], handoff.reason)
                or not plan.payment.created_at <= event.created_at <= handoff.created_at
                or (order.in_service_at and handoff.created_at > order.in_service_at)
                or not _matches_snapshot(handoff.old_snapshot, previous) or not _matches_snapshot(handoff.new_snapshot, current)
                or handoff.new_snapshot.get('original_sources') != sources):
            raise SettlementError('百分位改派时的金额、席位或原付款待核对')
    current = rows[-1]
    if (list(order.prestart_handoffs.order_by('pk').values_list('pk', flat=True)) != [row.handoff_id for row in rows[1:]]
            or seat.current_account_id != current.provider_account_id
            or [row.pk for row in assignments if not row.released_at] != [current.assignment_id]
            or any(row.pk != current.assignment_id and (row.settled_at or row.settlement_base or row.provider_income)
                   for row in assignments)):
        raise SettlementError('百分位改派的当前席位待核对')
    return rows


def receipt(plan, share):
    handoff = share.handoff
    return {'id': handoff.pk, 'order_id': handoff.order_id, 'payment_id': plan.payment_id, 'coin_units_per_coin': COIN_HUNDREDTHS,
            'client_request_id': handoff.client_request_id, 'old_provider_account_id': handoff.old_provider_id,
            'new_provider_account_id': handoff.new_provider_id, 'provider_income': share.provider_income,
            'shop_income': plan.paid_amount - share.provider_income}


def replay(order, data, commands, reason, operator):
    request_id = data.get('client_request_id')
    handoff = (OrderPrestartHandoff.objects.filter(order=order, client_request_id=request_id).first()
               if isinstance(request_id, str) and request_id else None)
    if handoff is None:
        return None
    expected = fingerprint(operator.pk, commands, reason)
    if not confirms_precise_handoff(data) or handoff.operator_id != operator.pk or handoff.request_fingerprint != expected:
        raise HandoffRequestConflict('同一改派请求凭证与原内容不一致')
    from .precise_settlement_models import OrderPreciseSettlement
    plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
    if not plan or not plan.shares.filter(handoff=handoff).exists():
        raise HandoffReceiptReview('原改派回执待核对')
    try:
        verified_versions(order, plan, list(order.providers.order_by('pk')), list(plan.shares.all()))
    except SettlementError as exc:
        raise HandoffReceiptReview(str(exc)) from exc
    return receipt(plan, plan.shares.get(handoff=handoff))
