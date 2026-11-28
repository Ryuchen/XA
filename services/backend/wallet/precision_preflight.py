"""Check live wallet balances in a single, read-only physical store snapshot."""

from collections import Counter

from django.conf import settings
from django.db.models import Exists, OuterRef, Prefetch

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.models import PointFundingLot
from stores.db import connection, transaction

from .income import valid_freeze_transaction
from .closure_return_sources import CASH_LOT_KINDS
from .models import ClosureReturnCase, ClosureReturnLot, IncomeHold, Transaction, Wallet, WithdrawalRelease, WithdrawRequest
from .money import COIN_HUNDREDTHS, convert_coin_units


CHUNK_SIZE = 500
WALLET_FIELDS = ('balance', 'frozen_amount', 'total_recharge', 'total_gift')
OPEN_WITHDRAWALS = (WithdrawRequest.Status.PENDING, WithdrawRequest.Status.STORE_APPROVED,
                    WithdrawRequest.Status.PLATFORM_APPROVED, WithdrawRequest.Status.PAYMENT_UNKNOWN)


def inspect_live_balances(*, review_limit):
    if connection.vendor != 'mysql' or connection.in_atomic_block or not connection.get_autocommit():
        raise ValueError('整店余额预检需要独立 MySQL 连接')
    with connection.cursor() as cursor:
        cursor.execute('SELECT DATABASE()')
        if cursor.fetchone()[0] != connection.settings_dict['NAME']:
            raise ValueError('当前连接与门店数据库不一致')
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
    with transaction.atomic():
        return _snapshot_balances(review_limit)


def _hundredths(amount, units):
    return convert_coin_units(amount, units, COIN_HUNDREDTHS)


def _valid_debit(tx, wallet, units, amount, kind, status):
    return bool(tx and wallet and tx.wallet_id == wallet.pk and tx.coin_units_per_coin == units
                and wallet.coin_units_per_coin >= units and amount > 0 and tx.amount == -amount
                and tx.tx_type == kind and tx.status == status and not tx.reversal_of_id
                and tx.balance_before + tx.amount == tx.balance_after)


def _snapshot_balances(review_limit):
    reasons = Counter()
    review = []

    def issue(kind, pk, reason):
        reasons[reason] += 1
        if len(review) < review_limit:
            review.append({'kind': kind, 'id': pk, 'reason': reason})

    totals = {field: 0 for field in WALLET_FIELDS}
    wallets = {}
    account_wallets = {}
    units_by_wallet = Counter()
    legacy_owners = dict(LegacyAccountMap.objects.order_by().values_list('legacy_user_id', 'account_id'))
    wallet_rows = Wallet.objects.select_related('account', 'user').only(
        'coin_units_per_coin', *WALLET_FIELDS, 'account__account_type', 'account__business_cycle', 'user__username').order_by('pk')
    for wallet in wallet_rows.iterator(chunk_size=CHUNK_SIZE):
        wallets[wallet.pk] = wallet
        units_by_wallet[wallet.coin_units_per_coin] += 1
        for field in WALLET_FIELDS:
            totals[field] += _hundredths(getattr(wallet, field), wallet.coin_units_per_coin)
        if wallet.account_id:
            account_wallets[wallet.account_id] = wallet
            if wallet.user_id and legacy_owners.get(wallet.user_id) != wallet.account_id:
                issue('WALLET', wallet.pk, 'WALLET_OWNER_MISMATCH')
        elif any(getattr(wallet, field) for field in WALLET_FIELDS) and (
                not wallet.user_id or wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME):
            issue('WALLET', wallet.pk, 'WALLET_OWNER_UNKNOWN')

    lot_balances = Counter()
    for lot in PointFundingLot.objects.order_by('pk').iterator(chunk_size=CHUNK_SIZE):
        wallet = account_wallets.get(lot.account_id)
        if not wallet or wallet.account.account_type != ClubAccount.AccountType.BOSS:
            issue('LOT', lot.pk, 'FUNDING_LOT_OWNER_UNKNOWN')
        elif lot.coin_units_per_coin > wallet.coin_units_per_coin:
            issue('LOT', lot.pk, 'FUNDING_LOT_UNIT_MISMATCH')
        if lot.kind == PointFundingLot.Kind.RECHARGE and lot.remaining and lot.gift_remaining is None:
            issue('LOT', lot.pk, 'FUNDING_LOT_GIFT_UNKNOWN')
        lot_balances[lot.account_id] += _hundredths(lot.remaining, lot.coin_units_per_coin)

    frozen = Counter()
    freeze_types = {'income_holds': 0, 'withdrawals': 0, 'closure_returns': 0}
    unknown_freeze_types = set()

    def recorded_freeze(group, wallet_id, amount, units):
        normalized = _hundredths(amount, units)
        frozen[wallet_id] += normalized
        freeze_types[group] += normalized

    holds = IncomeHold.objects.filter(released_at__isnull=True, cancelled_at__isnull=True).select_related(
        'income_transaction', 'freeze_transaction').prefetch_related(Prefetch(
            'freeze_transaction__reversals', queryset=Transaction.objects.filter(status=Transaction.Status.SUCCESS),
            to_attr='_preflight_reversals')).order_by('pk')
    for hold in holds.iterator(chunk_size=CHUNK_SIZE):
        wallet = wallets[hold.wallet_id]
        units = hold.income_transaction.coin_units_per_coin
        pending = hold.amount - hold.recovered_amount
        if (pending <= 0 or units > wallet.coin_units_per_coin or hold.release_transaction_id
                or not valid_freeze_transaction(hold, reversals=getattr(hold.freeze_transaction, '_preflight_reversals', ()))):
            issue('INCOME_HOLD', hold.pk, 'INCOME_HOLD_SOURCE_UNKNOWN')
            unknown_freeze_types.add('income_holds')
        else:
            recorded_freeze('income_holds', hold.wallet_id, pending, units)

    withdrawals = WithdrawRequest.objects.filter(status__in=OPEN_WITHDRAWALS).select_related('transaction').annotate(
        released=Exists(WithdrawalRelease.objects.filter(withdrawal_id=OuterRef('pk'))),
        repeated=Exists(WithdrawRequest.objects.filter(transaction_id=OuterRef('transaction_id')).exclude(pk=OuterRef('pk'))),
        reversed=Exists(Transaction.objects.filter(reversal_of_id=OuterRef('transaction_id'))),
    ).order_by('pk')
    for item in withdrawals.iterator(chunk_size=CHUNK_SIZE):
        debit = item.transaction
        wallet = wallets.get(debit.wallet_id) if debit else None
        if (not _valid_debit(debit, wallet, item.coin_units_per_coin, item.amount, Transaction.TxType.WITHDRAW,
                             Transaction.Status.PENDING)
                or not item.account_id or item.account_id != wallet.account_id
                or (item.user_id is not None and item.user_id != wallet.user_id)
                or item.released or item.repeated or item.reversed or item.tail_return_transaction_id):
            issue('WITHDRAWAL', item.pk, 'WITHDRAWAL_FREEZE_SOURCE_UNKNOWN')
            unknown_freeze_types.add('withdrawals')
        else:
            recorded_freeze('withdrawals', wallet.pk, item.amount, item.coin_units_per_coin)

    closures = (ClosureReturnCase.objects.filter(status=ClosureReturnCase.Status.FROZEN).select_related('freeze_transaction')
        .annotate(reversed=Exists(Transaction.objects.filter(reversal_of_id=OuterRef('freeze_transaction_id'))))
        .prefetch_related(Prefetch('lots', queryset=ClosureReturnLot.objects.select_related('source_lot'),
                                  to_attr='_preflight_lots')).order_by('pk'))
    for item in closures.iterator(chunk_size=CHUNK_SIZE):
        wallet = wallets[item.wallet_id]
        if (item.account_id != wallet.account_id or wallet.account.account_type != ClubAccount.AccountType.BOSS
                or item.business_cycle != wallet.account.business_cycle or item.reversed or item.migration_review_required
                or not _valid_debit(item.freeze_transaction, wallet, item.coin_units_per_coin, item.principal_units,
                                     Transaction.TxType.CLOSURE_FREEZE, Transaction.Status.SUCCESS)):
            issue('CLOSURE_RETURN', str(item.pk), 'CLOSURE_FREEZE_SOURCE_UNKNOWN')
            unknown_freeze_types.add('closure_returns')
        elif (sum(row.principal_units for row in item._preflight_lots) != item.principal_units
                or any(row.source_lot.account_id != item.account_id or row.source_lot.source_key != row.source_key
                       or row.source_lot.kind != row.source_kind or row.source_kind not in CASH_LOT_KINDS
                       or row.remaining_units != row.principal_units or row.gift_units for row in item._preflight_lots)):
            issue('CLOSURE_RETURN', str(item.pk), 'CLOSURE_FREEZE_LOT_UNKNOWN')
            unknown_freeze_types.add('closure_returns')
        else:
            recorded_freeze('closure_returns', wallet.pk, item.principal_units, item.coin_units_per_coin)

    for wallet in wallets.values():
        if (wallet.account_id and wallet.account.account_type == ClubAccount.AccountType.BOSS
                and lot_balances[wallet.account_id] != _hundredths(wallet.balance, wallet.coin_units_per_coin)):
            issue('WALLET', wallet.pk, 'WALLET_FUNDING_LOT_MISMATCH')
        if frozen[wallet.pk] != _hundredths(wallet.frozen_amount, wallet.coin_units_per_coin):
            issue('WALLET', wallet.pk, 'WALLET_FROZEN_MISMATCH')

    for group in unknown_freeze_types:
        freeze_types[group] = None
    return {'snapshot': 'MYSQL_REPEATABLE_READ', 'coin_units_per_coin': COIN_HUNDREDTHS,
            'balances_verified': not reasons, 'wallet_counts_by_unit': units_by_wallet, 'wallet_totals': totals,
            'lot_balance_coin_hundredths': sum(lot_balances.values()), 'frozen_coin_hundredths': freeze_types,
            'review_reasons': reasons, **({'review': review} if review_limit else {}),
            'notice': '预检核对活批次余额和冻结来源。原流水历史、业务在途写入及切换需按各自凭证复核。'}
