"""Recover and verify post-closeout refunds from confirmed versioned payroll sources."""
import logging
from django.db import DatabaseError
from django.db.models import F, Q
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from orders.models import Order, OrderAddonPayment, OrderAddonRefund, OrderRefund
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .payroll_calculation import raw_to_fen
from .payroll_models import (PayrollReemploymentPlan, PayrollReemploymentRefundWaiver, PayrollRun,
                             PayrollSeparationSettlement)
from .payroll_refund_performance import addon_payment_time, card_payment_for_payroll, refund_event_time
from .payroll_refund_ledger import _line, _lock
from stores.db import transaction

logger = logging.getLogger(__name__)


def _payment(source):
    origin, source_id = source.get('origin'), source.get('id')
    if type(source_id) is not int or source_id <= 0:
        raise ValidationError('已确认工资的付款来源待核对')
    if origin == 'ORDER' and source.get('payment_source') == 'CARD_PRINCIPAL':
        order = Order.objects.filter(pk=source.get('order_id'), store_card_payment__pk=source_id).first()
        if not order:
            raise ValidationError('已确认工资原卡扣款凭证待核对')
        payment = card_payment_for_payroll(order)
        moment, amount = payment.created_at, raw_to_fen(payment.debited_hundredths, COIN_HUNDREDTHS)
        refunds = OrderRefund.objects.filter(order=order, amount__gt=0)
    elif origin == 'ORDER':
        tx = Transaction.objects.select_related('order', 'wallet').filter(pk=source_id).first()
        if (not tx or not tx.order_id or tx.order_id != source.get('order_id')
                or tx.tx_type != 'PAY' or tx.status != 'SUCCESS' or tx.amount >= 0
                or tx.reversal_of_id or tx.reversals.exists()
                or tx.wallet.account_id != tx.order.customer_account_id
                or tx.amount != -convert_coin_units(
                    tx.order.amount, LEGACY_COIN_UNITS, tx.coin_units_per_coin)
                or tx.balance_after != tx.balance_before + tx.amount):
            raise ValidationError('已确认工资主单付款凭证待核对')
        moment, amount = tx.created_at, raw_to_fen(-tx.amount, tx.coin_units_per_coin)
        refunds = OrderRefund.objects.filter(order_id=tx.order_id, amount__gt=0)
    elif origin == 'ADDON':
        payment = OrderAddonPayment.objects.select_related('intent__order', 'buyer_transaction__wallet').filter(pk=source_id).first()
        if not payment or payment.intent.order_id != source.get('order_id'):
            raise ValidationError('已确认工资加购付款凭证待核对')
        moment, amount = addon_payment_time(payment), raw_to_fen(payment.intent.amount)
        refunds = OrderAddonRefund.objects.filter(payment=payment, amount__gt=0)
    else:
        raise ValidationError('已确认工资付款类型待核对')
    if source.get('occurred_at') != moment.isoformat() or source.get('amount_fen') != amount:
        raise ValidationError('已确认工资付款快照与流水不一致')
    return refunds


def _payment_in_plan(payment, source, plan):
    moment = parse_datetime(payment.get('occurred_at', ''))
    start = parse_datetime(source.get('period_start', ''))
    end = parse_datetime(source.get('period_end', ''))
    if not moment or not start or not end or start != plan.effective_at or not start <= moment < end:
        raise ValidationError('已确认工资的付款区间待核对')
    return moment, _payment(payment)


def _first_closeout(account_id, plan, moment, refund_at):
    return PayrollSeparationSettlement.objects.filter(
        account_id=account_id, final_run__month__gte=plan.reemployment.separation.final_run.month,
        confirmed_at__gt=moment, confirmed_at__lt=refund_at).order_by('confirmed_at', 'pk').first()


def _matches_waiver(waiver, event):
    plan, settlement, run = waiver.plan, waiver.settlement, waiver.source_run
    old_entry = plan.reemployment
    account_id = settlement.account_id
    scope = plan.plan_snapshot.get('target_scope')
    if (old_entry.separation.account_id != account_id
            or scope not in ('PERSON', 'STORE')
            or not old_entry.separation.confirmed_at <= old_entry.created_at <= plan.effective_at
            or run.month > settlement.final_run.month or run.confirmed_at > settlement.confirmed_at
            or settlement.final_run.confirmed_at > settlement.confirmed_at
            or not settlement.confirmed_at < event['occurred_at'] <= waiver.created_at
            or not waiver.reason.strip()
            or _line(settlement.final_run, account_id).get('total_fen') != settlement.settled_fen):
        return False
    versions = [source for source in _line(run, account_id).get('reemployment_performance_sources', [])
                if source.get('plan_id') == plan.pk and source.get('reemployment_id') == old_entry.pk
                and source.get('plan_snapshot') == plan.plan_snapshot]
    if len(versions) != 1:
        return False
    version = versions[0]
    payments = [payment for payment in version.get('sources', []) if payment.get('kind') == 'PAYMENT'
                and payment.get('origin') == event['origin'] and payment.get('id') == waiver.source_payment_id
                and payment.get('order_id') == event['order_id']]
    if len(payments) != 1:
        return False
    payment = payments[0]
    if scope == 'PERSON' and payment.get('account_id') != account_id:
        return False
    moment, refunds = _payment_in_plan(payment, version, plan)
    if moment > run.confirmed_at or not refunds.filter(pk=event['id']).exists():
        return False
    closeout = _first_closeout(account_id, plan, moment, event['occurred_at'])
    return closeout is not None and closeout.pk == settlement.pk


def reemployment_refund_waivers(events, account_ids, *, period_end, cutoff):
    """Find employee-specific exclusions among this period's verified refund events."""
    refunds = {(event['origin'], event['id']): event for event in events
               if event['kind'] == 'REFUND' and event['amount_fen'] < 0 and event['occurred_at'] <= cutoff}
    if not refunds or not account_ids:
        return {}
    candidates = PayrollReemploymentRefundWaiver.objects.select_related(
        'plan__reemployment__separation__final_run', 'settlement__final_run', 'source_run').filter(
        Q(refund_id__in=[pk for origin, pk in refunds if origin == 'ORDER']) |
        Q(addon_refund_id__in=[pk for origin, pk in refunds if origin == 'ADDON']),
        plan__reemployment__account_id__in=account_ids,
        settlement__account_id=F('plan__reemployment__account_id'),
        settlement__reemployment__account_id=F('settlement__account_id'),
        settlement__reemployment__created_at__gte=F('settlement__confirmed_at'),
        settlement__reemployment__created_at__lt=period_end,
        settlement__reemployment__created_at__lte=cutoff,
        created_at__lte=cutoff,
    ).order_by('pk')
    results = {}
    seen = set()
    for waiver in candidates:
        key = ('ORDER', waiver.refund_id) if waiver.refund_id else ('ADDON', waiver.addon_refund_id)
        event = refunds[key]
        identity = (waiver.settlement.account_id, key)
        if identity in seen:
            continue
        try:
            matches = _matches_waiver(waiver, event)
        except (ValidationError, AttributeError, TypeError, ValueError):
            continue
        if matches:
            seen.add(identity)
            results.setdefault(waiver.settlement.account_id, []).append((waiver.pk, event))
    return results


def capture_reemployment_refund_waivers(separation):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('重入绩效免追须在工资事务内记录')
    _lock()
    count = 0
    runs = PayrollRun.objects.filter(month__lte=separation.final_run.month,
        confirmed_at__lte=separation.confirmed_at).order_by('month', 'pk')
    for run in runs:
        line = next((item for item in run.snapshot.get('lines', []) if item.get('account') == separation.account_id), None)
        if not line:
            continue
        for source in line.get('reemployment_performance_sources', []):
            plan = PayrollReemploymentPlan.objects.select_related('reemployment__separation__final_run').filter(pk=source.get('plan_id'),
                reemployment_id=source.get('reemployment_id'), reemployment__account_id=separation.account_id).first()
            if not plan or source.get('plan_snapshot') != plan.plan_snapshot:
                logger.warning('重入免追方案来源待核对 settlement_id=%s run_id=%s', separation.pk, run.pk)
                continue
            for payment in source.get('sources', []):
                if payment.get('kind') != 'PAYMENT':
                    continue
                try:
                    with transaction.atomic():
                        moment, original_refunds = _payment_in_plan(payment, source, plan)
                        refunds = list(original_refunds.order_by('pk'))
                except (ValidationError, DatabaseError, TypeError, ValueError):
                    logger.exception('重入免追付款来源待重试 settlement_id=%s run_id=%s payment_id=%s',
                                     separation.pk, run.pk, payment.get('id'))
                    continue
                for refund in refunds:
                    try:
                        with transaction.atomic():
                            refund_at = refund_event_time(refund)
                            if refund_at <= separation.confirmed_at:
                                continue
                            # A later reentry and closeout must not take ownership
                            # of an earlier employment period's confirmed sale.
                            # Use the first closeout after this source and its
                            # confirmed salary, before the actual refund event.
                            chosen = _first_closeout(separation.account_id, plan, moment, refund_at)
                            if not chosen or chosen.pk != separation.pk or chosen.confirmed_at < run.confirmed_at:
                                continue
                            field = 'addon_refund' if isinstance(refund, OrderAddonRefund) else 'refund'
                            row, created = PayrollReemploymentRefundWaiver.objects.get_or_create(plan=plan, **{field: refund},
                                defaults={'settlement': separation, 'source_run': run, 'source_payment_id': payment['id']})
                            if row.settlement_id != separation.pk or row.source_payment_id != payment['id']:
                                raise ValidationError('重入退款免追与原付款或结清不一致')
                        count += int(created)
                    except (ValidationError, DatabaseError, TypeError, ValueError):
                        logger.exception('重入免追退款来源待重试 settlement_id=%s run_id=%s refund_id=%s',
                                         separation.pk, run.pk, refund.pk)
    return count
