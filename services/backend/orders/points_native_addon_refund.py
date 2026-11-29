"""Verify the original zero-funding decision and exact retained add-on share."""
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT
from .points_service_payment import uses_native_payment


def allows_cash_deposit(payment):
    from .addon_payment import requires_mixed_precise_receipt
    from .precise_addon_store_funding import funded_principal_payment
    from users.models import EscortProfile
    from wallet.deposit_amounts import precise_cash_deposit_ready
    from wallet.refund_recovery_order import enabled

    if not enabled() or not (uses_native_payment(payment.intent.order) or requires_mixed_precise_receipt(payment)
                             or funded_principal_payment(payment)):
        return False
    intent = payment.intent
    profile = EscortProfile.objects.filter(account_id=intent.provider_id, user_id=intent.order.provider_id,
        deposit_business_cycle=intent.segment.provider_business_cycle).first()
    return precise_cash_deposit_ready(profile)


def legacy_supplement(amount, pending, wallet_amount, deposit_amount):
    remainder = amount - sum(pending)
    if not deposit_amount:
        return remainder, 0
    wallet = min(remainder, wallet_amount // COIN_HUNDREDTHS_PER_LEGACY_UNIT)
    return wallet, remainder - wallet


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
        raise ValidationError('加购退款的原陪玩钱包扣款待核对')
    return debit


def cash_deposit_wallet_evidence(refund, person, shortfall):
    """Read the amount wallet paid first and verify the remaining deposit authorization."""
    from club_accounts.models import LegacyAccountMap

    intent = refund.payment.intent
    debit = person.provider_transaction
    if debit:
        wallet_amount = min(shortfall, debit.balance_before)
        if wallet_amount <= 0:
            raise ValidationError('积分加购退款的原可用余额待核对')
        verify_wallet_debit(refund, person, wallet_amount)
        zero = None
    else:
        wallet_amount = 0
        zero = getattr(refund, 'zero_wallet_evidence', None)
        if (refund.provider_transaction_id or not zero or zero.wallet.account_id != intent.provider_id
                or zero.wallet.user_id != refund.order.provider_id or zero.wallet.coin_units_per_coin != COIN_HUNDREDTHS
                or not LegacyAccountMap.objects.filter(account_id=intent.provider_id,
                    legacy_user_id=zero.wallet.user_id).exists() or zero.account_id != intent.provider_id
                or zero.business_cycle != intent.segment.provider_business_cycle or zero.balance or not zero.is_active
                or zero.created_at < refund.created_at):
            raise ValidationError('积分加购退款的原可用零余额待核对')
    deposit_amount = shortfall - wallet_amount
    return wallet_amount, deposit_amount, debit, zero


def verify_cash_deposit_supplement(refund, person, shortfall, *, before=None):
    from django.conf import settings
    from wallet.refund_deposit import direct_deficit_debit

    wallet_amount, deposit_amount, debit, zero = cash_deposit_wallet_evidence(refund, person, shortfall)
    gaps = list(refund.deposit_deficits.select_related('profile', 'source_store_transaction__wallet__user')[:2])
    if len(gaps) != bool(deposit_amount):
        raise ValidationError('积分加购退款的原押金缺口待核对')
    if not gaps:
        return wallet_amount, debit, zero, None
    gap = gaps[0]
    store_tx = gap.source_store_transaction
    platform = store_tx.wallet
    if (gap.account_id != person.account_id or gap.profile.user_id != refund.order.provider_id
            or gap.account_business_cycle != refund.payment.intent.segment.provider_business_cycle
            or gap.amount != deposit_amount or gap.coin_units_per_coin != COIN_HUNDREDTHS
            or platform.account_id or not platform.user or platform.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or store_tx.balance_after < 0 or store_tx.pk <= refund.buyer_transaction_id
            or not (zero.created_at if zero else refund.created_at) <= store_tx.created_at <= gap.created_at
            or (before and gap.created_at > before) or (refund.order.settled_at and gap.created_at >= refund.order.settled_at)
            or store_tx.remark != f'加购退款 {refund.pk} 直接扣陪玩押金'):
        raise ValidationError('积分加购退款的原押金承担待核对')
    try:
        direct_deficit_debit(gap, platform)
    except ValueError as exc:
        raise ValidationError('积分加购退款的原押金流水待核对') from exc
    return wallet_amount, debit, zero, gap


def _facts(refund, split, *, prior, returned, before=None):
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
    shortfall = amount - addon_due - main_due
    cash = isinstance(plan, dict) and plan.get('version') == 5
    if (not isinstance(plan, dict) or plan.get('version') not in ((4, 5) if shortfall else (1,))
            or plan.get('refunded_before') != returned
            or plan.get('provider_income_before') != addon_available
            or plan.get('addon_pending_deduction') != addon_due or plan.get('main_pending_deduction') != main_due
            or plan.get('wallet_or_deposit_deduction' if cash else 'wallet_deduction', 0) != shortfall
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
    if shortfall:
        person = refund.proposal.participants.get(account_id=split['provider_account_id'])
        if cash:
            wallet_amount, debit, zero, gap = verify_cash_deposit_supplement(refund, person, shortfall, before=before)
            store_tx = gap.source_store_transaction if gap else None
            facts.update(kind='NATIVE_PRINCIPAL_V5', deposit_deduction=gap.amount if gap else 0,
                         cash_deposit={'deficit_id': gap.pk, 'profile_id': gap.profile_id,
                             'transaction_id': store_tx.pk, 'wallet_id': store_tx.wallet_id,
                             'balance_before': store_tx.balance_before, 'balance_after': store_tx.balance_after,
                             'debited_at': store_tx.created_at.isoformat(),
                             'created_at': gap.created_at.isoformat()} if gap else None,
                         zero_wallet={'id': zero.pk, 'wallet_id': zero.wallet_id,
                             'cycle': zero.business_cycle, 'frozen': zero.frozen_amount,
                             'created_at': zero.created_at.isoformat()} if zero else None)
        else:
            wallet_amount = shortfall
            debit = verify_wallet_debit(refund, person, shortfall)
            facts['kind'] = 'NATIVE_PRINCIPAL_V4'
        facts.update(main_pending_deduction=main_due, main_income_before=main_before,
                     wallet_deduction=wallet_amount, provider_debit={
                         'id': debit.pk, 'wallet_id': debit.wallet_id, 'balance_before': debit.balance_before,
                         'balance_after': debit.balance_after, 'created_at': debit.created_at.isoformat(),
                         'provider_business_cycle': payment.intent.segment.provider_business_cycle,
                     } if debit else None)
    return facts


def _verify_payment(payment, *, through_refund=None):
    from wallet.models import RefundDepositDeficit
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
    deposit_debits = order.transactions.filter(tx_type=Transaction.TxType.DEPOSIT_INCOME,
        status=Transaction.Status.SUCCESS, remark__startswith='加购退款 ', remark__endswith=' 直接扣陪玩押金')
    gaps = RefundDepositDeficit.objects.filter(addon_refund__payment=payment)
    if through_refund:
        current_gap = gaps.filter(addon_refund=through_refund).order_by('-created_at').first()
        deposit_debits = deposit_debits.filter(created_at__lte=current_gap.created_at if current_gap else through_refund.created_at)
        gaps = gaps.filter(addon_refund__buyer_transaction_id__lte=through_refund.buyer_transaction_id)
    if set(deposit_debits.values_list('pk', flat=True)) != set(gaps.values_list('source_store_transaction_id', flat=True)):
        raise ValidationError('积分加购退款的现金押金实扣与凭证待核对')
    return split


def _verified_history(payment, *, through_refund=None):
    from .points_addon_receipt_usage import digest

    split = _verify_payment(payment, through_refund=through_refund)
    refunds = payment.refund_records.select_related(
        'funding_release_run', 'order', 'payment', 'proposal__case', 'buyer_transaction').order_by('buyer_transaction_id')
    if through_refund:
        refunds = refunds.filter(buyer_transaction_id__lte=through_refund.buyer_transaction_id)
    prior, returned, external_recovery = None, 0, 0
    for refund in refunds:
        run = getattr(refund, 'funding_release_run', None)
        if (not run or run.allocation_snapshot != [] or run.required_amount or run.allocated_before or run.released_amount
                or run.releases.exists() or run.created_at < refund.created_at
                or run.points_addon_hash != digest(run.points_addon_snapshot)):
            raise ValidationError('积分加购退款的原零补资快照待核对')
        expected = _facts(refund, split, prior=prior, returned=returned, before=run.created_at)
        if run.points_addon_snapshot != expected:
            raise ValidationError('积分加购退款的原零补资快照待核对')
        returned += expected['amount']
        external_recovery += expected.get('wallet_deduction', 0) + expected.get('deposit_deduction', 0)
        prior = run
    return returned, external_recovery, prior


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
    returned, external_recovery, _ = _verified_history(payment)
    pending_used = returned - external_recovery
    return {**split, 'provider_income': max(split['provider_income'] - pending_used, 0),
            'main_pending_deduction': max(pending_used - split['provider_income'], 0),
            'returned_amount': returned, 'external_recovery': external_recovery}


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
