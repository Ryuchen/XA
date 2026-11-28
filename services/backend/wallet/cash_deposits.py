"""Reconcile cash receipts in fen with the original store deposit movements."""
from django.conf import settings
from django.utils import timezone

from .models import CashDepositTopup, DepositPaymentSnapshot, RefundDepositDeficit, RefundDepositRepayment, Transaction
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units, legacy_coin_units_to_hundredths
from .precise_earnings_deposit import verify_deposit_refund_pair


def valid_cash_topup(topup):
    tx = topup.platform_transaction
    if tx.coin_units_per_coin == COIN_HUNDREDTHS:
        if (tx.deposit_owner_id, tx.deposit_business_cycle) != (topup.account_id, topup.account_business_cycle):
            return False
    elif topup.paid_tail_hundredths:
        return False
    return (topup.amount > 0 and topup.paid_after == topup.paid_before + topup.amount
            and tx.tx_type == Transaction.TxType.DEPOSIT_INCOME and tx.status == Transaction.Status.SUCCESS
            and convert_coin_units(tx.amount, tx.coin_units_per_coin, COIN_HUNDREDTHS)
                == legacy_coin_units_to_hundredths(topup.amount)
            and tx.operator_account_id == topup.operator_id and not tx.order_id and not tx.deposit_pair_id
            and not tx.wallet.account_id and tx.wallet.user and tx.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME
            and tx.balance_after == tx.balance_before + tx.amount and tx.created_at <= topup.created_at
            and not tx.reversal_of_id and not tx.reversals.exists())


def _verified_wallet_debit(row, profile, wallet, store_wallet):
    debit, credit = row.provider_transaction, row.platform_transaction
    cycle = profile.deposit_business_cycle
    return (row.account_id == profile.account_id and row.paid_after == row.paid_before + row.amount
            and 0 < row.amount <= row.paid_after <= row.target_snapshot
            and credit.deposit_pair_id == debit.pk and debit.pk < credit.pk
            and debit.wallet_id == wallet.pk and credit.wallet_id == store_wallet.pk
            and debit.tx_type == Transaction.TxType.DEPOSIT and credit.tx_type == Transaction.TxType.DEPOSIT_INCOME
            and (debit.amount, credit.amount) == (-row.amount, row.amount)
            and all(tx.coin_units_per_coin == LEGACY_COIN_UNITS and tx.status == Transaction.Status.SUCCESS
                    and not tx.order_id and not tx.reversal_of_id and not tx.reversals.exists()
                    and tx.deposit_owner_id == profile.account_id and tx.deposit_business_cycle == cycle
                    and tx.balance_before + tx.amount == tx.balance_after and tx.created_at <= row.created_at
                    for tx in (debit, credit)))


def verify_cash_deposit_balance(profile, wallet, store_wallet, *, now=None):
    """Reconcile the cycle and return the verified payment time for the refund clock."""
    now = now or timezone.now()
    cycle = profile.deposit_business_cycle
    if not cycle:
        if not profile.deposit_paid_hundredths:
            return
        raise ValueError('现金押金账号周期待核对')
    movements = []
    receipts = CashDepositTopup.objects.filter(profile=profile, account_business_cycle=cycle).select_related(
        'platform_transaction__wallet__user', 'source_registration')
    for row in receipts:
        registration = row.source_registration
        before = legacy_coin_units_to_hundredths(row.paid_before) + row.paid_tail_hundredths
        amount = legacy_coin_units_to_hundredths(row.amount)
        if row.kind == CashDepositTopup.Kind.INITIAL:
            has_receipt = (registration and registration.status == 'APPROVED'
                           and registration.account_id == profile.account_id and not before
                           and registration.deposit_mode == 'CASH' and registration.reviewer_id == row.operator_id
                           and registration.deposit_paid == row.amount and registration.deposit_required == row.target_snapshot)
        else:
            has_receipt = (row.kind == CashDepositTopup.Kind.SUPPLEMENT and not registration
                           and (row.reference_key or row.proof_key)
                           and before + amount <= legacy_coin_units_to_hundredths(row.target_snapshot))
        if (not has_receipt or row.account_id != profile.account_id or row.platform_transaction.wallet_id != store_wallet.pk
                or timezone.is_naive(row.created_at) or row.created_at > now
                or not valid_cash_topup(row)):
            raise ValueError('现金押金收据与原门店流水待核对')
        complete = before + amount >= legacy_coin_units_to_hundredths(row.target_snapshot) > 0
        movements.append((row.platform_transaction_id, before, amount, row.created_at, complete))

    snapshots = DepositPaymentSnapshot.objects.filter(profile=profile, account_business_cycle=cycle).select_related(
        'provider_transaction', 'platform_transaction')
    debits = set()
    for row in snapshots:
        if (timezone.is_naive(row.created_at) or row.created_at > now
                or not _verified_wallet_debit(row, profile, wallet, store_wallet)):
            raise ValueError('现金押金原钱包缴纳的配对流水待核对')
        debits.add(row.provider_transaction_id)
        movements.append((row.platform_transaction_id, legacy_coin_units_to_hundredths(row.paid_before),
                          legacy_coin_units_to_hundredths(row.amount), row.created_at, row.paid_after == row.target_snapshot))

    from orders.gift_refund_deposit import applies, marker_of
    from .refund_deposit import _verify_direct_deficit, verify_income_repayment
    direct = RefundDepositDeficit.objects.filter(profile=profile, account_business_cycle=cycle, source_kind='DIRECT'
        ).select_related('profile', 'source_store_transaction', 'refund__order', 'addon_refund__payment__intent')
    for gap in direct:
        _verify_direct_deficit(gap, store_wallet, lock=False)
        debit = gap.source_store_transaction
        if timezone.is_naive(debit.created_at) or debit.created_at > now:
            raise ValueError('退款押金直接扣款时间待核对')
        if applies(gap):
            # The store debit counts this refund once. Its gift wallet credit is consumed in the same refund.
            debits.add(marker_of(gap.refund)['credit_id'])
        movements.append((debit.pk, None, -gap.amount_hundredths, None, False))

    deposits = wallet.transactions.filter(tx_type=Transaction.TxType.DEPOSIT, status=Transaction.Status.SUCCESS,
        deposit_owner_id=profile.account_id, deposit_business_cycle=cycle).exclude(pk__in=debits).select_related('wallet')
    repayments = {row.provider_transaction_id: row for row in RefundDepositRepayment.objects.filter(
        deficit__profile=profile, deficit__account_business_cycle=cycle).select_related(
        'deficit__profile', 'provider_transaction__wallet', 'store_transaction', 'application__source_transaction')}
    for refund in deposits:
        repayment = repayments.pop(refund.pk, None)
        if repayment:
            amount = verify_income_repayment(repayment, store_wallet)
            credit = repayment.store_transaction
            if (repayment.application.source_transaction.created_at > refund.created_at
                    or refund.created_at > credit.created_at or credit.created_at > now):
                raise ValueError('收益补押金配对时间待核对')
            movements.append((credit.pk, None, amount, None, False))
            continue
        credit = store_wallet.transactions.filter(deposit_pair=refund).select_related('wallet__user').first()
        amount = verify_deposit_refund_pair(refund, credit, account_id=profile.account_id, cycle=cycle,
                                           units=refund.coin_units_per_coin)
        if refund.created_at > credit.created_at or credit.created_at > now:
            raise ValueError('现金押金退还时间待核对')
        movements.append((credit.pk, None, -convert_coin_units(amount, refund.coin_units_per_coin, COIN_HUNDREDTHS),
                          None, False))
    if repayments:
        raise ValueError('收益补押金缺少原陪玩钱包流水')

    balance = 0
    completed_at = None
    seen = set()
    for tx_id, before, change, paid_at, complete in sorted(movements, key=lambda row: row[0]):
        if tx_id in seen:
            raise ValueError('门店押金流水关联了多份原凭证')
        seen.add(tx_id)
        if before is not None and balance != before:
            raise ValueError('现金押金已缴金额与原收据待核对')
        if complete:
            completed_at = max(completed_at, paid_at) if completed_at else paid_at
        balance += change
        if balance < 0:
            raise ValueError('现金押金流水存在未核对的超额退还')
        if not balance:
            completed_at = None
    if balance != profile.deposit_paid_hundredths:
        raise ValueError('现金押金已缴金额与原流水待核对')
    return completed_at
