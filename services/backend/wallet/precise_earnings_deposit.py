"""Verify an earnings deduction against the posted income and both deposit movements."""
from django.conf import settings
from django.db.models import Q

from .models import PreciseEarningsDeposit, Transaction
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


_POSTING_RELATIONS = (
    'profile', 'income_transaction__wallet', 'income_transaction__order',
    'provider_transaction', 'store_transaction__wallet__user',
)


def _valid_transaction(tx, kind, units=COIN_HUNDREDTHS):
    return (tx.tx_type == kind and tx.status == Transaction.Status.SUCCESS
            and tx.coin_units_per_coin == units and not tx.reversal_of_id
            and tx.balance_before + tx.amount == tx.balance_after and not tx.reversals.exists())


def verify_earnings_deposit(posting):
    income, debit, credit = posting.income_transaction, posting.provider_transaction, posting.store_transaction
    amount = posting.paid_after - posting.paid_before
    cycle = posting.account_business_cycle
    order = income.order
    if (not order or not income.wallet.account_id or amount <= 0 or not cycle
            or income.wallet.account_id != posting.profile.account_id or income.wallet.user_id != posting.profile.user_id
            or order.service_deposit_percent != posting.income_percent
            or amount != min(income.amount * posting.income_percent // 100, posting.deposit_required - posting.paid_before)
            or any(row.order_id != order.pk or row.deposit_owner_id != income.wallet.account_id
                   or row.deposit_business_cycle != cycle for row in (debit, credit))
            or debit.wallet_id != income.wallet_id or debit.amount != -amount or credit.amount != amount
            or credit.wallet.account_id or not credit.wallet.user
            or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or not income.pk < debit.pk < credit.pk or credit.deposit_pair_id != debit.pk
            or debit.balance_before != income.balance_after
            or not _valid_transaction(income, Transaction.TxType.INCOME)
            or not _valid_transaction(debit, Transaction.TxType.DEPOSIT)
            or not _valid_transaction(credit, Transaction.TxType.DEPOSIT_INCOME)):
        raise ValueError('收益抵扣押金的原收益或配对流水待核对')
    return amount


def verify_order_deposits(order, *, income_cycles, verified_addon_debits=(), later_addon_debits=(), before=None):
    from orders.precise_settlement import assignment_precedes_deposit_gap
    from .income import valid_release_transaction
    from .models import IncomeHold, RefundDepositRecoveryPermit, RefundDepositRepayment
    from .refund_deposit import _verify_direct_deficit

    postings = (PreciseEarningsDeposit.objects.filter(income_transaction__order=order)
                .select_related(*_POSTING_RELATIONS))
    if before is not None:
        postings = postings.filter(Q(income_transaction__created_at__lt=before)
            | Q(provider_transaction__created_at__lt=before) | Q(store_transaction__created_at__lt=before))
    movements = set(verified_addon_debits)
    for posting in postings:
        if income_cycles.get(posting.income_transaction_id) != posting.account_business_cycle:
            raise ValueError('押金抵扣没有可核对的原席位收益')
        verify_earnings_deposit(posting)
        movements.update((posting.provider_transaction_id, posting.store_transaction_id))
    repaid = RefundDepositRepayment.objects.filter(application__source_transaction__order=order).select_related(
        'deficit__profile', 'application__source_transaction', 'provider_transaction__wallet', 'store_transaction__wallet__user')
    if before is not None:
        repaid = repaid.filter(Q(application__source_transaction__created_at__lt=before)
            | Q(provider_transaction__created_at__lt=before) | Q(store_transaction__created_at__lt=before))
    for repayment in repaid:
        application, gap = repayment.application, repayment.deficit
        source = application.source_transaction
        cycle = income_cycles.get(source.pk)
        if source.tx_type == Transaction.TxType.EARNINGS_RELEASE:
            hold = IncomeHold.objects.filter(release_transaction=source).select_related(
                'income_transaction', 'release_transaction').first()
            if hold and valid_release_transaction(hold):
                cycle = income_cycles.get(hold.income_transaction_id)
        permits = list(RefundDepositRecoveryPermit.objects.filter(
                profile_id=gap.profile_id, account_id=gap.account_id, order=order, income_application=application,
                closed_at__isnull=False, close_reason__in=('GAP_PAID', 'INCOME_SETTLED')).values_list('created_at', 'closed_at')[:2])
        if not cycle or gap.account_business_cycle != cycle or application.created_at < source.created_at:
            raise ValueError('补押金缺少原席位收入及接单凭证')
        if permits:
            if len(permits) != 1 or permits[0][0] > source.created_at or permits[0][1] < permits[0][0]:
                raise ValueError('补押金缺少原席位收入及接单凭证')
        else:
            plan = order.precise_settlement
            share = plan.shares.filter(provider_account_id=gap.account_id).select_related('assignment').first()
            if not share or not assignment_precedes_deposit_gap(plan, share, gap):
                raise ValueError('补押金缺少原席位收入及接单凭证')
        _verify_direct_deficit(gap, repayment.store_transaction.wallet, lock=False)
        movements.update((repayment.provider_transaction_id, repayment.store_transaction_id))
    observed = order.transactions.filter(status=Transaction.Status.SUCCESS,
        tx_type__in=(Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME))
    if before is not None:
        observed = observed.filter(created_at__lt=before)
    if movements != set(observed.exclude(pk__in=later_addon_debits).values_list('pk', flat=True)):
        raise ValueError('订单存在未核对的押金流水')


def verify_deposit_refund_pair(refund, credit, *, account_id, cycle, units=COIN_HUNDREDTHS):
    if (refund.amount <= 0 or refund.order_id or not refund.operator_account_id
            or refund.wallet.account_id != account_id or refund.deposit_owner_id != account_id
            or refund.deposit_business_cycle != cycle
            or not _valid_transaction(refund, Transaction.TxType.DEPOSIT, units)
            or not credit or credit.deposit_pair_id != refund.pk or credit.amount != -refund.amount
            or credit.order_id or credit.deposit_owner_id != account_id or credit.deposit_business_cycle != cycle
            or credit.operator_account_id != refund.operator_account_id or credit.wallet.account_id
            or not credit.wallet.user or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or not _valid_transaction(credit, Transaction.TxType.DEPOSIT_INCOME, units)):
        raise ValueError('陪玩退押金缺少可核对的门店配对凭证')
    return refund.amount


def verify_earnings_deposit_balance(profile, wallet, store_wallet):
    """Reconcile the current cycle while the profile and both wallets are locked."""
    from .refund_deposit import _verify_deposit_sources

    cycle = profile.deposit_business_cycle
    deposits = list(wallet.transactions.filter(tx_type=Transaction.TxType.DEPOSIT,
        status=Transaction.Status.SUCCESS, deposit_owner_id=profile.account_id,
        deposit_business_cycle=cycle).order_by('pk'))
    legacy = [row for row in deposits if row.coin_units_per_coin == LEGACY_COIN_UNITS]
    _verify_deposit_sources(profile, wallet, legacy, store_wallet)
    postings = {row.provider_transaction_id: row for row in PreciseEarningsDeposit.objects.filter(
        profile=profile, account_business_cycle=cycle).select_related(*_POSTING_RELATIONS)}
    remaining = 0
    for row in deposits:
        next_balance = remaining - convert_coin_units(row.amount, row.coin_units_per_coin, COIN_HUNDREDTHS)
        if row.coin_units_per_coin == COIN_HUNDREDTHS:
            if row.amount < 0:
                posting = postings.pop(row.pk, None)
                if not posting or (posting.paid_before, posting.paid_after) != (remaining, next_balance):
                    raise ValueError('陪玩已缴押金与原收益抵扣凭证不一致')
                verify_earnings_deposit(posting)
            else:
                counterpart = store_wallet.transactions.filter(deposit_pair=row).first()
                verify_deposit_refund_pair(row, counterpart, account_id=profile.account_id, cycle=cycle)
        if next_balance < 0:
            raise ValueError('陪玩已缴押金发生未核对的超额退还')
        remaining = next_balance
    if postings or remaining != profile.deposit_paid_hundredths:
        raise ValueError('陪玩已缴押金与原资金凭证不一致')
    return remaining

