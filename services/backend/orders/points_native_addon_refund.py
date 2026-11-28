"""Verify the original zero-funding decision and exact retained add-on share."""
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS
from .points_service_payment import uses_native_payment


def verify_wallet_debit(refund, person, amount):
    """Prove the original seller debit without reading the current wallet balance."""
    from club_accounts.models import LegacyAccountMap

    intent = refund.payment.intent
    debit = person.provider_transaction
    buyer = refund.buyer_transaction
    if (not debit or refund.provider_transaction_id != debit.pk
            or person.account_id != intent.provider_id or debit.wallet.account_id != intent.provider_id
            or debit.wallet.user_id != refund.order.provider_id
            or not LegacyAccountMap.objects.filter(account_id=intent.provider_id,
                legacy_user_id=debit.wallet.user_id).exists()
            or debit.order_id is not None or debit.tx_type != Transaction.TxType.REFUND
            or debit.status != Transaction.Status.SUCCESS or debit.coin_units_per_coin != COIN_HUNDREDTHS
            or debit.amount != -amount or debit.balance_after != debit.balance_before - amount
            or debit.balance_after < 0 or debit.pk <= buyer.pk
            or not buyer.created_at <= debit.created_at <= refund.created_at
            or debit.operator_account_id != refund.operator_id or debit.operator_id != refund.legacy_operator_id
            or debit.remark != f'订单 {refund.order.order_no} 加购退款承担'
            or debit.reversal_of_id or debit.reversals.exists()):
        raise ValidationError('积分加购退款的原陪玩钱包扣款待核对')
    return debit


def _facts(refund, split, *, prior, returned):
    from .addon_refund import _wallet_execution_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations
    from .points_native_addon import original_main_income

    order, payment = refund.order, refund.payment
    receipt = _wallet_execution_receipt(refund.proposal, refund, verify_payment=False)
    if not receipt or receipt.get('wallet_coin_units_per_coin') != COIN_HUNDREDTHS:
        raise ValidationError('积分加购的原本金返款待核对')
    plan = refund.proposal.precise_pending_plan
    amount = receipt['amount_raw']
    addon_available = max(split['provider_income'] - returned, 0)
    addon_due = min(amount, addon_available)
    main_before = (max(original_main_income(order) - max(returned - split['provider_income'], 0), 0)
                   if amount > addon_due else 0)
    main_due = min(amount - addon_due, main_before)
    wallet_due = amount - addon_due - main_due
    if (not isinstance(plan, dict) or plan.get('version') != (4 if wallet_due else 1)
            or plan.get('refunded_before') != returned
            or plan.get('provider_income_before') != addon_available
            or plan.get('addon_pending_deduction') != addon_due or plan.get('main_pending_deduction') != main_due
            or plan.get('wallet_deduction', 0) != wallet_due
            or receipt.get('wallet_amount') != amount or returned + amount > split['amount']):
        raise ValidationError('积分加购退款的精确承担待核对')
    if order.settled_at and refund.created_at >= order.settled_at:
        raise ValidationError('积分加购返款时点晚于结算')
    try:
        verify_share_allocations(refund)
    except DjangoValidationError as exc:
        raise ValidationError('积分加购退款的原履约分担待核对') from exc
    facts = {'kind': 'NATIVE_PRINCIPAL_V1', 'required': 0, 'split': split, 'refund_id': refund.pk,
            'payment_id': payment.pk, 'credit_id': refund.buyer_transaction_id,
            'credit_at': refund.buyer_transaction.created_at.isoformat(), 'amount': receipt['amount_raw'],
            'source_plan': refund.proposal.source_plan}
    if prior:
        facts.update(kind='NATIVE_PRINCIPAL_V2', previous_refund_id=prior.refund_id, refunded_before=returned)
    if main_due:
        facts.update(kind='NATIVE_PRINCIPAL_V3', main_pending_deduction=main_due, main_income_before=main_before)
    if wallet_due:
        person = refund.proposal.participants.get(account_id=split['provider_account_id'])
        debit = verify_wallet_debit(refund, person, wallet_due)
        facts.update(kind='NATIVE_PRINCIPAL_V4', main_pending_deduction=main_due, main_income_before=main_before,
                     wallet_deduction=wallet_due, provider_debit={
                         'id': debit.pk, 'wallet_id': debit.wallet_id, 'balance_before': debit.balance_before,
                         'balance_after': debit.balance_after, 'created_at': debit.created_at.isoformat(),
                         'provider_business_cycle': payment.intent.segment.provider_business_cycle,
                     })
    return facts


def _verify_payment(payment, *, through_refund=None):
    from .addon_payment import verify_receipt
    from .points_native_addon import has_additional_funding
    from .precise_addon import has_other_paid_addons, original_principal_split, verify_multi_refund_links

    order = payment.intent.order
    if (not uses_native_payment(order) or payment.handovers.exists() or has_other_paid_addons(payment)
            or has_additional_funding(order) or order.addon_refunds.exclude(payment=payment).exists()):
        raise ValidationError('积分加购退款或零补资凭证待核对')
    split = original_principal_split(payment)
    if not split:
        raise ValidationError('积分加购的原分账待核对')
    verify_receipt(payment, through_refund=through_refund)
    verify_multi_refund_links(order, cutoff=through_refund.created_at if through_refund else None)
    debits = Transaction.objects.filter(order__isnull=True, tx_type=Transaction.TxType.REFUND,
        status=Transaction.Status.SUCCESS, remark=f'订单 {order.order_no} 加购退款承担')
    linked = payment.refund_records.exclude(provider_transaction_id=None)
    if through_refund:
        debits = debits.filter(created_at__lte=through_refund.created_at)
        linked = linked.filter(buyer_transaction_id__lte=through_refund.buyer_transaction_id)
    if set(debits.values_list('pk', flat=True)) != set(linked.values_list('provider_transaction_id', flat=True)):
        raise ValidationError('积分加购退款的陪玩实扣与凭证待核对')
    return split


def _verified_history(payment, *, through_refund=None):
    from .points_addon_receipt_usage import digest

    split = _verify_payment(payment, through_refund=through_refund)
    refunds = payment.refund_records.select_related(
        'funding_release_run', 'order', 'payment', 'proposal__case', 'buyer_transaction').order_by('buyer_transaction_id')
    if through_refund:
        refunds = refunds.filter(buyer_transaction_id__lte=through_refund.buyer_transaction_id)
    prior, returned, wallet_recovery = None, 0, 0
    for refund in refunds:
        run = getattr(refund, 'funding_release_run', None)
        if (not run or run.allocation_snapshot != [] or run.required_amount or run.allocated_before or run.released_amount
                or run.releases.exists() or run.created_at < refund.created_at
                or run.points_addon_hash != digest(run.points_addon_snapshot)):
            raise ValidationError('积分加购退款的原零补资快照待核对')
        expected = _facts(refund, split, prior=prior, returned=returned)
        if run.points_addon_snapshot != expected:
            raise ValidationError('积分加购退款的原零补资快照待核对')
        returned += expected['amount']
        wallet_recovery += expected.get('wallet_deduction', 0)
        prior = run
    return returned, wallet_recovery, prior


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
    split = _verify_payment(refund.payment)
    previous = refund.payment.refund_records.filter(
        buyer_transaction_id__lt=refund.buyer_transaction_id).order_by('-buyer_transaction_id').first()
    returned, _, prior = (_verified_history(refund.payment, through_refund=previous) if previous else (0, 0, None))
    facts = _facts(refund, split, prior=prior, returned=returned)
    return OrderAddonFundingReleaseRun.objects.create(refund=refund, required_amount=0, allocated_before=0,
        released_amount=0, allocation_snapshot=[], points_addon_snapshot=facts, points_addon_hash=digest(facts))


def verify_run(run):
    if not run or not run.refund_id:
        raise ValidationError('积分加购退款的原零补资快照待核对')
    _, _, original = _verified_history(run.refund.payment, through_refund=run.refund)
    if not original or original.pk != run.pk:
        raise ValidationError('积分加购退款的原零补资快照待核对')
    return original


def credited_amount(payment):
    """Require the immutable refund proof before changing any payout or cost."""
    return _verified_history(payment)[0]


def retained_split(payment, split):
    returned, wallet_recovery, _ = _verified_history(payment)
    pending_used = returned - wallet_recovery
    return {**split, 'provider_income': max(split['provider_income'] - pending_used, 0),
            'main_pending_deduction': max(pending_used - split['provider_income'], 0),
            'returned_amount': returned, 'wallet_recovery': wallet_recovery}


def original_receipt(proposal, refund):
    """An earlier receipt depends on the verified refund history up to that refund."""
    from .addon_refund import _wallet_execution_receipt

    receipt = _wallet_execution_receipt(proposal, refund, verify_payment=False)
    if not receipt:
        return None
    try:
        _, _, original = _verified_history(refund.payment, through_refund=refund)
        if original.refund_id == refund.pk and original.points_addon_snapshot['amount'] == receipt['amount_raw']:
            return receipt
    except ValidationError:
        return None
    return None
