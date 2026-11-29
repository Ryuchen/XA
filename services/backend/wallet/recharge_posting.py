"""Record the principal and any earned gift in the locked wallet's unit."""
from stores.db import transaction

from .models import Transaction


def post_recharge_assets(record, wallet, *, default_topup_remark, default_gift_remark):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('充值流水必须与充值记录同事务提交')
    operator = {'operator_id': record.operator_id, 'operator_account_id': record.operator_account_id}
    record.recharge_tx = Transaction.objects.create(
        wallet=wallet, amount=record.amount, coin_units_per_coin=wallet.coin_units_per_coin,
        tx_type=Transaction.TxType.TOPUP, balance_before=wallet.balance, balance_after=wallet.balance + record.amount,
        remark=record.remark or default_topup_remark, **operator)
    wallet.balance += record.amount
    wallet.total_recharge += record.amount
    if record.gift_amount > 0:
        record.gift_tx = Transaction.objects.create(
            wallet=wallet, amount=record.gift_amount, coin_units_per_coin=wallet.coin_units_per_coin,
            tx_type=Transaction.TxType.GIFT, balance_before=wallet.balance,
            balance_after=wallet.balance + record.gift_amount, remark=record.remark or default_gift_remark, **operator)
        wallet.balance += record.gift_amount
        wallet.total_gift += record.gift_amount
    wallet.save(update_fields=['balance', 'total_recharge', 'total_gift'])
    record.save(update_fields=['recharge_tx', 'gift_tx'])
