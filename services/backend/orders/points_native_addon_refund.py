"""Verify the original zero-funding decision and exact retained add-on share."""
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS
from .points_service_payment import uses_native_payment


def _facts(refund):
    from .addon_refund import _wallet_execution_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations
    from .points_native_addon import has_additional_funding
    from .precise_addon import original_principal_split, verify_multi_refund_links

    order, payment = refund.order, refund.payment
    split = original_principal_split(payment)
    receipt = _wallet_execution_receipt(refund.proposal, refund)
    if not receipt or receipt.get('wallet_coin_units_per_coin') != COIN_HUNDREDTHS:
        raise ValidationError('积分加购的原本金返款待核对')
    plan = refund.proposal.precise_pending_plan
    if (not uses_native_payment(order) or not split or not isinstance(plan, dict)
            or plan.get('version') != 1 or plan.get('refunded_before') != 0
            or plan.get('addon_pending_deduction') != receipt['amount_raw'] or plan.get('main_pending_deduction') != 0
            or receipt.get('wallet_amount') != receipt['amount_raw']):
        raise ValidationError('积分加购退款的精确承担待核对')
    if (order.addon_refunds.count() != 1 or payment.handovers.exists() or has_additional_funding(order)
            or (order.settled_at and refund.created_at >= order.settled_at)):
        raise ValidationError('积分加购退款或零补资凭证待核对')
    verify_multi_refund_links(order)
    try:
        verify_share_allocations(refund)
    except DjangoValidationError as exc:
        raise ValidationError('积分加购退款的原履约分担待核对') from exc
    return {'kind': 'NATIVE_PRINCIPAL_V1', 'required': 0, 'split': split, 'refund_id': refund.pk,
            'payment_id': payment.pk, 'credit_id': refund.buyer_transaction_id,
            'credit_at': refund.buyer_transaction.created_at.isoformat(), 'amount': receipt['amount_raw'],
            'source_plan': refund.proposal.source_plan}


def record(order, refund):
    from .models import OrderAddonFundingReleaseRun
    from .points_addon_receipt_usage import digest
    from .points_funding_plan import PointsFundingPlanError, plan_verified_order

    try:
        original = plan_verified_order(order.pk)
    except PointsFundingPlanError as exc:
        raise ValidationError(str(exc)) from exc
    if original.additional_store_funding_units or original.wallet_store_income is None:
        raise ValidationError('积分加购退款缺少原零补资分账')
    facts = _facts(refund)
    return OrderAddonFundingReleaseRun.objects.create(refund=refund, required_amount=0, allocated_before=0,
        released_amount=0, allocation_snapshot=[], points_addon_snapshot=facts, points_addon_hash=digest(facts))


def verify_run(run):
    from .points_addon_receipt_usage import digest

    if (not run or not run.refund_id or run.allocation_snapshot != []
            or run.required_amount or run.allocated_before or run.released_amount or run.releases.exists()
            or run.created_at < run.refund.created_at
            or run.points_addon_hash != digest(run.points_addon_snapshot)
            or run.points_addon_snapshot != _facts(run.refund)):
        raise ValidationError('积分加购退款的原零补资快照待核对')
    return run


def credited_amount(payment):
    """Require the immutable refund proof before changing any payout or cost."""
    from .models import OrderAddonFundingReleaseRun
    from .precise_addon import verify_multi_refund_links

    refunds = list(payment.refund_records.all()[:2])
    if not refunds:
        verify_multi_refund_links(payment.intent.order)
        return 0
    if len(refunds) != 1:
        raise ValidationError('积分加购退款笔数待核对')
    run = OrderAddonFundingReleaseRun.objects.filter(refund=refunds[0]).first()
    return verify_run(run).points_addon_snapshot['amount']
