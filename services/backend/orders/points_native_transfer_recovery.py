"""Evidence for the native transfer's wallet and cash-deposit recovery."""
from copy import copy

from django.core import signing
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.models import Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS


KEY = 'native_points_transfer_recovery'
SALT = 'orders.native-points-transfer-recovery.v1'


def remember(posting, refund, item):
    assignment, wallet = item['assignment'], item['wallet']
    facts = {
        'store': current_store().slug, 'refund': refund.pk, 'posting': posting.pk,
        'terms': posting.terms_hash, 'assignment': assignment.pk, 'account': item['account_id'],
        'cycle': assignment.provider_business_cycle, 'wallet': wallet.pk, 'wallet_before': wallet.balance,
        'wallet_amount': item['wallet_units'], 'deposit_amount': item['deposit_units'],
        'deposit_before': item['profile'].deposit_paid_hundredths if item['deposit_units'] else 0,
    }
    refund.benefit_effects = {**refund.benefit_effects, KEY: signing.dumps(facts, salt=SALT)}
    refund.save(update_fields=['benefit_effects'])


def _witness(order, posting, refund):
    from .negotiation_proposals import _decisions, _verified
    from .points_native_transfer_refund import signed, terms, verify_opening
    from .points_negotiation_preview import verified_asset_terms
    from .precise_settlement import _valid_credit

    proposal, proof = posting.proposal, posting.points_refund
    if (not signed(proposal) or proposal.status != 'ACCEPTED' or len(proposal.provider_terms) != 1
            or posting.terms_hash != proposal.terms_hash or posting.accepted_at != proposal.accepted_at
            or posting.operator_id != refund.operator_account_id or proof.refund_id != refund.pk):
        raise ValidationError('原积分转单承担方案待核对')
    term = proposal.provider_terms[0]
    case = copy(proposal.case)
    case.created_at, case.client_request_id = proposal.case_opened_at, proposal.case_request_id
    case.affected_segment_ids = proposal.affected_segment_ids
    _verified(case, proposal)
    _decisions(case, proposal)
    verify_opening(order, case)
    basis, original_term = terms(order, proposal.affected_accounts, proposal.affected_segment_ids,
                                 refund.amount, refund=refund)
    credit = proof.coin_transaction
    assets = verified_asset_terms(proposal)
    if (basis != proposal.precise_basis or original_term != term or not credit
            or proof.coin_units != refund.amount or refund.customer_transaction_id != credit.pk
            or (proof.redemption_id, proof.equivalent_units, proof.coin_units, proof.points_hundredths,
                proof.prepaid_units, proof.gift_units, proof.compensation_units, proof.is_final) != (
                assets['redemption_id'], proposal.refund_units, assets['coin_units'], assets['points_hundredths'],
                assets['prepaid_units'], assets['gift_units'], assets['compensation_units'], assets['is_final'])
            or (credit.wallet_id, credit.operator_id, credit.operator_account_id) != (
                proof.redemption.payment.wallet_id, refund.operator_id, refund.operator_account_id)
            or not _valid_credit(credit, order_id=order.pk, amount=term['burden_units'],
                                 kind=Transaction.TxType.REFUND, units=COIN_HUNDREDTHS)
            or not refund.created_at <= credit.created_at <= posting.created_at):
        raise ValidationError('原积分转单店币返款与承担凭证不一致')
    from engagement.models import PointLedger

    ledger = proof.points_ledger
    if (bool(proof.points_hundredths) != bool(ledger)
            or ledger and ((ledger.account_id, ledger.order_id, ledger.kind, ledger.event_key, ledger.amount,
                            ledger.operator_id) != (
                order.customer_account_id, order.pk, 'ORDER_POINTS_RETURN', f'order:{order.pk}:points-return:{refund.pk}',
                proof.points_hundredths, refund.operator_account_id)
                or not credit.created_at <= ledger.created_at <= posting.created_at)
            or set(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN').values_list('pk', flat=True))
                != ({ledger.pk} if ledger else set())):
        raise ValidationError('原积分转单的积分返还与承担凭证不一致')
    try:
        saved = signing.loads((refund.benefit_effects or {}).get(KEY, ''), salt=SALT)
    except (signing.BadSignature, TypeError) as exc:
        raise ValidationError('原积分转单外部承担凭证待核对') from exc
    assignment = order.providers.filter(pk=saved['assignment'], provider_account_id=term['account_id']).first()
    if (not assignment or not assignment.provider_business_cycle or saved['store'] != current_store().slug
            or (saved['refund'], saved['posting'], saved['terms'], saved['account'], saved['cycle']) != (
                refund.pk, posting.pk, proposal.terms_hash, term['account_id'], assignment.provider_business_cycle)
            or not 0 < term['additional_units'] == saved['wallet_amount'] + saved['deposit_amount']
            or saved['wallet_amount'] != min(saved['wallet_before'], term['additional_units'])
            or not 0 <= saved['deposit_amount'] <= saved['deposit_before']):
        raise ValidationError('原积分转单外部承担与签名方案不一致')
    wallet = Wallet.objects.filter(pk=saved['wallet'], account_id=assignment.provider_account_id,
                                   user_id=assignment.provider_id).first()
    if not wallet:
        raise ValidationError('原接替陪玩钱包归属待核对')
    return saved, assignment, wallet


def _debit(order, posting, refund, saved, wallet):
    rows = list(order.transactions.filter(tx_type=Transaction.TxType.REFUND, amount__lt=0))
    amount = saved['wallet_amount']
    if len(rows) != bool(amount):
        raise ValidationError('积分转单存在无法归属的陪玩钱包扣款')
    if not amount:
        return None
    debit = rows[0]
    if (debit.wallet_id != wallet.pk or debit.coin_units_per_coin != COIN_HUNDREDTHS or debit.amount != -amount
            or debit.status != Transaction.Status.SUCCESS
            or (debit.operator_account_id, debit.operator_id) != (refund.operator_account_id, refund.operator_id)
            or (debit.balance_before, debit.balance_after) != (saved['wallet_before'], saved['wallet_before'] - amount)
            or debit.reversal_of_id or debit.reversals.exists() or debit.created_at < posting.created_at
            or (posting.termination_processed_at and debit.created_at > posting.termination_processed_at)):
        raise ValidationError('接替陪玩的原钱包扣款待核对')
    return debit


def verify(order, posting, refund):
    from wallet.refund_deposit import direct_deficit_debit
    from wallet.refund_deposit_models import RefundDepositDeficit

    term = posting.proposal.provider_terms[0]
    deposit_debits = set(order.transactions.filter(tx_type=Transaction.TxType.DEPOSIT_INCOME, amount__lt=0)
                         .values_list('pk', flat=True))
    if not term['additional_units']:
        if (refund.recovered_amount or KEY in (refund.benefit_effects or {}) or deposit_debits
                or order.transactions.filter(tx_type=Transaction.TxType.REFUND, amount__lt=0).exists()
                or RefundDepositDeficit.objects.filter(refund=refund).exists()):
            raise ValidationError('积分转单存在无法归属的外部退款承担')
        return
    saved, assignment, wallet = _witness(order, posting, refund)
    debit = _debit(order, posting, refund, saved, wallet)
    shares = list(posting.shares.select_related('deposit_deficit__source_store_transaction__wallet__user')[:2])
    if len(shares) != 1:
        raise ValidationError('积分转单原接替段的承担行待核对')
    share = shares[0]
    deposit = share.deposit_deficit
    if ((refund.recovered_amount, refund.recovered_coin_units_per_coin) != (term['additional_units'], COIN_HUNDREDTHS)
            or (share.assignment_id, share.account_id) != (assignment.pk, saved['account'])
            or (share.burden, share.original_income, share.retained_income, share.pending_deduction) != (
                term['burden_units'], term['original_income_units'], 0, term['original_income_units'])
            or (share.wallet_deduction, share.deposit_deduction) != (saved['wallet_amount'], saved['deposit_amount'])
            or (share.wallet_available_before, share.deposit_paid_before) != (saved['wallet_before'], saved['deposit_before'])
            or share.wallet_transaction_id != getattr(debit, 'pk', None)
            or bool(deposit) != bool(saved['deposit_amount'])
            or deposit_debits != ({deposit.source_store_transaction_id} if deposit else set())
            or set(RefundDepositDeficit.objects.filter(refund=refund).values_list('pk', flat=True))
                != ({deposit.pk} if deposit else set())):
        raise ValidationError('原积分转单外部承担与钱包、押金流水不一致')
    if deposit:
        from django.conf import settings
        source = deposit.source_store_transaction
        if ((deposit.refund_id, deposit.account_id, deposit.account_business_cycle) != (
                refund.pk, saved['account'], saved['cycle'])
                or (deposit.amount, deposit.coin_units_per_coin) != (saved['deposit_amount'], COIN_HUNDREDTHS)
                or deposit.profile.user_id != wallet.user_id or source.wallet.account_id or not source.wallet.user_id
                or source.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or source.created_at < (debit or posting).created_at
                or (posting.termination_processed_at and source.created_at > posting.termination_processed_at)):
            raise ValidationError('原积分转单实缴押金扣款待核对')
        try:
            direct_deficit_debit(deposit, source.wallet)
        except ValueError as exc:
            raise ValidationError('原积分转单实缴押金流水待核对') from exc


def require_cash_charge(order, posting, refund, wallet, profile, amount):
    from wallet.deposit_amounts import precise_cash_deposit_ready

    saved, assignment, owner_wallet = _witness(order, posting, refund)
    _debit(order, posting, refund, saved, owner_wallet)
    if (saved['deposit_amount'] != amount or saved['deposit_before'] != profile.deposit_paid_hundredths
            or assignment.provider_account_id != profile.account_id or owner_wallet.pk != wallet.pk or wallet.balance
            or not precise_cash_deposit_ready(profile)):
        raise ValidationError('积分转单的原钱包、确认方案或现金押金待核对')
