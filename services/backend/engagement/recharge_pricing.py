"""Per-store prepaid bonus calculation with a serialized configuration snapshot."""
import hashlib
import json

from rest_framework.exceptions import APIException
from stores.db import transaction
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, coin_cash_parts, convert_coin_units
from wallet.models import SystemConfig
from .models import RechargePackage

LOCK_KEY = 'recharge_package_config_lock'


class RechargePackageUnitChanged(APIException):
    status_code = 409
    default_code = 'WALLET_UNIT_CHANGED'
    default_detail = '门店金额单位已变化，请重新读取预存档位'


class RechargePackageUnitUnavailable(APIException):
    status_code = 503
    default_code = 'WALLET_BOOK_READ_UNAVAILABLE'
    default_detail = '门店金额单位暂不可核对，请稍后重试'


def recharge_package_units():
    from orders.amount_contract import order_amount_units

    try:
        return order_amount_units()
    except ValueError as exc:
        raise RechargePackageUnitUnavailable() from exc


def project_recharge_package(row, units):
    if units == LEGACY_COIN_UNITS:
        return row
    return {**row, 'amount': convert_coin_units(row['amount'], LEGACY_COIN_UNITS, units),
            'gift_amount': convert_coin_units(row['gift_amount'], LEGACY_COIN_UNITS, units)}


def lock_recharge_packages():
    connection = transaction.get_connection()
    if not connection.in_atomic_block:
        raise RuntimeError('充值档位锁须在事务内使用')
    locked = SystemConfig.objects.select_for_update()
    config = locked.filter(key=LOCK_KEY).first()
    if config is not None:
        return config
    if connection.vendor == 'mysql':
        # A concurrent first insert must take the exclusive lock directly.
        # Duplicate-key shared locks would deadlock when promoted to FOR UPDATE.
        SystemConfig.objects.bulk_create(
            [SystemConfig(key=LOCK_KEY, value='', remark='预存档位并发锁')],
            update_conflicts=True, update_fields=['key'],
        )
    else:
        SystemConfig.objects.get_or_create(key=LOCK_KEY, defaults={'value': '', 'remark': '预存档位并发锁'})
    return locked.get(key=LOCK_KEY)


def recharge_quote(amount, units=LEGACY_COIN_UNITS):
    limit = coin_amount_limit(units)
    if type(amount) is not int or not 1 <= amount <= limit:
        raise ValueError('充值金额必须为正整数且不超过系统范围')
    if coin_cash_parts(amount, units)[1]:
        raise ValueError('实充金额须能准确换算到人民币分')
    rows = list(RechargePackage.objects.filter(active=True).order_by('-amount', 'id').values('id', 'amount', 'gift_amount'))
    if any(type(row['amount']) is not int or row['amount'] <= 0 or row['gift_amount'] < 0 for row in rows):
        raise ValueError('门店预存档位无效，请先核对配置')
    unit_metadata = {}
    if units != LEGACY_COIN_UNITS:
        unit_metadata = {'coin_units_per_coin': units}
        rows = [project_recharge_package(row, units) for row in rows]
    version_payload = {**unit_metadata, 'packages': rows} if unit_metadata else rows
    version = hashlib.sha256(json.dumps(version_payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    remaining, gift, matches = amount, 0, []
    for row in rows:
        count, remaining = divmod(remaining, row['amount'])
        if count:
            subtotal = count * row['gift_amount']
            gift += subtotal
            if gift > limit:
                raise ValueError('预存赠送总额超过系统范围，请核对档位')
            matches.append({**row, 'count': count, 'gift_total': subtotal})
    return {'amount': amount, 'gift_amount': gift, 'remaining': remaining, 'matches': matches,
            'version': version, 'points_rule': 'VIP_AT_PAYMENT', **unit_metadata}
