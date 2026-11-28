"""Post and verify the store difference on an original gift refund."""
from dataclasses import dataclass

from django.conf import settings

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units


ROUNDING = 'rounding_to_store'
STORE_REMARK = '礼物退款取整差额：'


def amount_in_hundredths(original_provider_amount):
    # The provider bears the next whole coin. The original GIFT credit is
    # reversed exactly and the difference is a separate transfer.
    remainder = -original_provider_amount % LEGACY_COIN_UNITS
    return convert_coin_units(remainder, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


@dataclass(frozen=True)
class GiftRefundRounding:
    refund_id: int
    debit: Transaction
    credit: Transaction

    def evidence(self):
        return {'amount': self.credit.amount, 'coin_units_per_coin': COIN_HUNDREDTHS,
                'provider_wallet_id': self.debit.wallet_id, 'store_wallet_id': self.credit.wallet_id,
                'debit_id': self.debit.pk, 'credit_id': self.credit.pk}


def _remarks(order, refund):
    suffix = f'{order.order_no}（退款 {refund.pk}）'
    return f'礼物退款取整承担：{suffix}', f'{STORE_REMARK}{suffix}'


def post(order, refund, wallets, plan):
    from .refunds import RefundError

    provider = wallets[plan['provider_wallet_id']]
    store = wallets[plan['store_wallet_id']]
    amount = plan['amount']
    if provider.balance < amount or store.balance + amount > coin_amount_limit(COIN_HUNDREDTHS):
        raise RefundError('礼物退款取整差额待核对', code='REFUND_RECOVERY_INSUFFICIENT')
    debit_remark, credit_remark = _remarks(order, refund)
    def move(wallet, kind, delta, remark):
        before = wallet.balance
        wallet.balance += delta
        wallet.save(update_fields=['balance'])
        return Transaction.objects.create(wallet=wallet, order=order, tx_type=kind, amount=delta,
            coin_units_per_coin=COIN_HUNDREDTHS, balance_before=before, balance_after=wallet.balance,
            operator_id=refund.operator_id, operator_account_id=refund.operator_account_id, remark=remark)

    return GiftRefundRounding(
        refund.pk,
        move(provider, Transaction.TxType.REFUND, -amount, debit_remark),
        move(store, Transaction.TxType.SHOP_INCOME, amount, credit_remark),
    )


def read(order, refund, marker):
    """Check the two real movements before separating them from original credits."""
    fields = ('amount', 'coin_units_per_coin', 'provider_wallet_id', 'store_wallet_id', 'debit_id', 'credit_id')
    if (not isinstance(marker, dict) or set(marker) != set(fields)
            or any(type(marker[key]) is not int or marker[key] <= 0 for key in fields)
            or marker['coin_units_per_coin'] != COIN_HUNDREDTHS
            or not refund.customer_transaction_id):
        return None
    amount = marker['amount']
    flows = Transaction.objects.select_related('wallet__user').in_bulk((marker['debit_id'], marker['credit_id']))
    debit, credit = flows.get(marker['debit_id']), flows.get(marker['credit_id'])
    if not debit or not credit or debit.pk >= credit.pk or debit.wallet_id == credit.wallet_id:
        return None
    if (debit.wallet.account_id != order.provider_account_id or debit.wallet.user_id != order.provider_id
            or credit.wallet.account_id is not None or not credit.wallet.user_id
            or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or not refund.created_at <= debit.created_at <= credit.created_at <= refund.customer_transaction.created_at
            or credit.pk >= refund.customer_transaction_id):
        return None
    debit_remark, credit_remark = _remarks(order, refund)
    for tx, kind, delta, remark in (
        (debit, Transaction.TxType.REFUND, -amount, debit_remark),
        (credit, Transaction.TxType.SHOP_INCOME, amount, credit_remark),
    ):
        if (tx.order_id != order.pk or tx.tx_type != kind or tx.amount != delta or tx.remark != remark
                or tx.coin_units_per_coin != COIN_HUNDREDTHS or tx.status != Transaction.Status.SUCCESS
                or tx.reversal_of_id or tx.reversals.exists()
                or tx.deposit_pair_id or tx.deposit_owner_id or tx.deposit_business_cycle
                or tx.balance_before + tx.amount != tx.balance_after
                or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)):
            return None
    pair = GiftRefundRounding(refund.pk, debit, credit)
    return pair if pair.evidence() == marker else None
