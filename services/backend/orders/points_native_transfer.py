"""Preserve native points payment evidence across the first service transfer."""
from rest_framework.exceptions import ValidationError
from django.utils.dateparse import parse_datetime

from engagement.funding_wallet import validate_order_funding_sources
from engagement.models import PointLedger
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import OrderPointsFundingAllocation, OrderPointsRedemption
from .points_service_payment import (MARKER, NATIVE_SPLIT_MARKER, NATIVE_WALLET_MARKER, uses_native_payment,
                                     verify_native_split, verify_payment_source_units)
from .precise_settlement import _valid_credit
from .settlement import SettlementError, compute_provider_income


def eligible(order, *, refund=None):
    from .models import OrderPaidServiceScope, OrderPlatformSubsidy, ReferralRefundFunding, Reservation

    return (uses_native_payment(order) and order.funding_terms.get(NATIVE_SPLIT_MARKER) is not None
            and order.required_provider_count == 1 and order.dispatch_route == order.DispatchRoute.PUBLIC
            and order.settlement_mode == order.SettlementMode.REPORT_APPROVAL
            and (order.payment_status == order.PaymentStatus.PAID or (
                refund and refund.order_id == order.pk and (
                    (order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED and refund.amount < order.amount)
                    or (order.payment_status == order.PaymentStatus.REFUNDED and refund.amount == order.amount))))
            and order.commission_type == 'PERCENT'
            and not any((order.boss_discount, order.coupon_discount, order.promo_discount, order.inviter_id,
                         order.inviter_account_id, order.inviter_commission, order.source_order_id,
                         order.experience_kind, order.room_required_snapshot, order.game_commission_snapshot))
            and not order.is_gift_snapshot and not order.prestart_handoffs.exists()
            and not order.refund_records.exclude(pk=getattr(refund, 'pk', None)).exists()
            and not order.addon_intents.filter(payment__isnull=False).exists()
            and not OrderPointsFundingAllocation.objects.filter(redemption__order=order).exists()
            and not OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
            and not ReferralRefundFunding.objects.filter(order=order).exists()
            and not OrderPlatformSubsidy.objects.filter(order=order).exists()
            and not Reservation.objects.filter(order=order).exists()
            and OrderPaidServiceScope.objects.filter(order=order).exists())


def original_terms(order, assignment, *, original_segment=None, refund=None):
    if not eligible(order, refund=refund) or not order.business_cycle:
        raise SettlementError('该百分位积分订单的当前转单资金范围待核对')
    receipt = OrderPointsRedemption.objects.filter(order=order).select_related('payment__wallet', 'ledger').first()
    rows = list(order.funding_allocations.select_related('lot').order_by('pk'))
    if not receipt or order.funding_terms.get(MARKER) != {'receipt_id': receipt.pk}:
        raise SettlementError('百分位积分转单的原付款待核对')
    payment, points = receipt.payment, receipt.ledger
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    refunds = order.transactions.filter(tx_type=Transaction.TxType.REFUND)
    if refund is not None:
        # Recovery debits are verified against the original posting separately.
        refunds = refunds.filter(amount__gte=0).exclude(pk=refund.customer_transaction_id)
    if (not _valid_credit(payment, order_id=order.pk, amount=-paid, kind=Transaction.TxType.PAY, units=COIN_HUNDREDTHS)
            or (payment.wallet.user_id, payment.wallet.account_id) != (order.customer_id, order.customer_account_id)
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()
            or refunds.exists()
            or not receipt.discount_units or receipt.deal_units != receipt.paid_units + receipt.discount_units
            or not points or (points.order_id, points.account_id, points.kind, points.amount) != (
                order.pk, order.customer_account_id, 'ORDER_POINTS_REDEEM', -receipt.points_hundredths)
            or points.event_key != f'order:{order.pk}:points-redemption'
            or PointLedger.objects.filter(order=order, kind='ORDER_POINTS_REDEEM').exclude(pk=points.pk).exists()
            or (refund is None and any(row.refunded_amount for row in rows))):
        raise SettlementError('百分位积分转单的原本金或积分流水待核对')
    try:
        validate_order_funding_sources(order, rows)
        verify_payment_source_units(order, payment, rows)
        split = verify_native_split(order, receipt, assignment, None, original_segment=original_segment)
    except (ValidationError, ValueError) as exc:
        raise SettlementError('百分位积分转单的原本金批次或分账待核对') from exc
    return {'points_payment': order.funding_terms[NATIVE_WALLET_MARKER], 'original_split': split,
            'points_ledger_id': points.pk, 'points_hundredths': receipt.points_hundredths,
            'points_rules': [receipt.config_version, receipt.groups, receipt.group_points_hundredths,
                             receipt.group_coin_units, receipt.max_ratio_basis_points],
            'buyer_cycle': order.business_cycle,
            'payment_id': payment.pk, 'payment_at': payment.created_at.isoformat(), 'paid_amount': paid}


def remaining_principal(original, retained, incoming, rate):
    old_income = compute_provider_income(convert_coin_units(retained, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
                                         commission_rate=original['original_split']['commission_rate'])
    new_income = compute_provider_income(convert_coin_units(incoming, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
                                         commission_rate=rate)
    remaining = original['paid_amount'] - old_income - new_income
    if remaining < 0:
        raise SettlementError('转单后实付本金不足以覆盖两段陪玩收益')
    return remaining


def provider_cost(order, start, end):
    """Keep the payment estimate in its own period and recognize the transfer change once."""
    from .models import OrderSegmentSettlementManifest
    from .segment_settlement import verify_finalized
    from .points_native_transfer_refund import verify_original_locked

    proof, returned = verify_original_locked(order)
    original, transfer = proof['funding'], proof['transfer']
    if order.settled_at and order.settled_at < end:
        manifest = OrderSegmentSettlementManifest.objects.filter(order=order).first()
        if not manifest:
            raise SettlementError('百分位积分转单的已结算凭证缺失')
        verify_finalized(order, manifest)
    original_income = original['original_split']['provider_income']
    cost = original_income if start <= parse_datetime(original['payment_at']) < end else 0
    if start <= parse_datetime(transfer['transferred_at']) < end:
        cost += original['paid_amount'] - transfer['remaining_principal'] - original_income
    if returned and returned.coin_units:
        credit = returned.coin_transaction
        if start <= credit.created_at < end:
            cost -= credit.amount
    return {'provider': cost, 'coin_units_per_coin': COIN_HUNDREDTHS, 'referral': 0, 'gift_compensation': 0}
