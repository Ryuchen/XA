"""D207 fee adjustments, sourced from already authorized refund receipts."""
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.context import current_database
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderAddonRefund, PlatformServiceFeeAccrual, PlatformServiceFeeReversal
from .settlement import SettlementError


def _hundredths(amount, units):
    return convert_coin_units(amount, units, COIN_HUNDREDTHS)


def _refund_source(fee):
    if fee.addon_settlement_id:
        addon = fee.addon_settlement.payment
        if addon.buyer_transaction_id != fee.payment_id or addon.intent.order_id != fee.order_id:
            raise ValueError('加购退款与原计提付款不符')
        return 'addon_refund', addon.refund_records.exclude(
            buyer_transaction__created_at__lte=fee.settled_at, created_at__lte=fee.settled_at
        ).select_related('buyer_transaction', 'proposal', 'payment')
    return 'order_refund', fee.order.refund_records.select_related('customer_transaction', 'order')


def _adjustment_facts(fee, refunds):
    from console.payroll_refund_performance import verify_addon_refund_wallet_event, verify_refund_wallet_event
    from .platform_service_fee import _addon_basis, _original_order_basis, fee_hundredths

    gross = fee.original_coin_hundredths
    basis = fee.net_original_coin_hundredths if fee.net_original_coin_hundredths is not None else gross
    retained = fee.fee_coin_hundredths
    payment = fee.payment
    if (fee.status != PlatformServiceFeeAccrual.Status.ACCRUED or gross is None or basis is None
            or retained is None or not 0 < fee.rate_bps <= 10_000 or fee.settled_at != fee.order.settled_at
            or fee_hundredths(basis, fee.rate_bps) != retained or payment.amount >= 0
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.created_at > fee.settled_at or payment.reversal_of_id or payment.reversals.exists()
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.wallet.account_id != fee.order.customer_account_id):
        raise ValueError('原计提或付款凭证待核对')
    paid = _hundredths(-payment.amount, payment.coin_units_per_coin)
    if fee.addon_settlement_id:
        addon_settlement = fee.addon_settlement
        if (addon_settlement.settled_at != fee.settled_at
                or _addon_basis(addon_settlement.payment, fee.settled_at) != (gross, basis) or gross != paid):
            raise ValueError('加购原计提基数待核对')
    elif (payment.order_id != fee.order_id or paid != _hundredths(fee.order.amount, LEGACY_COIN_UNITS)
            or gross != _original_order_basis(fee.order) or basis != gross or hasattr(fee.order, 'points_redemption')):
        raise ValueError('主单原付款或原计提基数待核对')

    events = []
    for refund in refunds:
        addon = isinstance(refund, OrderAddonRefund)
        if addon:
            credit = verify_addon_refund_wallet_event(refund)
            if credit.created_at <= fee.settled_at or refund.created_at <= fee.settled_at:
                raise ValueError('加购原返款与退款记录跨越结算时点')
        else:
            if not refund.customer_transaction_id:
                raise ValueError('退款缺少原返款关联')
            credit = verify_refund_wallet_event(refund)
            if credit.pk != refund.customer_transaction_id:
                raise ValueError('退款返款关联不唯一')
        if (credit.wallet_id != payment.wallet_id or credit.created_at < fee.settled_at
                or refund.created_at < fee.settled_at):
            raise ValueError('原退款金额或结算次序待核对')
        events.append((credit.created_at, credit.pk, refund.pk, credit))

    returned = gross - basis if fee.addon_settlement_id else 0
    facts = {}
    for at, _, refund_id, credit in sorted(events):
        returned += _hundredths(credit.amount, credit.coin_units_per_coin)
        if returned > paid or returned > gross:
            raise ValueError('累计原返款超过实付或原价待核对')
        net = 0 if returned == paid else gross - returned
        next_fee = fee_hundredths(net, fee.rate_bps)
        facts[refund_id] = {'refund_transaction_id': credit.pk, 'refunded_at': at,
            'refund_month': timezone.localdate(at, timezone.get_default_timezone()).replace(day=1),
            'net_original_coin_hundredths': net, 'retained_fee_coin_hundredths': next_fee,
            'reversed_fee_coin_hundredths': retained - next_fee}
        retained = next_fee
    return facts


def _verified_history(fee, *, pending_refund_id=None):
    source, query = _refund_source(fee)
    refunds = list(query)
    if source == 'order_refund':
        actual = set(fee.order.transactions.filter(
            tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS, amount__gt=0
        ).values_list('pk', flat=True))
        if actual != {refund.customer_transaction_id for refund in refunds}:
            raise ValueError('主单实退流水与原退款凭证不完整')
    rows = list(fee.reversals.all())
    if not refunds and not rows:
        return {}, True
    facts = _adjustment_facts(fee, refunds)
    recorded = {
        getattr(row, f'{source}_id'): {key: getattr(row, key) for key in event}
        for row in rows
        if (event := facts.get(getattr(row, f'{source}_id'))) and not row.review_reason
    }
    expected = {refund_id: event for refund_id, event in facts.items() if refund_id != pending_refund_id}
    return facts, len(recorded) == len(rows) and recorded == expected


def record_after_refund(refund):
    """Called after real asset posting under the order and money locks."""
    if refund._state.db != current_database():
        return
    scope = PlatformServiceFeeAccrual.objects.select_for_update().filter(order_id=refund.order_id)
    if isinstance(refund, OrderAddonRefund):
        scope = scope.filter(addon_settlement__payment_id=refund.payment_id)
        source, credit = 'addon_refund', refund.buyer_transaction
    else:
        scope = scope.filter(addon_settlement__isnull=True)
        source, credit = 'order_refund', refund.customer_transaction
    fee = scope.first()
    if fee is None or (fee.addon_settlement_id and credit and credit.created_at <= fee.settled_at
                       and refund.created_at <= fee.settled_at):
        return
    identity = {f'{source}_id': refund.pk}
    if PlatformServiceFeeReversal.objects.filter(**identity).exists():
        return
    try:
        facts, complete = _verified_history(fee, pending_refund_id=refund.pk)
        details = facts.get(refund.pk) if complete else None
    except (SettlementError, ValidationError, ValueError):
        details = None
    PlatformServiceFeeReversal.objects.create(accrual=fee, **identity,
        **(details or {'review_reason': 'REFUND_EVIDENCE_UNVERIFIED'}))


def fee_after_refunds(fee):
    try:
        facts, complete = _verified_history(fee)
    except (SettlementError, ValidationError, ValueError):
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    if not complete:
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    if facts:
        return next(reversed(facts.values()))['retained_fee_coin_hundredths'], None
    return fee.fee_coin_hundredths, fee.review_reason or None
