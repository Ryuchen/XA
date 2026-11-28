"""Exercise the atomic wallet book conversion on the registered test stores."""

from django.conf import settings
from django.db.models import F

from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from orders.financial_lock import lock_order_money
from stores.context import current_store
from stores.db import connection, transaction

from .models import SystemConfig, WALLET_COIN_UNITS_KEY, Wallet
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units, submitted_coin_units
from .precision_preflight import WALLET_FIELDS, _snapshot_balances


BIGINT_MAX = 2**63 - 1
LOT_FIELDS = ('remaining', 'gift_remaining')


def _normalized_rows(model, fields, *, lock=False):
    rows = model.objects.order_by('pk')
    if lock:
        rows = rows.select_for_update()
    normalized = {}
    originals = 0
    for pk, units, *values in rows.values_list('pk', 'coin_units_per_coin', *fields):
        amounts = tuple(convert_coin_units(amount, units, COIN_HUNDREDTHS) if amount is not None else None for amount in values)
        for field, amount in zip(fields, amounts, strict=True):
            if amount is None:
                continue
            if field in ('total_recharge', 'total_gift'):
                if not -BIGINT_MAX - 1 <= amount <= BIGINT_MAX:
                    raise ValueError('累计钱包金额超出百分位存储范围')
            elif abs(amount) > coin_amount_limit(COIN_HUNDREDTHS):
                raise ValueError('钱包或批次余额超出百分位业务范围')
        normalized[pk] = amounts
        originals += units == LEGACY_COIN_UNITS
    return normalized, originals


def convert_live_wallets():
    """Convert mutable balances and the default unit, preserving original facts.

    The production writer fence is still pending. This entry point is for the
    registered disposable MySQL store databases used by the rollout exercise.
    """
    store = current_store()
    if not store or not settings.ISOLATED_CONTROL_PLANE or store.database_alias == 'default':
        raise ValueError('钱包转换需要已登记的独立隔离店库')
    require_disposable_mysql(connection)
    if connection.in_atomic_block or not connection.get_autocommit():
        raise ValueError('钱包转换需要独立的门店事务')
    with connection.cursor() as cursor:
        cursor.execute('SELECT DATABASE()')
        if cursor.fetchone()[0] != connection.settings_dict['NAME']:
            raise ValueError('当前连接与门店数据库配置不一致')

    factor = COIN_HUNDREDTHS // LEGACY_COIN_UNITS
    with transaction.atomic(durable=True):
        lock_order_money()
        setting, _created = SystemConfig.objects.select_for_update().get_or_create(
            key=WALLET_COIN_UNITS_KEY, defaults={'value': str(LEGACY_COIN_UNITS)})
        stored_unit = submitted_coin_units(setting.value)
        wallets, old_wallets = _normalized_rows(Wallet, WALLET_FIELDS, lock=True)
        lots, old_lots = _normalized_rows(PointFundingLot, LOT_FIELDS, lock=True)
        baseline = _snapshot_balances(0)
        if not baseline['balances_verified']:
            raise ValueError('门店资金余额待核对')
        if stored_unit == COIN_HUNDREDTHS and (old_wallets or old_lots):
            raise ValueError('门店记账单位与现存钱包或批次不一致')
        if stored_unit == LEGACY_COIN_UNITS:
            for model, fields, expected in ((Wallet, WALLET_FIELDS, old_wallets), (PointFundingLot, LOT_FIELDS, old_lots)):
                changed = model.objects.filter(coin_units_per_coin=LEGACY_COIN_UNITS).update(
                    coin_units_per_coin=COIN_HUNDREDTHS, **{field: F(field) * factor for field in fields})
                if changed != expected:
                    raise ValueError('待转换钱包或批次发生变化')
            if (_normalized_rows(Wallet, WALLET_FIELDS) != (wallets, 0)
                    or _normalized_rows(PointFundingLot, LOT_FIELDS) != (lots, 0)):
                raise ValueError('转换前后资金记录不一致')
            completed = _snapshot_balances(0)
            if (not completed['balances_verified'] or completed['wallet_totals'] != baseline['wallet_totals']
                    or completed['lot_balance_coin_hundredths'] != baseline['lot_balance_coin_hundredths']
                    or completed['frozen_coin_hundredths'] != baseline['frozen_coin_hundredths']):
                raise ValueError('转换后余额及冻结来源待核对')
            setting.value = str(COIN_HUNDREDTHS)
            setting.save(update_fields=['value', 'updated_at'])
        return {'store': store.slug, 'coin_units_per_coin': COIN_HUNDREDTHS,
                'changed': stored_unit == LEGACY_COIN_UNITS, 'wallets_converted': old_wallets, 'lots_converted': old_lots,
                'wallet_totals': baseline['wallet_totals']}
