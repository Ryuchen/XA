"""Release discounted orders' reserved receipt capacity after verified full returns."""
from uuid import UUID

from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS

from .models import NegotiationExecution, Order, OrderPointsFundingAction, OrderPreciseFundingRelease
from .points_funding_plan import PointsFundingPlanError
from .precise_discount import prestart_return_credit
from .precise_discount_funding import PreciseDiscountFunding, SHORTFALL_KEY, prestart_release_version, recorded
from .settlement import SettlementError


SNAPSHOT_KEY = 'precise_prestart_funding_release'
SALT = 'orders.precise-prestart-funding-release.v1'


def cancelled(order):
    return (recorded(order) and order.status == Order.Status.CANCELLED
            and order.payment_status == Order.PaymentStatus.REFUNDED and not order.in_service_at)


def negotiated_full(order):
    return (recorded(order) and order.status == Order.Status.COMPLETED and bool(order.in_service_at)
            and order.payment_status == Order.PaymentStatus.REFUNDED)


def _returned_credit(order, refund):
    if negotiated_full(order):
        from .precise_negotiation import verify_mixed_full_origin

        execution = NegotiationExecution.objects.filter(refund=refund, proposal__case__order=order,
            termination_processed_at__isnull=False).select_related('proposal__case', 'customer_transaction').first()
        if not execution or not order.refunded_at:
            raise SettlementError('补资释放缺少原协商全退凭证')
        try:
            credit = verify_mixed_full_origin(execution)
        except (ValidationError, ValueError) as exc:
            raise SettlementError('原协商全退凭证待核对') from exc
        if not credit.created_at <= order.refunded_at <= execution.termination_processed_at:
            raise SettlementError('补资释放与原协商时点待核对')
        return credit
    credit = prestart_return_credit(order, refund)
    if (not cancelled(order) or not credit or not refund.operator_account_id
            or not order.status_logs.filter(action='REFUND', from_status=Order.Status.GRABBED,
                to_status=Order.Status.CANCELLED, operator_id=refund.operator_id,
                operator_account_id=refund.operator_account_id, reason=refund.reason,
                created_at__gte=order.refunded_at).exists()):
        raise SettlementError('补资释放缺少原开工前全退凭证')
    return credit


def permits_history(order):
    if not (cancelled(order) or negotiated_full(order)) or not transaction.get_connection().in_atomic_block:
        return False
    refund = order.refund_records.select_related('customer_transaction').first()
    if not refund:
        return False
    try:
        _returned_credit(order, refund)
    except SettlementError:
        return False
    return True


def _original_allocations(order):
    from .points_funding_evidence import verified_order_allocations_locked

    try:
        rows = verified_order_allocations_locked(order)
    except (PointsFundingPlanError, DjangoValidationError, ValidationError) as exc:
        raise SettlementError('原订单补资分配待核对') from exc
    required = order.funding_terms.get(SHORTFALL_KEY)
    if (type(required) is not int or required <= 0
            or any(row.service_order_id != order.pk or row.redemption_id
                   or row.coin_units_per_coin != COIN_HUNDREDTHS for row in rows)
            or sum(row.amount for row in rows) > required):
        raise SettlementError('原百分位补资金额与订单缺口不符')
    return rows


def prelock_for_refund(order):
    if recorded(order):
        # The state machine may have changed the object to CANCELLED already.
        # The verified reader uses the still-locked persisted GRABBED order.
        _original_allocations(order)


def _snapshot(order, refund, credit, allocations):
    facts = {'version': 1, 'store': current_store().slug, 'order_id': order.pk,
            'payment_id': order.precise_settlement.payment_id, 'refund_id': refund.pk,
            'refund_transaction_id': credit.pk,
            'allocations': [list(row) for row in allocations]}
    if negotiated_full(order):
        execution = refund.negotiation_execution
        facts.update(version=2, execution_id=execution.pk, terms_hash=execution.terms_hash)
    return facts


def _verify_release_set(order, refund, credit):
    """Compare both surviving tables to the set signed at the time of refund."""
    allocations = list(order.service_funding_allocations.order_by('pk').values_list('pk', 'receipt_id', 'amount'))
    releases = list(OrderPreciseFundingRelease.objects.filter(allocation__service_order=order)
                    .order_by('allocation_id', 'pk').values_list('allocation_id', 'allocation__receipt_id', 'amount', 'refund_id'))
    saved = refund.benefit_effects.get(SNAPSHOT_KEY)
    if not prestart_release_version(order) and saved is None and not allocations and not releases:
        return
    try:
        signed = signing.loads(saved, salt=SALT) if isinstance(saved, str) else None
    except signing.BadSignature as exc:
        raise SettlementError('原退款补资释放清单签名待核对') from exc
    expected = _snapshot(order, refund, credit, allocations)
    if (not prestart_release_version(order) or signed != expected
            or releases != [(*row, refund.pk) for row in allocations]):
        raise SettlementError('原退款补资释放凭证不完整')


def post_locked(order, refund):
    from users.receipt_usage_ledger import append_locked

    refund.order = order
    credit = _returned_credit(order, refund)
    allocations = _original_allocations(order)
    if prestart_release_version(order):
        rows = [(row.pk, row.receipt_id, row.amount) for row in allocations]
        refund.benefit_effects[SNAPSHOT_KEY] = signing.dumps(_snapshot(order, refund, credit, rows), salt=SALT)
        refund.save(update_fields=['benefit_effects'])
    elif allocations:
        raise SettlementError('原付款缺少补资释放授权')
    releases = [OrderPreciseFundingRelease.objects.create(refund=refund, allocation=allocation, amount=allocation.amount)
                for allocation in allocations]
    for release in releases:
        try:
            kind, key, request, amount, digest = release_facts(release)
            append_locked(release.allocation.receipt_id, request_key=request, kind=kind,
                          allocation_key=key, amount=amount, source_digest=digest)
        except DjangoValidationError as exc:
            raise SettlementError('原到账的精确补资释放待核对') from exc
    verify_complete_release(order, refund)


def verify_complete_release(order, refund):
    from .financial_lock import lock_existing_order_money

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        lock_existing_order_money()
        credit = _returned_credit(order, refund)
        _verify_release_set(order, refund, credit)
        _original_allocations(order)
    return PreciseDiscountFunding(0, 0, 0, True)


def verify_complete_release_for_read(order, refund, credit):
    """Verify the release while a deposit caller already holds the wallet locks."""
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_sources import verify_allocations_for_read

    try:
        _verify_release_set(order, refund, credit)
        for receipt in PassRefundRepaymentReceipt.objects.filter(
                pk__in=order.service_funding_allocations.values('receipt_id')).order_by('pk'):
            verify_allocations_for_read(receipt)
    except (SettlementError, DjangoValidationError) as exc:
        raise ValidationError('原退款补资释放待核对') from exc


def release_facts(release):
    """Check a source while the receipt scanner owns its lock, without relocking its order."""
    from stores.models import PlatformPointsFundingOperation
    from stores.platform_pass_repayment import RepaymentError, _claimed_receipt
    from stores.platform_points_funding import _verified_receipt, allocation_digest, allocation_result
    from users.receipt_usage_sources import _digest

    allocation = release.allocation
    refund = release.refund
    order = refund.order
    store = current_store()
    if (not store or order._state.db != store.database_alias
            or release._state.db != store.database_alias
            or allocation.service_order_id != order.pk or allocation.redemption_id
            or allocation.coin_units_per_coin != COIN_HUNDREDTHS or release.amount != allocation.amount
            or not allocation.created_at <= refund.created_at <= release.created_at):
        raise DjangoValidationError('退款释放与原补资分配不一致')
    try:
        credit = _returned_credit(order, refund)
        _verify_release_set(order, refund, credit)
        key = allocation.request_key
        if not key.startswith('points:') or len(key) != 39:
            raise ValueError('invalid allocation request')
        operation = PlatformPointsFundingOperation.objects.using('default').select_related('claim').get(
            pk=UUID(hex=key[7:]), claim__store__slug=store.slug, completed_at__isnull=False,
            rejected_at__isnull=True, voided_at__isnull=True)
        action = OrderPointsFundingAction.objects.get(allocation=allocation)
        if (operation.tenant_action_id != action.pk or action.request_key != key
                or action.actor != str(operation.actor_id) or allocation.allocated_by != action.actor
                or action.result != allocation_result(allocation)
                or operation.payload_digest != allocation_digest(operation.claim_id, order.pk, allocation.amount,
                                                                  COIN_HUNDREDTHS)
                or not operation.created_at <= allocation.created_at <= action.created_at
                <= operation.completed_at <= refund.created_at <= credit.created_at
                <= order.refunded_at <= release.created_at
                or (negotiated_full(order) and not refund.negotiation_execution.termination_processed_at <= release.created_at)):
            raise ValueError('invalid allocation evidence')
        receipt = _claimed_receipt(operation.claim, store.slug, allocation.receipt)
        # Source verification participates in the existing usage-ledger scan.
        # Read original VERIFY evidence here without opening a second scan.
        _verified_receipt(operation.claim, receipt, verified_before=allocation.created_at, verify_usage=False)
    except (SettlementError, RepaymentError, ValueError, OrderPointsFundingAction.DoesNotExist,
            PlatformPointsFundingOperation.DoesNotExist) as exc:
        raise DjangoValidationError('补资释放缺少可复核的原到账、原分配或实退凭证') from exc

    source = 'precise_negotiation_release' if negotiated_full(order) else 'precise_prestart_release'
    return ('RELEASE_100', f'order:{allocation.pk}', f'precise-order-release:{release.pk}', release.amount,
            _digest([source, release.pk, allocation.pk, receipt.pk, key, refund.pk, credit.pk, order.pk,
                     release.amount, release.created_at.isoformat()]))
