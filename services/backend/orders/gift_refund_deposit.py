"""Cash deposit used to complete an already earned gift's original reversal."""
from dataclasses import dataclass

from django.conf import settings

from wallet.models import RefundDepositDeficit, Transaction
from wallet.money import COIN_HUNDREDTHS


CASH_DEPOSIT = 'cash_deposit'


def applies(gap):
    return bool(gap.coin_units_per_coin == COIN_HUNDREDTHS and gap.refund_id and gap.refund.order.is_gift_snapshot)


def marker_of(refund):
    from .gift_wallet_evidence import GIFT_REFUND_CUTOVER

    effects = refund.benefit_effects
    cutover = effects.get(GIFT_REFUND_CUTOVER) if isinstance(effects, dict) else None
    return cutover.get(CASH_DEPOSIT) if isinstance(cutover, dict) else None


def _remark(refund):
    return f'礼物退款押金补足：{refund.order.order_no}（退款 {refund.pk}）'


@dataclass(frozen=True)
class GiftRefundDeposit:
    deficit: RefundDepositDeficit
    store_debit: Transaction
    credit: Transaction

    def evidence(self):
        return {'amount': self.credit.amount, 'coin_units_per_coin': COIN_HUNDREDTHS,
                'profile_id': self.deficit.profile_id, 'business_cycle': self.deficit.account_business_cycle,
                'provider_wallet_id': self.credit.wallet_id, 'store_wallet_id': self.store_debit.wallet_id,
                'deficit_id': self.deficit.pk, 'store_debit_id': self.store_debit.pk, 'credit_id': self.credit.pk}


def post(refund, profile, wallets, plan, operator, actor):
    from wallet.refund_deposit import _post_precise_cash_deposit, enabled
    from .refunds import RefundError, current_refund_staff

    current_refund_staff(actor)
    provider = wallets[plan['provider_wallet_id']]
    store = wallets[plan['store_wallet_id']]
    amount, cycle = plan['amount'], plan['business_cycle']
    if (not enabled() or profile.pk != plan['profile_id'] or profile.deposit_mode != 'CASH'
            or (profile.account_id, profile.user_id, profile.deposit_business_cycle) != (
                provider.account_id, provider.user_id, cycle)):
        raise RefundError('礼物退款押金账号周期待核对', code='REFUND_DEPOSIT_CYCLE_REVIEW')
    try:
        gap = _post_precise_cash_deposit(refund, profile, provider, store, amount, operator, actor, cycle,
                                         f'{refund.pk}:{profile.pk}')
    except ValueError as exc:
        raise RefundError(str(exc), code='REFUND_DEPOSIT_SOURCE_REVIEW') from exc
    before = provider.balance
    provider.balance += amount
    provider.save(update_fields=['balance'])
    credit = Transaction.objects.create(wallet=provider, order_id=refund.order_id, amount=amount,
        tx_type=Transaction.TxType.DEPOSIT, coin_units_per_coin=COIN_HUNDREDTHS,
        deposit_owner_id=provider.account_id, deposit_business_cycle=cycle,
        balance_before=before, balance_after=provider.balance, operator=operator, operator_account=actor,
        remark=_remark(refund))
    return GiftRefundDeposit(gap, gap.source_store_transaction, credit)


def read(order, refund, marker):
    from wallet.refund_deposit import direct_deficit_debit

    fields = {'amount', 'coin_units_per_coin', 'profile_id', 'business_cycle', 'provider_wallet_id', 'store_wallet_id',
              'deficit_id', 'store_debit_id', 'credit_id'}
    if (not isinstance(marker, dict) or set(marker) != fields
            or any(type(value) is not int or value <= 0 for value in marker.values())
            or marker['coin_units_per_coin'] != COIN_HUNDREDTHS or not refund.customer_transaction_id):
        return None
    gaps = list(refund.deposit_deficits.select_related('profile', 'source_store_transaction__wallet__user')[:2])
    if len(gaps) != 1:
        return None
    gap = gaps[0]
    store = gap.source_store_transaction.wallet
    if (gap.refund_id != refund.pk or gap.account_id != order.provider_account_id
            or gap.profile.user_id != order.provider_id or gap.coin_units_per_coin != COIN_HUNDREDTHS
            or gap.account_business_cycle != (order.gift_provider_business_cycle or 1)
            or store.account_id or not store.user_id or store.user.username != settings.PLATFORM_SYSTEM_USERNAME):
        return None
    try:
        debit = direct_deficit_debit(gap, store)
    except ValueError:
        return None
    credit = Transaction.objects.select_related('wallet').filter(pk=marker['credit_id']).first()
    if (not credit or not debit.pk < credit.pk < refund.customer_transaction_id
            or not refund.created_at <= debit.created_at <= gap.created_at <= credit.created_at
                <= refund.customer_transaction.created_at
            or credit.order_id != order.pk or credit.wallet_id == store.pk
            or (credit.wallet.account_id, credit.wallet.user_id) != (order.provider_account_id, order.provider_id)
            or credit.tx_type != Transaction.TxType.DEPOSIT or credit.status != Transaction.Status.SUCCESS
            or credit.coin_units_per_coin != COIN_HUNDREDTHS or credit.amount != -debit.amount
            or (credit.deposit_owner_id, credit.deposit_business_cycle) != (gap.account_id, gap.account_business_cycle)
            or credit.deposit_pair_id or credit.reversal_of_id or credit.reversals.exists()
            or credit.balance_before < 0 or credit.balance_before + credit.amount != credit.balance_after
            or (credit.operator_id, credit.operator_account_id) != (refund.operator_id, refund.operator_account_id)
            or credit.remark != _remark(refund)):
        return None
    result = GiftRefundDeposit(gap, debit, credit)
    return result if result.evidence() == marker else None
