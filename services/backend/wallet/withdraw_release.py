"""Return one unpaid withdrawal's own freeze and record its money movement."""
from django.conf import settings
from stores.db import transaction

from .models import Transaction, WithdrawalRelease, WithdrawRequest, compute_withdraw_tax
from .money import COIN_HUNDREDTHS, coin_amount_limit, convert_coin_units


def frozen_withdrawal_locked(withdrawal, wallet):
    """Verify the original debit and express its freeze in the current wallet unit."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('提现冻结凭证须在门店资金事务内核对')
    if (wallet is None or wallet.account_id != withdrawal.account_id
            or (withdrawal.user_id is not None and wallet.user_id != withdrawal.user_id)
            or wallet.coin_units_per_coin < withdrawal.coin_units_per_coin or withdrawal.amount <= 0):
        raise ValueError('提现冻结资金状态异常，请核对')
    debit = Transaction.objects.select_for_update().filter(pk=withdrawal.transaction_id).first()
    amount = withdrawal.frozen_amount_in(wallet.coin_units_per_coin)
    if (not debit or debit.wallet_id != wallet.pk or debit.tx_type != Transaction.TxType.WITHDRAW
            or debit.status != Transaction.Status.PENDING or debit.amount != -withdrawal.amount
            or debit.coin_units_per_coin != withdrawal.coin_units_per_coin
            or debit.balance_before + debit.amount != debit.balance_after or debit.reversal_of_id
            or debit.reversals.exists() or wallet.frozen_amount < amount
            or withdrawal.tail_return_transaction_id
            or WithdrawRequest.objects.filter(transaction_id=debit.pk).exclude(pk=withdrawal.pk).exists()
            or WithdrawalRelease.objects.filter(withdrawal=withdrawal).exists()):
        raise ValueError('提现冻结资金状态异常，请核对')
    return debit, amount


def matches_paid_tail(detail, units, retained, tail_id, posted_amount):
    """Check the cash receipt against the independently posted wallet tail."""
    if retained:
        if tail_id is None or posted_amount != retained:
            return False
    elif tail_id is not None:
        return False
    if units != COIN_HUNDREDTHS:
        return True
    return (type(detail.get('coin_units_per_coin')) is int and detail['coin_units_per_coin'] == units
            and type(detail.get('retained_hundredths')) is int and detail['retained_hundredths'] == retained
            and 'tail_return_transaction_id' in detail
            and type(detail['tail_return_transaction_id']) is type(tail_id)
            and detail['tail_return_transaction_id'] == tail_id)


def matches_paid_fee(withdrawal, detail):
    """Check the original payout fee without creating a system wallet."""
    if (not isinstance(detail, dict) or not withdrawal.paid_at or not withdrawal.payout_recorded_at
            or not 0 <= withdrawal.tax_rate <= 100
            or withdrawal.tax_amount != compute_withdraw_tax(withdrawal.amount, withdrawal.tax_rate)
            or withdrawal.actual_amount != withdrawal.amount - withdrawal.tax_amount):
        return False
    fees = list(Transaction.objects.select_related('wallet__user').filter(
        tx_type=Transaction.TxType.WITHDRAW_TAX, remark=f'提现费用：申请 #{withdrawal.pk}')[:2])
    if not withdrawal.tax_amount:
        return not fees and detail.get('fee_transaction_id') is None
    if len(fees) != 1:
        return False
    fee = fees[0]
    units = fee.coin_units_per_coin
    linked = detail.get('fee_transaction_id', fee.pk)
    return (type(linked) is int and linked == fee.pk
            and units >= withdrawal.coin_units_per_coin and fee.wallet.coin_units_per_coin >= units
            and fee.wallet.user_id is not None and fee.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME
            and fee.status == Transaction.Status.SUCCESS and fee.order_id is None
            and fee.amount == convert_coin_units(withdrawal.tax_amount, withdrawal.coin_units_per_coin, units)
            and fee.balance_before + fee.amount == fee.balance_after and not fee.reversal_of_id
            and not fee.reversals.exists() and withdrawal.paid_at <= fee.created_at <= withdrawal.payout_recorded_at)


def release_locked(withdrawal, wallet, *, actor_kind, actor_account=None, platform_actor_id=None, reason=''):
    """Caller holds the withdrawal and wallet locks in the tenant transaction."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('提现解冻必须在门店资金事务内执行')
    if (actor_kind not in ('OWNER', 'STORE', 'PLATFORM')
            or (actor_kind == 'PLATFORM') != (platform_actor_id is not None)
            or (actor_kind == 'PLATFORM') == (actor_account is not None)
            or (actor_kind == 'OWNER' and actor_account.pk != withdrawal.account_id)
            or not isinstance(reason, str) or len(reason) > 255):
        raise ValueError('提现解冻操作人或原因无效')
    debit, amount = frozen_withdrawal_locked(withdrawal, wallet)
    if wallet.balance + amount > coin_amount_limit(wallet.coin_units_per_coin):
        raise ValueError('提现冻结资金状态异常，请核对')
    balance_before, frozen_before = wallet.balance, wallet.frozen_amount
    wallet.balance += amount
    wallet.frozen_amount -= amount
    wallet.save(update_fields=['balance', 'frozen_amount'])
    debit.status, debit.remark = Transaction.Status.FAILED, '提现未付款，冻结金额已退回'
    debit.save(update_fields=['status', 'remark', 'updated_at'])
    return WithdrawalRelease.objects.create(withdrawal=withdrawal, wallet=wallet, original_transaction=debit,
        amount=amount, coin_units_per_coin=wallet.coin_units_per_coin,
        balance_before=balance_before, balance_after=wallet.balance,
        frozen_before=frozen_before, frozen_after=wallet.frozen_amount, actor_kind=actor_kind,
        actor_account=actor_account, platform_actor_id=platform_actor_id, reason=reason)
