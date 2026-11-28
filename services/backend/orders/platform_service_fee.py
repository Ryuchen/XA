"""D207 accrual for verified, independently paid service settlements."""
from django.conf import settings
from django.db import DatabaseError, InterfaceError, transaction as directory_transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from console.permissions import HasConsolePerm, IsConsoleUser
from stores.context import current_database, current_store
from stores.license_status import status_for_store
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .addon_payment_models import OrderAddonPayment
from .models import Order, OrderOriginalShareTransfer, OrderPrestartHandoff, OrderStatusLog, PlatformServiceFeeAccrual
from .settlement import SettlementError


RATE_BPS = 100
POLICY_VERSION = 'SA01_ORIGINAL_PRICE_V1'


def fee_hundredths(original_hundredths, rate_bps=RATE_BPS):
    amount, remainder = divmod(original_hundredths * rate_bps, 10_000)
    if remainder:
        raise ValueError('平台服务费需要超过两位小数，须先核对精度')
    return amount


def whole_coins(hundredths):
    return hundredths // COIN_HUNDREDTHS if hundredths is not None else None


def _authorization(store, payment, settled_at):
    try:
        with directory_transaction.atomic(using='default'):
            decision = status_for_store(store, now=settled_at)
    except (DatabaseError, InterfaceError):
        return {}, 'LICENSE_UNAVAILABLE'
    except ValueError:
        return {}, 'LICENSE_UNCONFIRMED'
    terms = decision['current']
    if decision['status'] != 'ACTIVE' or not terms:
        return {}, 'LICENSE_UNCONFIRMED'
    try:
        effective_at = parse_datetime(terms['effective_at'])
    except (KeyError, TypeError, ValueError):
        return {}, 'LICENSE_UNCONFIRMED'
    if effective_at is None or timezone.is_naive(effective_at):
        return {}, 'LICENSE_UNCONFIRMED'
    if not effective_at <= payment.created_at <= settled_at:
        return terms, 'PAYMENT_OUTSIDE_LICENSE'
    return terms, ''


def _accrue(store, order, payment, settled_at, *, original, net_original, addon_settlement=None):
    prior = PlatformServiceFeeAccrual.objects.filter(payment=payment).first()
    if prior:
        if (prior.order_id != order.pk or prior.settled_at != settled_at
                or prior.addon_settlement_id != getattr(addon_settlement, 'pk', None)):
            raise SettlementError('原付款已有平台服务费凭证，须核对结算记录')
        return

    amount = None
    terms = {}
    status = PlatformServiceFeeAccrual.Status.REVIEW
    reason = ''
    if original is None:
        reason = 'ORIGINAL_PRICE_UNVERIFIED'
    elif net_original is None:
        reason = 'REFUND_BASIS_UNVERIFIED'
    elif net_original == 0:
        status, amount = PlatformServiceFeeAccrual.Status.NOT_DUE, 0
    else:
        terms, reason = _authorization(store, payment, settled_at)
        if not reason:
            try:
                amount = fee_hundredths(net_original)
                status = PlatformServiceFeeAccrual.Status.ACCRUED
            except ValueError:
                reason = 'FEE_PRECISION_UNVERIFIED'

    PlatformServiceFeeAccrual.objects.create(order=order, payment=payment, addon_settlement=addon_settlement,
        original_coin_hundredths=original, net_original_coin_hundredths=net_original,
        fee_coin_hundredths=amount, rate_bps=RATE_BPS,
        policy_version=POLICY_VERSION, settled_at=settled_at, license_reference=terms.get('id', ''),
        license_terms=terms, status=status, review_reason=reason)


def _addon_basis(payment, settled_at):
    from .addon_refund import _execution_receipt

    intent = payment.intent
    original = intent.unit_price * intent.quantity
    debit = payment.buyer_transaction
    if (not 0 < original == intent.amount or not payment.matches_buyer_debit_amount()
            or debit.created_at > settled_at or debit.order_id is not None
            or debit.tx_type != Transaction.TxType.PAY or debit.status != Transaction.Status.SUCCESS
            or debit.wallet.account_id != intent.buyer_id or debit.operator_account_id != payment.operator_id
            or debit.balance_after != debit.balance_before + debit.amount
            or debit.reversal_of_id or debit.reversals.exists()):
        return None, None
    gross = convert_coin_units(original, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    refunds = payment.refund_records.select_related('proposal', 'buyer_transaction')
    returned = 0
    for refund in refunds:
        credit = refund.buyer_transaction
        if credit.created_at > settled_at and refund.created_at > settled_at:
            continue
        if credit.created_at > settled_at or refund.created_at > settled_at:
            return gross, None
        if not _execution_receipt(refund.proposal, refund, verify_payment=False):
            return gross, None
        returned += convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)
    return gross, gross - returned if 0 <= returned <= gross else None


def _original_order_basis(order, *, deal_units=None):
    original = order.original_amount
    if deal_units is None:
        deal_units = order.amount
    if (not 0 < original == order.unit_price_snapshot * order.game_rounds
            or original - order.boss_discount - order.promo_discount - order.coupon_discount != deal_units):
        return None
    return convert_coin_units(original, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def _supported_solo_payment(order):
    return not (order.required_provider_count != 1 or order.escort_mode != Order.EscortMode.SINGLE
            or order.is_gift_snapshot or order.experience_kind or order.source_order_id
            or hasattr(order, 'reservation')
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())


def record_at_settlement(order, payment, clock, *, addon_settlement=None, negotiated_refund=None):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    store = current_store()
    if (not store or order._state.db != current_database() or payment.reversals.exists()
            or not _supported_solo_payment(order) or (order.funding_terms is not None and negotiated_refund is None)):
        return
    paid_addons = order.addon_intents.filter(payment__isnull=False)
    addon = None
    if addon_settlement is not None:
        addon = addon_settlement.payment
        if (addon.intent.order_id != order.pk or addon_settlement.settled_at != clock.at
                or not addon_settlement.precise_settlement_id
                or addon_settlement.precise_settlement.payment_id != payment.pk
                or paid_addons.exclude(payment=addon).exists()):
            raise SettlementError('加购平台服务费的原付款和结算待核对')
    elif paid_addons.exists():
        return

    original = _original_order_basis(order)
    net = original
    if negotiated_refund is not None:
        from .platform_service_fee_refunds import primary_cash_basis

        if original is not None:
            try:
                net = primary_cash_basis(payment, clock.at, original, [negotiated_refund])
            except (SettlementError, ValidationError, ValueError):
                net = None
    _accrue(store, order, payment, clock.at, original=original, net_original=net)
    if addon:
        original, net = _addon_basis(addon, clock.at)
        _accrue(store, order, addon.buyer_transaction, clock.at, original=original, net_original=net,
                addon_settlement=addon_settlement)


def _addon_fee_scope(order, addons, fees):
    from .addon_payment import verify_receipt

    plan = getattr(order, 'precise_settlement', None)
    if plan is None or plan.finalized_at != order.settled_at:
        return False
    settlements = list(plan.addon_settlements.all())
    settlement_ids = {row.payment_id: row.pk for row in settlements if row.settled_at == plan.finalized_at}
    if len(settlement_ids) != len(settlements) or set(settlement_ids) != {addon.pk for addon in addons}:
        return False
    expected = {plan.payment_id: None}
    expected.update({addon.buyer_transaction_id: settlement_ids[addon.pk] for addon in addons})
    if ({fee.payment_id: fee.addon_settlement_id for fee in fees} != expected
            or any(fee.settled_at != plan.finalized_at for fee in fees)):
        return False
    by_payment = {fee.payment_id: fee for fee in fees}
    for addon in addons:
        fee = by_payment[addon.buyer_transaction_id]
        try:
            verify_receipt(addon)
        except (SettlementError, ValidationError):
            return False
        original, net = _addon_basis(addon, plan.finalized_at)
        recorded_net = fee.net_original_coin_hundredths
        if recorded_net is None and fee.status == PlatformServiceFeeAccrual.Status.ACCRUED:
            recorded_net = fee.original_coin_hundredths  # Accruals before refund basis was saved.
        if (original, net) != (fee.original_coin_hundredths, recorded_net):
            return False
    for fee in fees:
        if fee.status == PlatformServiceFeeAccrual.Status.REVIEW:
            continue
        basis = fee.net_original_coin_hundredths
        if basis is None:
            basis = fee.original_coin_hundredths
        if (fee.policy_version != POLICY_VERSION or fee.rate_bps != RATE_BPS or basis is None
                or fee.fee_coin_hundredths is None or fee.fee_coin_hundredths * 10_000 != basis * fee.rate_bps):
            return False
    return True


class PlatformServiceFeeView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = ('order:view', 'order:platform_fee_view')

    def get(self, request, order_id):
        from .platform_service_fee_refunds import fee_after_refunds

        if not current_store() or request.account._state.db != current_database():
            raise PermissionDenied('无法核验本店订单服务费查看权限')
        order = get_object_or_404(Order, pk=order_id)
        fees = list(order.platform_service_fees.order_by('pk'))
        fee = fees[0] if fees else None
        data = {'status': 'UNVERIFIED', 'original_coins': None, 'fee_coins': None}
        amounts = {item.pk: fee_after_refunds(item) for item in fees}
        if fee:
            amount, reason = amounts[fee.pk]
            data = {'status': fee.status if amount is not None else 'REVIEW',
                    'original_coins': whole_coins(fee.original_coin_hundredths),
                    'fee_coins': whole_coins(amount), 'fee_coin_hundredths': amount,
                    'settled_at': fee.settled_at, 'payment_id': fee.payment_id, 'review_reason': reason,
                    'coin_units_per_coin': COIN_HUNDREDTHS}
        addons = list(OrderAddonPayment.objects.filter(intent__order=order).select_related(
            'intent', 'buyer_transaction__wallet')) if fees and order.settled_at else []
        if addons or any(item.addon_settlement_id is not None for item in fees):
            verified = _addon_fee_scope(order, addons, fees)
            original = (sum(item.original_coin_hundredths for item in fees)
                        if verified and all(item.original_coin_hundredths is not None for item in fees) else None)
            amount = (sum(amount for amount, _ in amounts.values())
                      if verified and all(amount is not None for amount, _ in amounts.values()) else None)
            data.update(status='REVIEW' if amount is None else 'ACCRUED', coin_units_per_coin=COIN_HUNDREDTHS,
                        original_coins=whole_coins(original), original_coin_hundredths=original,
                        fee_coins=whole_coins(amount), fee_coin_hundredths=amount,
                        review_reason=(next((reason for _, reason in amounts.values() if reason), None)
                                       if verified else 'PAYMENT_SCOPE_UNVERIFIED'),
                        items=[{'status': item.status if amounts[item.pk][0] is not None else 'REVIEW',
                                'payment_id': item.payment_id,
                                'addon_settlement_id': item.addon_settlement_id,
                                'original_coin_hundredths': item.original_coin_hundredths,
                                'net_original_coin_hundredths': item.net_original_coin_hundredths,
                                'fee_coin_hundredths': amounts[item.pk][0],
                                'fee_coins': whole_coins(amounts[item.pk][0]), 'settled_at': item.settled_at}
                               for item in fees] if verified else [])
        return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'no-store'})
