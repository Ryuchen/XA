"""Original provider debits for a precisely posted staff-team refund."""
from copy import copy

from django.conf import settings
from django.core import signing
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS
from .precise_team_negotiation import covers_both_seats, staff_team_basis


WALLET_EVIDENCE = 'precise_staff_team_recovery'
SALT = 'orders.precise-staff-team-recovery.v1'


def needs_team_recovery(basis):
    if not staff_team_basis(basis):
        return False
    if covers_both_seats(basis):
        terms = basis['team'].get('provider_terms')
        return isinstance(terms, list) and any(isinstance(term, dict)
            and type(term.get('additional_units')) is int and term['additional_units'] > 0 for term in terms)
    partial = basis.get('partial_refund')
    return (isinstance(partial, dict) and type(partial.get('refund_hundredths')) is int
            and type(partial.get('provider_income')) is int and partial['refund_hundredths'] > partial['provider_income'])


def _snapshot(execution, entries):
    store = current_store()
    if not store or execution.refund._state.db != store.database_alias:
        raise ValidationError('双陪退款的原钱包所属门店待核对')
    return {'version': 1, 'store': store.slug, 'order_id': execution.refund.order_id,
            'refund_id': execution.refund_id, 'execution_id': execution.pk,
            'terms_hash': execution.terms_hash, 'wallets': entries}


def capture_wallets(execution, plans):
    from .precise_negotiation import full_wallet_evidence

    entries = {str(item['account_id']): full_wallet_evidence(item['wallet'], item['assignment'], execution.created_at)
               for item in plans if item['wallet_units'] or item['deposit_units']}
    return signing.dumps(_snapshot(execution, entries), salt=SALT)


def verify_recovery(execution, shares):
    """Return the actual external transaction IDs, without taking other locks."""
    from wallet.refund_deposit import direct_deficit_debit
    from .precise_negotiation import CASH_DEPOSIT_RECOVERY_VERSION, _exact_credit, _verify_full_wallet

    refund, buyer = execution.refund, execution.customer_transaction
    order, effects = refund.order, refund.benefit_effects
    terms = {term['account_id']: term for term in execution.proposal.provider_terms}
    expected = {str(account) for account, term in terms.items() if term['additional_units']}
    if (set(terms) != {row.account_id for row in shares} or len(terms) != len(shares)
            or bool(expected) != needs_team_recovery(execution.proposal.precise_basis)):
        raise ValidationError('双陪退款的原承担范围待核对')
    entries = {}
    if expected:
        try:
            signed = signing.loads(effects[WALLET_EVIDENCE], salt=SALT)
            entries = signed['wallets']
            if not isinstance(entries, dict) or set(entries) != expected or signed != _snapshot(execution, entries):
                raise ValueError('wrong wallet scope')
        except (signing.BadSignature, KeyError, TypeError, ValueError) as exc:
            raise ValidationError('双陪退款的原可用余额签名待核对') from exc
    elif WALLET_EVIDENCE in effects:
        raise ValidationError('双陪退款存在未核对的可用余额签名')
    ids, deficit_ids = set(), set()
    for share in shares:
        term = terms[share.account_id]
        recovered = term['additional_units']
        if (share.assignment.order_id != order.pk or share.assignment.provider_account_id != share.account_id
                or share.coin_units_per_coin != COIN_HUNDREDTHS or share.original_income != term['original_income_units']
                or share.burden != term['burden_units'] or share.retained_income != term['retained_units']
                or share.pending_deduction != min(share.burden, share.original_income)
                or share.wallet_deduction + share.deposit_deduction != recovered
                or bool(share.wallet_transaction_id) != bool(share.wallet_deduction)
                or bool(share.deposit_deficit_id) != bool(share.deposit_deduction)):
            raise ValidationError('双陪退款的逐席待结或外部承担待核对')
        if not recovered:
            continue
        _verify_full_wallet(execution, share, recovered, entries[str(share.account_id)], verify_deficit_set=False)
        debit = share.wallet_transaction
        last = buyer
        if debit:
            if (not _exact_credit(debit, order, Transaction.TxType.REFUND, -share.wallet_deduction, execution.created_at)
                    or debit.pk <= buyer.pk or (debit.operator_account_id, debit.operator_id)
                       != (execution.operator_id, refund.operator_id)):
                raise ValidationError('双陪退款的原可用钱包扣款待核对')
            ids.add(debit.pk)
            last = debit
        posted_at = last.created_at
        if share.deposit_deduction:
            gap = share.deposit_deficit
            cash = gap.source_store_transaction
            if (gap.refund_id != refund.pk or gap.account_id != share.account_id
                    or gap.account_business_cycle != share.assignment.provider_business_cycle
                    or gap.amount != share.deposit_deduction or gap.coin_units_per_coin != COIN_HUNDREDTHS
                    or not cash or cash.pk <= last.pk or cash.created_at < max(execution.created_at, last.created_at)
                    or cash.created_at > gap.created_at or cash.balance_after < 0 or cash.wallet.account_id
                    or not cash.wallet.user_id or cash.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME):
                raise ValidationError('双陪退款的原实缴现金押金待核对')
            try:
                direct_deficit_debit(gap, cash.wallet)
            except ValueError as exc:
                raise ValidationError('双陪退款的现金押金流水待核对') from exc
            ids.add(cash.pk)
            deficit_ids.add(gap.pk)
            posted_at = gap.created_at
        if ((execution.termination_processed_at and posted_at > execution.termination_processed_at)
                or (share.settled_at and posted_at > share.settled_at)):
            raise ValidationError('双陪退款的逐席扣款时点待核对')
    if (refund.recovered_coin_units_per_coin != COIN_HUNDREDTHS
            or refund.recovered_amount != sum(term['additional_units'] for term in terms.values())
            or deficit_ids != set(refund.deposit_deficits.values_list('pk', flat=True))
            or (effects.get(CASH_DEPOSIT_RECOVERY_VERSION) != 1 if deficit_ids else CASH_DEPOSIT_RECOVERY_VERSION in effects)):
        raise ValidationError('双陪退款的实际追回或押金范围待核对')
    return ids


def verify_deposit_origin(execution, deficit):
    from .negotiation_execution import verify_execution_request
    from .negotiation_proposals import _decisions, _verified
    from .negotiation_termination import verify_termination_evidence
    from .precise_negotiation import verify_refund
    from .precise_team_negotiation import linked_rounds

    link = linked_rounds(execution)
    receipts = (link.previous, link.execution) if link else (execution,)
    for receipt in receipts:
        proposal = receipt.proposal
        episode = copy(proposal.case)
        episode.created_at, episode.client_request_id = proposal.case_opened_at, proposal.case_request_id
        _verified(episode, proposal)
        _decisions(episode, proposal)
        verify_execution_request(receipt)
        verify_termination_evidence(receipt)
    verify_refund(execution, lock_sources=False)
    if not execution.shares.filter(deposit_deficit=deficit, account_id=deficit.account_id,
                                  deposit_deduction=deficit.amount).exists():
        raise ValidationError('双陪原押金扣款归属待核对')
