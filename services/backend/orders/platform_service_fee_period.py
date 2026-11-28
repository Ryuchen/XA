"""Store service fee reconciliation by original charge and actual refund period."""
from calendar import monthrange
from contextlib import nullcontext
from datetime import datetime, time, timedelta

from django.db.models import F, Prefetch, Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from console.permissions import HasConsolePerm, IsConsoleUser
from stores.context import current_database, current_store
from stores.db import connection
from wallet.book_snapshot import read_wallet_book
from wallet.models import Transaction

from .models import Order, OrderAddonPayment, OrderAddonRefund, OrderRefund, PlatformServiceFeeAccrual, PlatformServiceFeeReversal
from .platform_service_fee import (
    COIN_HUNDREDTHS, POLICY_VERSION, RATE_BPS, _addon_fee_scope, _original_order_basis, fee_hundredths, whole_coins,
)
from .platform_service_fee_refunds import _verified_history, primary_cash_basis
from .settlement import SettlementError


def _accrued_amount(fee):
    from .platform_service_fee_points import fee_for_settled_points

    if (fee.status == PlatformServiceFeeAccrual.Status.REVIEW or fee.fee_coin_hundredths is None
            or fee.settled_at != fee.order.settled_at
            or fee.policy_version != POLICY_VERSION or fee.rate_bps != RATE_BPS):
        return None
    recorded_basis = fee.net_original_coin_hundredths
    if recorded_basis is None:
        recorded_basis = fee.original_coin_hundredths
    if not fee.addon_settlement_id and fee.payment.order_id == fee.order_id:
        if hasattr(fee.order, 'points_redemption'):
            return fee_for_settled_points(fee)[0]
        original = _original_order_basis(fee.order)
        if original is None or fee.original_coin_hundredths != original:
            return None
        before = list(fee.order.refund_records.filter(
            Q(created_at__lte=fee.settled_at) | Q(customer_transaction__created_at__lte=fee.settled_at)))
        credit_ids = set(fee.order.transactions.filter(tx_type=Transaction.TxType.REFUND,
            status=Transaction.Status.SUCCESS, amount__gt=0, created_at__lte=fee.settled_at).values_list('pk', flat=True))
        if credit_ids != {refund.customer_transaction_id for refund in before}:
            return None
        basis = primary_cash_basis(fee.payment, fee.settled_at, original, before)
    else:
        basis = recorded_basis
    if basis is None or basis != recorded_basis:
        return None
    return fee.fee_coin_hundredths if fee_hundredths(basis, fee.rate_bps) == fee.fee_coin_hundredths else None


def _charge_for_order(order, fees, start, end):
    payments = set(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
        reversal_of__isnull=True, amount__lt=0).values_list('pk', flat=True))
    addons = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent', 'buyer_transaction__wallet'))
    expected = payments | {addon.buyer_transaction_id for addon in addons}
    if (len(payments) != 1 or expected != {fee.payment_id for fee in fees}
            or any(not start <= fee.settled_at < end for fee in fees)
            or (addons and not _addon_fee_scope(order, addons, fees))):
        return None
    amounts = [_accrued_amount(fee) for fee in fees]
    return sum(amounts) if all(amount is not None for amount in amounts) else None


def _settled_service_orders():
    return Order.objects.filter(
        settled_at__isnull=False, amount__gt=0, is_gift_snapshot=False, direct_payment__isnull=True,
    )


def _late_return_events(service, start, end):
    cash = Transaction.objects.filter(order__in=service, tx_type=Transaction.TxType.REFUND,
        status=Transaction.Status.SUCCESS, amount__gt=0, created_at__gte=start, created_at__lt=end,
        created_at__gt=F('order__settled_at'))
    main = OrderRefund.objects.filter(order__in=service).filter(
        Q(created_at__gte=start, created_at__lt=end, created_at__gt=F('order__settled_at'))
        | Q(customer_transaction__created_at__gte=start, customer_transaction__created_at__lt=end,
            customer_transaction__created_at__gt=F('order__settled_at'))
    ).exclude(customer_transaction__order_id=F('order_id'), customer_transaction__status=Transaction.Status.SUCCESS,
              customer_transaction__tx_type=Transaction.TxType.REFUND, customer_transaction__amount__gt=0,
              customer_transaction__created_at__gt=F('order__settled_at'), created_at__gt=F('order__settled_at'))
    addon = OrderAddonRefund.objects.filter(order__in=service, buyer_transaction__created_at__gte=start,
        buyer_transaction__created_at__lt=end, buyer_transaction__created_at__gt=F('order__settled_at'))
    addon_review = OrderAddonRefund.objects.filter(order__in=service).filter(
        Q(created_at__gte=start, created_at__lt=end, created_at__gt=F('order__settled_at'))
        | Q(buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end,
            buyer_transaction__created_at__gt=F('order__settled_at'))
    ).exclude(buyer_transaction__order_id__isnull=True, buyer_transaction__status=Transaction.Status.SUCCESS,
              buyer_transaction__tx_type=Transaction.TxType.REFUND, buyer_transaction__amount__gt=0,
              buyer_transaction__created_at__gt=F('order__settled_at'), created_at__gt=F('order__settled_at'))
    return (list(cash.order_by('pk').values_list('order_id', 'pk', 'created_at', 'amount', 'coin_units_per_coin')),
            list(main.order_by('pk').values_list('order_id', 'pk', 'created_at', 'customer_transaction_id')),
            list(addon.order_by('pk').values_list('order_id', 'pk', 'buyer_transaction_id',
                'buyer_transaction__created_at', 'buyer_transaction__amount', 'buyer_transaction__coin_units_per_coin')),
            list(addon_review.order_by('pk').values_list('order_id', 'pk', 'created_at', 'buyer_transaction_id')))


def _period_candidates(complete_months, start, end):
    snapshot = (read_wallet_book() if connection.vendor == 'mysql' and not connection.in_atomic_block
                and connection.get_autocommit() else nullcontext())
    with snapshot:
        settled = _settled_service_orders()
        charges = list(settled.filter(settled_at__gte=start, settled_at__lt=end).order_by('pk')
                       .values_list('pk', 'settled_at'))
        recorded = list(PlatformServiceFeeAccrual.objects.filter(settled_at__gte=start, settled_at__lt=end)
                        .order_by('pk').values_list('order_id', 'pk', 'settled_at', 'fee_coin_hundredths'))
        late = _late_return_events(settled, start, end)
        adjustments = list(PlatformServiceFeeReversal.objects.filter(
            Q(refund_month__in=complete_months) | Q(refunded_at__gte=start, refunded_at__lt=end)
        ).order_by('pk').values_list('accrual__order_id', 'pk', 'refund_month', 'refunded_at',
                                    'reversed_fee_coin_hundredths'))
    charge_orders = {row[0] for row in charges} | {row[0] for row in recorded}
    returned_orders = {row[0] for events in (*late, adjustments) for row in events}
    refund_review_orders = {row[0] for events in (late[1], late[3]) for row in events}
    return charge_orders, returned_orders, refund_review_orders, (charges, recorded, late, adjustments)


def _reversed_in_period(order, fees, start, end):
    main_credits = order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS,
        amount__gt=0, created_at__gte=start, created_at__lt=end, created_at__gt=order.settled_at)
    addon_credits = order.addon_refunds.filter(
        buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end,
        buyer_transaction__created_at__gt=order.settled_at)
    expected_ids = (set(main_credits.values_list('pk', flat=True))
                    | set(addon_credits.values_list('buyer_transaction_id', flat=True)))
    amounts = []
    verified_ids = set()
    for fee in fees:
        if not fee.addon_settlement_id and fee.payment.order_id is None:
            continue  # There is no settled add-on charge to adjust.
        facts, complete = _verified_history(fee, cutoff=end)
        if not complete:
            return None
        for event in facts.values():
            if start <= event['refunded_at'] < end:
                amounts.append(event['reversed_fee_coin_hundredths'])
                verified_ids.add(event['refund_transaction_id'])
    return sum(amounts) if amounts and verified_ids == expected_ids else None


def _fee_totals(start, end, complete_months):
    charge_orders, returned_orders, refund_review_orders, inventory = _period_candidates(complete_months, start, end)

    fees = PlatformServiceFeeAccrual.objects.select_related('payment').order_by('pk')
    orders = Order.objects.filter(pk__in=charge_orders | returned_orders).prefetch_related(
        Prefetch('platform_service_fees', queryset=fees))
    accrued = reversed_amount = 0
    pending_charges, pending_returns = [], list(refund_review_orders)
    for order in orders:
        entries = list(order.platform_service_fees.all())
        if order.pk in charge_orders:
            try:
                amount = _charge_for_order(order, entries, start, end)
            except (SettlementError, ValidationError, ValueError):
                amount = None
            if amount is None:
                pending_charges.append(order.pk)
            else:
                accrued += amount
        if order.pk in returned_orders and order.pk not in refund_review_orders:
            try:
                amount = _reversed_in_period(order, entries, start, end)
            except (SettlementError, ValidationError, ValueError):
                amount = None
            if amount is None:
                pending_returns.append(order.pk)
            else:
                reversed_amount += amount
    current_charges, current_returns, _, current_inventory = _period_candidates(complete_months, start, end)
    changed = inventory != current_inventory
    if changed:
        pending_charges = sorted(charge_orders | current_charges)
        pending_returns = sorted(returned_orders | current_returns)
    net = accrued - reversed_amount if not changed and not pending_charges and not pending_returns else None
    return {
        'status': 'VERIFIED' if net is not None else 'REVIEW',
        'coin_units_per_coin': COIN_HUNDREDTHS,
        'accrued_coin_hundredths': accrued if not changed and not pending_charges else None,
        'reversed_coin_hundredths': reversed_amount if not changed and not pending_returns else None,
        'accrued_coins': whole_coins(accrued) if not changed and not pending_charges else None,
        'reversed_coins': whole_coins(reversed_amount) if not changed and not pending_returns else None,
        'verified_accrued_coin_hundredths': accrued if not changed else None,
        'verified_reversed_coin_hundredths': reversed_amount if not changed else None,
        'net_coin_hundredths': net, 'net_coins': whole_coins(net),
        'pending_accrual_order_ids': sorted(pending_charges), 'pending_refund_order_ids': sorted(pending_returns),
        'snapshot_changed': changed,
    }


def fee_period(month):
    from console.payroll_calculation import month_bounds

    with timezone.override(timezone.get_default_timezone()):
        start, end = month_bounds(month)
    return {'month': month.strftime('%Y-%m'), **_fee_totals(start, end, (month,))}


def fee_date_range(first, last):
    zone = timezone.get_default_timezone()
    start = timezone.make_aware(datetime.combine(first, time.min), zone)
    end = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min), zone)
    complete_months = []
    month = first.replace(day=1)
    while month <= last:
        month_last = month.replace(day=monthrange(month.year, month.month)[1])
        if first <= month and month_last <= last:
            complete_months.append(month)
        if month_last >= last:
            break
        month = month_last + timedelta(days=1)
    return _fee_totals(start, end, complete_months)


class PlatformServiceFeePeriodView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = ('order:view', 'order:platform_fee_view')

    def get(self, request):
        from console.payroll_calculation import parse_month

        if not current_store() or request.account._state.db != current_database():
            raise PermissionDenied('无法核验本店平台服务费查看权限')
        month = parse_month(request.query_params.get('month'))
        return Response({'code': 0, 'data': fee_period(month)}, headers={'Cache-Control': 'no-store'})
