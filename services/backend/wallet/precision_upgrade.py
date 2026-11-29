"""Exercise the atomic wallet book conversion on the registered test stores."""

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from orders.financial_lock import lock_order_money
from stores.context import current_store
from stores.db import connection, transaction

from .book_write_gate import lock_wallet_book_gate
from .models import SystemConfig, WALLET_COIN_UNITS_KEY, Wallet, WalletBookPause, WalletBookWriteGate, new_wallet_coin_units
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


def _require_disposable_wallet_store():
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
    return store


def _require_pause_request(request_id):
    if not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        raise ValueError('钱包停写门禁尚未启用')
    if not isinstance(request_id, str) or request_id != request_id.strip() or not 0 < len(request_id) <= 64:
        raise ValueError('须提供有效的原停写编号')


def pause_wallet_writes(request_id):
    """Drain enrolled writers in the store before committing the pause."""
    _require_disposable_wallet_store()
    _require_pause_request(request_id)
    with transaction.atomic(durable=True):
        paused, original = lock_wallet_book_gate(exclusive=True)
        receipt = WalletBookPause.objects.filter(pk=request_id).first()
        if receipt:
            if receipt.resumed_at:
                return False
            if (paused, original) == (True, request_id):
                return True
            raise ValueError('原停写回执与当前门禁不一致')
        if paused:
            raise ValueError('已有停写操作，请按原停写编号续办')
        WalletBookPause.objects.create(request_id=request_id)
        WalletBookWriteGate.objects.filter(pk=1).update(paused=True, pause_request_id=request_id)
    return True


def resume_wallet_writes(request_id, *, expected_coin_units):
    """Resume in the expected committed book unit and active amount contract."""
    _require_disposable_wallet_store()
    _require_pause_request(request_id)
    expected_coin_units = submitted_coin_units(expected_coin_units)
    with transaction.atomic(durable=True):
        paused, original = lock_wallet_book_gate(exclusive=True)
        receipt = WalletBookPause.objects.filter(pk=request_id).first()
        if not receipt:
            raise ValueError('须按原停写编号恢复写入')
        if receipt.resumed_at:
            if receipt.resumed_coin_units != expected_coin_units:
                raise ValueError('恢复预期与原停写回执不一致')
            return False
        if (paused, original) != (True, request_id):
            raise ValueError('原停写回执与当前门禁不一致')
        if new_wallet_coin_units() != expected_coin_units:
            raise ValueError('门店实际记账单位与恢复预期不一致')
        if expected_coin_units == COIN_HUNDREDTHS:
            from orders.amount_contract import order_amount_units

            if order_amount_units() != expected_coin_units:
                raise ValueError('三端金额契约尚未切换到百分位，门店继续停写')
            if any(model.objects.exclude(coin_units_per_coin=expected_coin_units).exists()
                   for model in (Wallet, PointFundingLot)):
                raise ValueError('部分钱包或资金批次的实际单位待核对')
        WalletBookWriteGate.objects.filter(pk=1).update(paused=False)
        receipt.resumed_at = timezone.now()
        receipt.resumed_coin_units = expected_coin_units
        receipt.save(update_fields=['resumed_at', 'resumed_coin_units'])
    return True


def convert_live_wallets(*, pause_request_id=None):
    """Convert mutable balances and the default unit in an isolated store."""
    store = _require_disposable_wallet_store()
    require_gate = settings.WALLET_BOOK_WRITE_GATE_ENABLED or pause_request_id is not None
    if require_gate:
        _require_pause_request(pause_request_id)

    factor = COIN_HUNDREDTHS // LEGACY_COIN_UNITS
    with transaction.atomic(durable=True):
        receipt = None
        if require_gate:
            gate = lock_wallet_book_gate(exclusive=True)
            receipt = WalletBookPause.objects.filter(pk=pause_request_id).first()
            if receipt and receipt.conversion_result is not None:
                return receipt.conversion_result
            if not receipt or receipt.resumed_at or gate != (True, pause_request_id):
                raise ValueError('须按原停写编号执行钱包单位转换')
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
        result = {'store': store.slug, 'coin_units_per_coin': COIN_HUNDREDTHS,
                  'changed': stored_unit == LEGACY_COIN_UNITS, 'wallets_converted': old_wallets, 'lots_converted': old_lots,
                  'wallet_totals': baseline['wallet_totals']}
        if receipt:
            receipt.conversion_result = result
            receipt.save(update_fields=['conversion_result'])
        return result
