"""Store-local notices for recorded cash deposits and wallet returns."""
from django.conf import settings
from wallet.money import LEGACY_COIN_UNITS

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, record_intent, require_atomic


def enabled():
    return bool(getattr(settings, 'DEPOSIT_EVENT_NOTICE_RECOVERY_ENABLED', False))


def _amount(value, units=LEGACY_COIN_UNITS):
    from stores.context import current_currency_name
    return f'{value // units} {current_currency_name()}'


def record_topup(topup):
    require_atomic('押金通知须与登记同事务保存')
    from .models import DepositEventNotice
    record_intent(
        DepositEventNotice,
        lookup={'topup': topup},
        defaults={'kind': 'TOPUP', 'account_id': topup.account_id,
                  'business_cycle': topup.account_business_cycle,
                  'preview': f'已登记现金押金 {_amount(topup.amount)}，请查看押金记录。'},
        mismatch_error='现金押金通知来源不一致',
        schedule=lambda pk: deliver(pk),
    )


def record_refund(refund):
    require_atomic('押金退还通知须与流水同事务保存')
    from .models import DepositEventNotice
    record_intent(
        DepositEventNotice,
        lookup={'refund': refund},
        defaults={'kind': 'REFUND', 'account_id': refund.deposit_owner_id,
                  'business_cycle': refund.deposit_business_cycle,
                  'preview': f'押金 {_amount(refund.amount, refund.coin_units_per_coin)} 已退回你的钱包，请查看钱包流水。'},
        mismatch_error='押金退还通知来源不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(notice_id):
    from club_accounts.models import ClubAccount
    from wallet.cash_deposits import valid_cash_topup
    from wallet.models import CashDepositTopup, Transaction
    from .models import DepositEventNotice

    def lock_targets(initial):
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        notice = DepositEventNotice.objects.select_for_update().filter(pk=notice_id).first()
        return notice, account

    def evaluate(notice, account):
        cycle = notice.business_cycle
        valid = type(cycle) is int and cycle > 0
        if valid and notice.kind == 'TOPUP':
            topup = CashDepositTopup.objects.select_related('profile', 'platform_transaction__wallet__user').filter(
                pk=notice.topup_id).first()
            valid = bool(topup and topup.account_id == notice.account_id and topup.profile.account_id == notice.account_id
                         and topup.account_business_cycle == cycle and valid_cash_topup(topup))
        elif valid and notice.kind == 'REFUND':
            tx = Transaction.objects.select_related('wallet').filter(pk=notice.refund_id).first()
            pair = Transaction.objects.select_related('wallet__user').filter(deposit_pair_id=notice.refund_id).first()
            valid = bool(
                tx and tx.deposit_owner_id == notice.account_id and tx.deposit_business_cycle == cycle
                and tx.wallet.account_id == notice.account_id and tx.tx_type == 'DEPOSIT' and tx.status == 'SUCCESS'
                and tx.amount > 0 and tx.balance_after == tx.balance_before + tx.amount
                and not tx.reversal_of_id and not tx.reversals.exists() and pair
                and pair.deposit_owner_id == notice.account_id and pair.deposit_business_cycle == cycle
                and pair.tx_type == 'DEPOSIT_INCOME' and pair.status == 'SUCCESS' and pair.amount == -tx.amount
                and pair.coin_units_per_coin == tx.coin_units_per_coin
                and pair.balance_after == pair.balance_before + pair.amount and pair.wallet.user
                and pair.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME
                and not pair.reversal_of_id and not pair.reversals.exists()
            )
        else:
            valid = False
        if not valid:
            return DeliveryDecision.review('押金流水或原业务周期待核对')
        if not account_matches_cycle(account, cycle, account_type='PROVIDER'):
            return DeliveryDecision.skip('原账号业务周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='SYSTEM',
            title='现金押金已登记' if notice.kind == 'TOPUP' else '押金已退回钱包',
            preview=notice.preview,
            action_url='/pages/wallet/index',
        )

    deliver_intent(
        notice_id,
        model=DepositEventNotice,
        initial_fields=('account_id',),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )
