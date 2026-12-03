"""Original add-on payment retained by the unaffected seat of a first main refund."""
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from .addon_payment import verify_order_debit_links
from .models import OrderAddonPayment, OrderAddonSettlement
from .precise_addon import AddonAmounts, _payment_amounts, _principal_intent, _verified_receipt_credits
from .precise_addon_store_funding import PRINCIPAL_SOURCES
from .settlement import SettlementError


def original_terms(order, plan, affected_account_id, *, before, lock):
    payments = OrderAddonPayment.objects.filter(intent__order=order).order_by('pk')
    if lock:
        payments = payments.select_for_update()
    payments = list(payments[:2])
    verify_order_debit_links(order, table_exists=True, lock=lock)
    if len(payments) != 1:
        raise ValidationError('双陪主退须核对唯一保留的加购付款')
    payment = payments[0]
    intent, debit = payment.intent, payment.buyer_transaction
    if (intent.provider_id == affected_account_id or not _principal_intent(intent)
            or payment.funding_required or debit.wallet_id != plan.payment.wallet_id
            or debit.pk <= plan.payment_id or not order.in_service_at <= debit.created_at <= before
            or order.addon_refunds.exists() or payment.refund_earning_deductions.exists()
            or payment.allocations.filter(refunded_amount__gt=0).exists()):
        raise ValidationError('双陪主退须核对未受影响席位的原加购付款')
    try:
        line = _payment_amounts(order, plan, payment)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    if line.main_deduction or line.provider + line.shop != -debit.amount:
        raise ValidationError('双陪保留加购的原分账待核对')
    return {'intent_id': intent.pk, 'segment_id': intent.segment_id, 'provider_id': intent.provider_id,
            'sources': payment.benefit_terms[PRINCIPAL_SOURCES], 'paid_at': debit.created_at.isoformat(),
            'provider_income': line.provider, 'shop_income': line.shop}


def matches_original_intent(order, intent):
    """Allow the original payment verifier to read the retained, unaffected receipt."""
    return order.refund_records.filter(
        negotiation_execution__proposal__precise_basis__team__version=1,
        negotiation_execution__proposal__precise_basis__team__retained_addon__intent_id=intent.pk,
        negotiation_execution__proposal__precise_basis__team__retained_addon__segment_id=intent.segment_id,
        negotiation_execution__proposal__precise_basis__team__retained_addon__provider_id=intent.provider_id,
    ).exclude(negotiation_execution__proposal__precise_basis__scope=intent.provider_id).exists()


def posting_line(order, terms):
    """Read the payment from terms already checked against the original debit."""
    payment = OrderAddonPayment.objects.select_related('intent').filter(
        pk=terms['sources']['payment_id'], intent_id=terms['intent_id'], intent__order=order).first()
    if not payment:
        raise ValidationError('双陪保留加购缺少原付款')
    return AddonAmounts(payment, terms['provider_income'], terms['shop_income'], 0)


def verified_credit_ids(order, execution, terms):
    plan = order.precise_settlement
    line = posting_line(order, terms)
    original = plan.shares.select_related('assignment').get(provider_account_id=terms['provider_id'])
    rows = list(OrderAddonSettlement.objects.filter(Q(precise_settlement=plan) | Q(payment=line.payment))
                .select_related('report', 'income_transaction__wallet', 'shop_income_transaction__wallet__user')[:2])
    at = original.assignment.settled_at
    if not at and not rows:
        return set()
    report = execution.unaffected_report_evidence.get(str(original.assignment_id), {})
    if (not at or len(rows) != 1 or rows[0].precise_settlement_id != plan.pk or rows[0].payment_id != line.payment.pk
            or rows[0].report_id != report.get('report_id')):
        raise ValidationError('双陪保留加购缺少原席位收益回执')
    try:
        return _verified_receipt_credits(order, line, rows[0], original, settled_at=at, multiple=False)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc


def _after_cutoff(cutoff, *times):
    observed = [at for at in times if at is not None]
    if observed and min(observed) < cutoff <= max(observed):
        raise ValidationError('双陪协商结算与实际到账跨报告截止')
    return bool(observed and min(observed) >= cutoff)


def payouts_after_cutoff(order, execution, share, cutoff):
    """Keep the original refund and retained add-on proofs in scope."""
    from wallet.settlement_clocks import receipt

    person = receipt(order, 'PRECISE_SHARE', execution.proposal.precise_basis['share_id'], 'PERSON')
    final = receipt(order, 'PRECISE_REFUND', execution.pk, 'FINALIZE')
    return (
        _after_cutoff(cutoff, share.settled_at, share.assignment.settled_at,
                      share.income_transaction.created_at if share.income_transaction_id else None,
                      person.observed_at if person else None),
        _after_cutoff(cutoff, execution.finalized_at, order.settled_at,
                      execution.shop_transaction.created_at if execution.shop_transaction_id else None,
                      final.observed_at if final else None),
    )
