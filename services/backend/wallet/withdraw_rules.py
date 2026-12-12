"""One store's withdrawal rule snapshot and serialization with edits."""
import hashlib

from django.conf import settings
from stores.db import transaction

from common.canonical_json import digest
from .models import MIN_WITHDRAW_AMOUNT_KEY, WITHDRAW_TAX_RATE_KEY, SystemConfig
from .money import (LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units,
                    submitted_coin_units)

BALANCE_THRESHOLD_KEY = 'withdraw_balance_threshold'
RULES_COIN_UNITS_KEY = 'withdraw_rule_coin_units'
LOCK_KEY = 'withdraw_config_lock'
MAX_AMOUNT = 2147483647
RULES_KEYS = (MIN_WITHDRAW_AMOUNT_KEY, WITHDRAW_TAX_RATE_KEY, BALANCE_THRESHOLD_KEY,
              'club_income_rules_enabled', RULES_COIN_UNITS_KEY)


def lock_withdraw_rules():
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('提现配置锁须在事务内使用')
    # get_or_create's locking fallback can deadlock two first withdrawals on an
    # absent unique key. Only insert (ignoring a concurrent winner) when a plain
    # read misses: INSERT IGNORE on an existing key takes a shared lock, and two
    # shared holders both upgrading to FOR UPDATE would deadlock every time.
    if not SystemConfig.objects.filter(key=LOCK_KEY).exists():
        SystemConfig.objects.bulk_create(
            [SystemConfig(key=LOCK_KEY, value='', remark='提现配置并发锁')], ignore_conflicts=True,
        )
    return SystemConfig.objects.select_for_update().get(key=LOCK_KEY)


def _valid_int(raw, fallback, maximum=MAX_AMOUNT):
    try:
        if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit():
            raise ValueError()
        value = int(raw)
        if value > maximum:
            raise ValueError()
        return value
    except ValueError:
        return fallback


def withdraw_rule_snapshot(*, lock=False):
    """Read a store rule snapshot; writers use current reads after the mutex."""
    rows = SystemConfig.objects.filter(key__in=RULES_KEYS).order_by('key')
    if lock:
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError('提现配置当前读须在持锁事务内执行')
        rows = rows.select_for_update()
    config = dict(rows.values_list('key', 'value'))
    units = submitted_coin_units(config.get(RULES_COIN_UNITS_KEY, LEGACY_COIN_UNITS))
    maximum = coin_amount_limit(units)
    club = config.get('club_income_rules_enabled') == '1'
    # Unconfigured stores preserve their former effective defaults until setup.
    old_min = 0 if club else getattr(settings, 'MIN_WITHDRAW_AMOUNT', 10000)
    minimum = _valid_int(config.get(MIN_WITHDRAW_AMOUNT_KEY),
        convert_coin_units(old_min, LEGACY_COIN_UNITS, units), maximum)
    threshold = _valid_int(config.get(BALANCE_THRESHOLD_KEY),
        convert_coin_units(5000, LEGACY_COIN_UNITS, units) if club else None, maximum)
    rate = _valid_int(config.get(WITHDRAW_TAX_RATE_KEY), getattr(settings, 'WITHDRAW_TAX_RATE', 2), 100)
    values = {'min_amount': minimum, 'balance_threshold': threshold, 'tax_rate': rate}
    if units != LEGACY_COIN_UNITS:
        values['coin_units_per_coin'] = units
    values['version'] = digest(values)
    return values


def withdraw_rules_in_units(rules, units):
    source = rules.get('coin_units_per_coin', LEGACY_COIN_UNITS)
    if units == source:
        return rules
    return {
        'min_amount': convert_coin_units(rules['min_amount'], source, units),
        'balance_threshold': (convert_coin_units(rules['balance_threshold'], source, units)
                              if rules['balance_threshold'] is not None else None),
        'tax_rate': rules['tax_rate'],
        'version': _version_in_units(rules['version'], units),
        'coin_units_per_coin': units,
    }


def _version_in_units(version, units):
    return version if units == LEGACY_COIN_UNITS else hashlib.sha256(f'{version}:{units}'.encode()).hexdigest()


def withdraw_config_fingerprint(*, lock=False):
    rows = SystemConfig.objects.filter(key__in=RULES_KEYS).order_by('key')
    if lock:
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError('提现配置当前读须在持锁事务内执行')
        rows = rows.select_for_update()
    rows = rows.values('id', 'key', 'value', 'updated_at')
    identity = [{'id': row['id'], 'key': row['key'], 'value': row['value'],
                 'updated_at': row['updated_at'].isoformat()} for row in rows]
    return digest(identity)


def withdrawal_setup_snapshot():
    """Do not pair rules read before an edit with the fingerprint after it."""
    from orders.amount_contract import order_amount_units

    for _ in range(3):
        units = order_amount_units()
        before = withdraw_config_fingerprint()
        rules = withdraw_rule_snapshot()
        after = withdraw_config_fingerprint()
        if before == after and units == order_amount_units():
            return {'rules': withdraw_rules_in_units(rules, units), 'fingerprint': _version_in_units(after, units)}
    raise ValueError('提现配置正在变化，请重新读取')


class WithdrawConfigChanged(ValueError):
    pass


def save_withdraw_rules(min_amount, tax_rate, threshold, *, version=None, fingerprint=None, audit=None,
                        coin_units_per_coin=None):
    """Serialize configuration writes with withdrawal applications and confirmation."""
    from orders.amount_contract import order_amount_units
    from .book_write_gate import admit_wallet_write

    with transaction.atomic():
        admit_wallet_write()
        lock_withdraw_rules()
        units = order_amount_units()
        request_units = LEGACY_COIN_UNITS if coin_units_per_coin is None else submitted_coin_units(coin_units_per_coin)
        if units != request_units or (units != LEGACY_COIN_UNITS and version is None and fingerprint is None):
            raise WithdrawConfigChanged('门店金额单位或规则版本已变化，请刷新后重新编辑')
        stored = withdraw_rule_snapshot(lock=True)
        if stored.get('coin_units_per_coin', LEGACY_COIN_UNITS) > units:
            raise WithdrawConfigChanged('门店金额契约尚未恢复，请刷新后重新编辑')
        previous = withdraw_rules_in_units(stored, units)
        if ((version is not None and version != previous['version'])
                or (fingerprint is not None and fingerprint != _version_in_units(withdraw_config_fingerprint(lock=True), units))):
            raise WithdrawConfigChanged('提现规则已被修改，请刷新后重新编辑')
        if units != LEGACY_COIN_UNITS:
            if threshold is None and 'coin_units_per_coin' not in stored:
                raw = SystemConfig.objects.filter(key=BALANCE_THRESHOLD_KEY).values_list('value', flat=True).first()
                if raw is not None:
                    if _valid_int(raw, None) is None:
                        raise WithdrawConfigChanged('原可用余额门槛待核对，请明确填写新门槛')
                    threshold = previous['balance_threshold']
            SystemConfig.objects.update_or_create(key=RULES_COIN_UNITS_KEY,
                defaults={'value': str(units), 'remark': '提现规则原金额单位'})
        SystemConfig.objects.update_or_create(key=MIN_WITHDRAW_AMOUNT_KEY,
            defaults={'value': str(min_amount), 'remark': '最低提现店币（账务单位）'})
        SystemConfig.objects.update_or_create(key=WITHDRAW_TAX_RATE_KEY,
            defaults={'value': str(tax_rate), 'remark': '提现税率（百分比，0-100）'})
        if threshold is not None:
            SystemConfig.objects.update_or_create(key=BALANCE_THRESHOLD_KEY,
                defaults={'value': str(threshold), 'remark': '提现可用余额门槛（账务单位，须严格大于）'})
        current = withdraw_rules_in_units(withdraw_rule_snapshot(lock=True), units)
        if audit:
            audit(previous, current)
        if previous['version'] != current['version']:
            from .notifier import notify_withdraw_config_update
            transaction.on_commit(notify_withdraw_config_update)
        return current
