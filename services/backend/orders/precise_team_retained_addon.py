"""Verify the independently paid add-ons retained alongside a team main refund."""
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS
from .addon_payment import verify_order_debit_links
from .models import OrderAddonPayment, OrderAddonSettlement
from .precise_addon import AddonAmounts, _hundredths, _payment_amounts, _principal_intent, _verified_receipt_credits
from .precise_addon_store_funding import PRINCIPAL_SOURCES
from .settlement import SettlementError


def staff_order(order, plan):
    from .precise_settlement import _ordinary_service
    from .staff_grab_funding import deferred_commission, marked, recorded_shortfall

    return (plan is not None and plan.coin_units_per_coin == COIN_HUNDREDTHS and order.required_provider_count == 2
            and marked(order) and recorded_shortfall(order)
            and not deferred_commission(order) and _ordinary_service(order) and not plan.discount_terms
            and not plan.vip_discount_terms and not plan.finalized_handoff_id
            and not order.room_required_snapshot and not hasattr(order, 'reservation'))


def independent_staff_intent(intent):
    rate = intent.commission_snapshot.get('rate') if isinstance(intent.commission_snapshot, dict) else None
    return (intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS and type(rate) is int
            and intent.commission_snapshot.get('type') == 'PERCENT'
            and 0 < rate < 100 and intent.compensation == 0 and intent.gift > 0
            and intent.amount * rate == intent.gift * 100 and intent.principal == intent.amount - intent.gift)


def verify_staff_reservation(order, plan, *, cutoff, verify_usage):
    from .precise_discount_funding_release import verify_original_allocations_for_read
    from .staff_grab_funding import SHORTFALL_KEY

    rows = list(order.service_funding_allocations.select_related('receipt').order_by('pk')[:2])
    original = order.funding_terms.get(SHORTFALL_KEY)
    if (len(rows) != 1 or not isinstance(original, dict) or original.get('payment_id') != plan.payment_id
            or rows[0].amount != original.get('amount') or rows[0].amount <= 0):
        raise ValidationError('客服双陪加购须核实主单原缺口及足额的同笔到账')
    verify_original_allocations_for_read(order, rows, cutoff=cutoff, verify_usage=verify_usage)
    return rows


def retained_parts(terms):
    """Keep reading the original single-payment signature."""
    if not terms:
        return ()
    return tuple(terms) if isinstance(terms, list) else (terms,)


def original_terms(order, plan, affected_account_id, *, before, lock, staff=False):
    payments = OrderAddonPayment.objects.filter(intent__order=order).order_by('pk')
    if lock:
        payments = payments.select_for_update()
    payments = list(payments[:3 if staff else 2])
    verify_order_debit_links(order, table_exists=True, lock=lock)
    if not staff and len(payments) != 1:
        raise ValidationError('双陪主退须核对唯一保留的加购付款')
    if staff and (not 1 <= len(payments) <= 2
                  or len({(row.intent.provider_id, row.intent.segment_id) for row in payments}) != 1):
        raise ValidationError('双陪主退须核对同一原席位的保留加购付款')
    terms = [_payment_terms(order, plan, payment, affected_account_id, before=before, staff=staff)
             for payment in payments]
    return terms[0] if len(terms) == 1 else terms


def _payment_terms(order, plan, payment, affected_account_id, *, before, staff):
    intent, debit = payment.intent, payment.buyer_transaction
    if (intent.provider_id == affected_account_id
            or not (independent_staff_intent(intent) if staff else _principal_intent(intent))
            or payment.funding_required or debit.wallet_id != plan.payment.wallet_id
            or debit.pk <= plan.payment_id or not order.in_service_at or not order.in_service_at <= debit.created_at <= before
            or order.addon_refunds.exists() or payment.refund_earning_deductions.exists()
            or payment.allocations.filter(refunded_amount__gt=0).exists()):
        raise ValidationError('双陪主退须核对未受影响席位的原加购付款')
    try:
        line = _payment_amounts(order, plan, payment)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    if staff:
        verify_staff_reservation(order, plan, cutoff=payment.paid_at, verify_usage=False)
        split_matches = line.shop == 0 and line.provider == _hundredths(intent.principal)
    else:
        split_matches = line.provider + line.shop == -debit.amount
    if line.main_deduction or not split_matches:
        raise ValidationError('双陪保留加购的原分账待核对')
    return {'intent_id': intent.pk, 'segment_id': intent.segment_id, 'provider_id': intent.provider_id,
            'sources': payment.benefit_terms['mixed_precise_sources' if staff else PRINCIPAL_SOURCES],
            'paid_at': debit.created_at.isoformat(),
            'provider_income': line.provider, 'shop_income': line.shop}


def matches_original_intent(order, intent):
    """Allow the original payment verifier to read the retained, unaffected receipt."""
    proof = {'intent_id': intent.pk, 'segment_id': intent.segment_id, 'provider_id': intent.provider_id}
    basis = 'negotiation_execution__proposal__precise_basis'
    plan = getattr(order, 'precise_settlement', None)
    retained = f'{basis}__team__retained_addon'
    paths = (retained, f'{retained}__0', f'{retained}__1') if staff_order(order, plan) else (retained,)
    matches = Q()
    for path in paths:
        matches |= Q(**{f'{path}__{key}': value for key, value in proof.items()})
    return order.refund_records.filter(matches, **{f'{basis}__team__version': 1}).exclude(
        **{f'{basis}__scope': intent.provider_id}).exists()


def posting_line(order, terms):
    """Read the payment from terms already checked against the original debit."""
    payment = OrderAddonPayment.objects.select_related('intent').filter(
        pk=terms['sources']['payment_id'], intent_id=terms['intent_id'], intent__order=order).first()
    if not payment:
        raise ValidationError('双陪保留加购缺少原付款')
    return AddonAmounts(payment, terms['provider_income'], terms['shop_income'], 0)


def verified_credit_ids(order, execution, terms):
    plan = order.precise_settlement
    parts = retained_parts(terms)
    lines = {part['sources']['payment_id']: posting_line(order, part) for part in parts}
    original = plan.shares.select_related('assignment').get(provider_account_id=parts[0]['provider_id'])
    rows = list(OrderAddonSettlement.objects.filter(Q(precise_settlement=plan) | Q(payment_id__in=lines))
                .select_related('report', 'income_transaction__wallet', 'shop_income_transaction__wallet__user')
                [:len(parts) + 1])
    at = original.assignment.settled_at
    if not at and not rows:
        return set()
    if (at and execution.proposal.precise_basis['team']['version'] == 1
            and not execution.unaffected_report_evidence and order.refund_records.exclude(pk=execution.refund_id).exists()):
        from .precise_team_negotiation import linked_rounds

        execution = linked_rounds(execution).execution
    if execution.proposal.precise_basis['team']['version'] == 2:
        report_id = (execution.shares.filter(assignment_id=original.assignment_id)
                     .values_list('settled_report_id', flat=True).first())
    else:
        report_id = execution.unaffected_report_evidence.get(str(original.assignment_id), {}).get('report_id')
    if (not at or len(rows) != len(parts) or {row.payment_id for row in rows} != lines.keys()
            or any(row.precise_settlement_id != plan.pk or row.report_id != report_id for row in rows)):
        raise ValidationError('双陪保留加购缺少原席位收益回执')
    try:
        return {credit for row in rows for credit in _verified_receipt_credits(
            order, lines[row.payment_id], row, original, settled_at=at, multiple=len(parts) > 1)}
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
