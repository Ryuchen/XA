"""Verified store funding for an exact, selected-source discounted payment."""
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS

from .points_funding_evidence import VerifiedOrderFunding
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError


SHORTFALL_KEY = 'discount_funding_coin_hundredths'
PRESTART_RELEASE_KEY = 'discount_funding_prestart_release_version'


class PreciseDiscountFunding(VerifiedOrderFunding):
    coin_units_per_coin = COIN_HUNDREDTHS


def recorded(order):
    return isinstance(order.funding_terms, dict) and SHORTFALL_KEY in order.funding_terms


def prestart_release_version(order):
    if not recorded(order) or PRESTART_RELEASE_KEY not in order.funding_terms:
        return None
    version = order.funding_terms[PRESTART_RELEASE_KEY]
    if type(version) is not int or version != 1:
        raise SettlementError('原补资释放版本待核对')
    return version


def allocation_started(order):
    from engagement.confirmation import aftersale_deadline
    from .models import OrderPointsFundingAllocation

    deadline = aftersale_deadline(order) if recorded(order) else None
    return bool(deadline and OrderPointsFundingAllocation.objects.filter(
        service_order_id=order.pk, created_at__gte=deadline).exists())


def supported_at_checkout(amount):
    from .points_checkout_test import ordinary_production_enabled

    return (amount > 0 and settings.PRECISE_DISCOUNT_STORE_FUNDING_ENABLED is True
            and settings.RECEIPT_USAGE_LEDGER_ENABLED is True and ordinary_production_enabled())


def required_amount(order, calculated):
    declared = order.funding_terms.get(SHORTFALL_KEY) if recorded(order) else 0
    if (type(declared) is not int or declared != calculated or declared < 0 or (recorded(order) and not declared)):
        raise SettlementError('百分位优惠订单的原补资金额待核对')
    return declared


def verified_capacity_locked(order, *, cutoff=None):
    """Verify original shared receipt usage and completed directory actions."""
    from stores.models import PlatformPointsFundingOperation
    from .points_funding_evidence import verified_order_allocations_locked

    if not transaction.get_connection().in_atomic_block or not recorded(order):
        raise PointsFundingPlanError('百分位优惠补资凭证须在本店事务内核对')
    required = order.funding_terms[SHORTFALL_KEY]
    if type(required) is not int or required <= 0:
        raise PointsFundingPlanError('原百分位补资金额待核对')
    allocations = verified_order_allocations_locked(order)
    if any(row.service_order_id != order.pk or row.redemption_id
            or row.coin_units_per_coin != COIN_HUNDREDTHS for row in allocations):
        raise PointsFundingPlanError('原补资对象待核对')
    total = sum(row.amount for row in allocations)
    if total > required:
        raise PointsFundingPlanError('补资超出原百分位缺口')
    if cutoff is not None:
        operation_ids = [UUID(hex=row.request_key[7:]) for row in allocations]
        eligible = PlatformPointsFundingOperation.objects.using('default').filter(
            pk__in=operation_ids, completed_at__lte=cutoff).count()
        if eligible != len(allocations) or any(row.created_at > cutoff for row in allocations):
            raise PointsFundingPlanError('补资到账分配完成晚于原结算')
    return PreciseDiscountFunding(required, total, required - total, total == required)


def require_verified_posting(order, *, cutoff):
    from .financial_lock import lock_existing_order_money
    from .models import Order

    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        lock_existing_order_money()
        try:
            funded = verified_capacity_locked(locked, cutoff=cutoff)
        except (PointsFundingPlanError, ValidationError) as exc:
            raise SettlementError('百分位优惠补资到账或分配凭证待核对') from exc
        if not funded.fully_funded:
            raise SettlementError('已结算的百分位优惠订单缺少足额补资凭证')


def funding_status_locked(order, *, allow_finalized):
    from .precise_settlement import verify_plan
    from .precise_settlement_models import OrderPreciseSettlement
    from .points_checkout_test import matches_simple_ordinary_funding_order

    if (not recorded(order) or not matches_simple_ordinary_funding_order(order)
            or order.status not in (order.Status.GRABBED, order.Status.IN_SERVICE, order.Status.COMPLETED)
            or order.payment_status != order.PaymentStatus.PAID or (order.settled_at and not allow_finalized)):
        raise PointsFundingPlanError('百分位优惠订单补资状态待核对')
    plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
    if not plan:
        raise PointsFundingPlanError('百分位优惠补资缺少原付款分账')
    try:
        verify_plan(order, plan, list(order.providers.order_by('pk')))
        return verified_capacity_locked(order)
    except (SettlementError, ValidationError) as exc:
        raise PointsFundingPlanError('原百分位优惠补资待核对') from exc


def allocate_precise_locked(order, *, actor, request_key, receipt_id, amount):
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_ledger import available_coin_hundredths
    from users.receipt_usage_sources import record_order_locked, verify_allocations_locked
    from .models import OrderPointsFundingAllocation

    try:
        check_allocation_ready(order)
        funding = funding_status_locked(order, allow_finalized=False)
    except (PointsFundingPlanError, SettlementError) as exc:
        raise DjangoValidationError(str(exc)) from exc
    receipt = PassRefundRepaymentReceipt.objects.select_for_update().get(pk=receipt_id)
    ledger = verify_allocations_locked(receipt.pk)
    if amount > funding.remaining or amount > available_coin_hundredths(receipt, ledger):
        raise DjangoValidationError('补资金额超出订单缺口或到账未分配金额')
    allocation = OrderPointsFundingAllocation.objects.create(
        request_key=request_key, receipt=receipt, service_order=order, amount=amount,
        coin_units_per_coin=COIN_HUNDREDTHS, allocated_by=actor)
    record_order_locked(allocation)
    verify_allocations_locked(receipt.pk)
    return allocation


def check_allocation_ready(order):
    from engagement.confirmation import aftersale_wait_elapsed, service_reports_mature
    from wallet.settlement_clocks import require_clock
    from .service_settlement import legacy_report_clock_chain_enabled, verify_legacy_service_reports

    if (prestart_release_version(order) and order.status == order.Status.GRABBED
            and not order.in_service_at and not order.settled_at
            and not order.status_logs.filter(action='START').exists()
            and not order.work_stints.filter(started_at__isnull=False).exists()):
        return
    clock = require_clock()
    if (order.status != order.Status.COMPLETED or order.settled_at
            or order.aftersales.filter(status='OPEN').exists() or not aftersale_wait_elapsed(order)
            or not aftersale_wait_elapsed(order, clock=clock)):
        raise PointsFundingPlanError('须待履约、售后和报单完成后分配该笔百分位补资')
    if not legacy_report_clock_chain_enabled(order) or not service_reports_mature(order, clock=clock):
        raise PointsFundingPlanError('报单尚未达到收益成熟时点或缺少原时钟凭证')
    try:
        verify_legacy_service_reports(order, clock, require_approved=True)
    except SettlementError as exc:
        raise PointsFundingPlanError('补资须核对原审批报单及成熟时间') from exc
