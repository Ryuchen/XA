"""D207 accrual for verified, independently paid service settlements."""
from django.conf import settings
from django.db import DatabaseError, InterfaceError, transaction as directory_transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from console.permissions import HasConsolePerm, IsConsoleUser
from stores.context import current_database, current_store
from stores.license_status import status_for_store

from .addon_payment_models import OrderAddonPayment
from .models import Order, OrderOriginalShareTransfer, OrderPrestartHandoff, OrderStatusLog, PlatformServiceFeeAccrual
from .settlement import SettlementError


RATE_BPS = 100
POLICY_VERSION = 'SA01_ORIGINAL_PRICE_V1'
COIN_HUNDREDTHS = 100
HUNDREDTHS_PER_LEGACY_UNIT = 10


def fee_hundredths(original_hundredths):
    amount, remainder = divmod(original_hundredths * RATE_BPS, 10_000)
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


def _accrue(store, order, payment, clock, *, original, addon_settlement=None):
    prior = PlatformServiceFeeAccrual.objects.filter(payment=payment).first()
    if prior:
        if (prior.order_id != order.pk or prior.settled_at != clock.at
                or prior.addon_settlement_id != getattr(addon_settlement, 'pk', None)):
            raise SettlementError('原付款已有平台服务费凭证，须核对结算记录')
        return

    basis = None
    amount = None
    terms = {}
    reason = 'ORIGINAL_PRICE_UNVERIFIED'
    if original is not None:
        basis = original * HUNDREDTHS_PER_LEGACY_UNIT
        terms, reason = _authorization(store, payment, clock.at)
        if not reason:
            try:
                amount = fee_hundredths(basis)
            except ValueError:
                reason = 'FEE_PRECISION_UNVERIFIED'

    PlatformServiceFeeAccrual.objects.create(order=order, payment=payment, addon_settlement=addon_settlement,
        original_coin_hundredths=basis, fee_coin_hundredths=amount, rate_bps=RATE_BPS,
        policy_version=POLICY_VERSION, settled_at=clock.at, license_reference=terms.get('id', ''),
        license_terms=terms, status='REVIEW' if reason else 'ACCRUED', review_reason=reason)


def record_at_settlement(order, payment, clock, *, addon_settlement=None):
    if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        return
    store = current_store()
    if not store or order._state.db != current_database() or payment.reversals.exists():
        return
    if (order.required_provider_count != 1 or order.escort_mode != Order.EscortMode.SINGLE
            or order.is_gift_snapshot or order.experience_kind or order.source_order_id or order.funding_terms is not None
            or hasattr(order, 'reservation')
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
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

    original = order.original_amount
    if (not 0 < original == order.unit_price_snapshot * order.game_rounds
            or original - order.boss_discount - order.promo_discount - order.coupon_discount != order.amount):
        original = None
    _accrue(store, order, payment, clock, original=original)
    if addon and not addon.refund_records.exists():
        original = addon.intent.unit_price * addon.intent.quantity
        if not 0 < original == addon.intent.amount or not addon.matches_buyer_debit_amount():
            original = None
        _accrue(store, order, addon.buyer_transaction, clock, original=original, addon_settlement=addon_settlement)


def _addon_fee_scope(order, addons, fees):
    plan = getattr(order, 'precise_settlement', None)
    if plan is None or plan.finalized_at != order.settled_at:
        return False
    settlements = list(plan.addon_settlements.all())
    settlement_ids = {row.payment_id: row.pk for row in settlements if row.settled_at == plan.finalized_at}
    if len(settlement_ids) != len(settlements) or set(settlement_ids) != {addon.pk for addon in addons}:
        return False
    expected = {plan.payment_id: None}
    expected.update({addon.buyer_transaction_id: settlement_ids[addon.pk] for addon in addons
                     if not addon.refund_records.filter(created_at__lte=plan.finalized_at).exists()})
    return ({fee.payment_id: fee.addon_settlement_id for fee in fees} == expected
            and all(fee.settled_at == plan.finalized_at for fee in fees))


class PlatformServiceFeeView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = ('order:view', 'order:platform_fee_view')

    def get(self, request, order_id):
        if not current_store() or request.account._state.db != current_database():
            raise PermissionDenied('无法核验本店订单服务费查看权限')
        order = get_object_or_404(Order, pk=order_id)
        fees = list(order.platform_service_fees.order_by('pk'))
        fee = fees[0] if fees else None
        data = {'status': 'UNVERIFIED', 'original_coins': None, 'fee_coins': None}
        if fee is not None:
            data = {'status': fee.status, 'original_coins': whole_coins(fee.original_coin_hundredths),
                    'fee_coins': whole_coins(fee.fee_coin_hundredths), 'settled_at': fee.settled_at,
                    'payment_id': fee.payment_id, 'review_reason': fee.review_reason or None}
        addons = list(OrderAddonPayment.objects.filter(intent__order=order)) if fees and order.settled_at else []
        if addons or any(item.addon_settlement_id is not None for item in fees):
            verified = _addon_fee_scope(order, addons, fees)
            original = (sum(item.original_coin_hundredths for item in fees)
                        if verified and all(item.original_coin_hundredths is not None for item in fees) else None)
            amount = (sum(item.fee_coin_hundredths for item in fees)
                      if verified and all(item.status == PlatformServiceFeeAccrual.Status.ACCRUED
                                          and item.fee_coin_hundredths is not None for item in fees) else None)
            data.update(status='REVIEW' if amount is None else 'ACCRUED', coin_units_per_coin=COIN_HUNDREDTHS,
                        original_coins=whole_coins(original), original_coin_hundredths=original,
                        fee_coins=whole_coins(amount), fee_coin_hundredths=amount,
                        review_reason=(next((item.review_reason for item in fees if item.review_reason), None)
                                       if verified else 'PAYMENT_SCOPE_UNVERIFIED'),
                        items=[{'status': item.status, 'payment_id': item.payment_id,
                                'addon_settlement_id': item.addon_settlement_id,
                                'original_coin_hundredths': item.original_coin_hundredths,
                                'fee_coin_hundredths': item.fee_coin_hundredths,
                                'fee_coins': whole_coins(item.fee_coin_hundredths), 'settled_at': item.settled_at}
                               for item in fees])
        return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'no-store'})
