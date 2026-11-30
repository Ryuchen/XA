"""Project editable rules without changing their stored units."""
from collections.abc import Mapping

from rest_framework import serializers
from rest_framework.exceptions import APIException

from .money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units, submitted_coin_units


class ConfigCoinUnitChanged(APIException):
    status_code = 409
    default_code = 'WALLET_UNIT_CHANGED'
    default_detail = '门店金额单位已变化，请重新读取配置'


class ConfigCoinUnitUnavailable(APIException):
    status_code = 503
    default_code = 'WALLET_BOOK_READ_UNAVAILABLE'
    default_detail = '门店金额单位暂不可核对，请稍后重新读取配置'


def config_coin_units(context=None):
    from orders.amount_contract import order_amount_units

    try:
        return order_amount_units(context)
    except ValueError as exc:
        raise ConfigCoinUnitUnavailable() from exc


def require_config_coin_units(data, units):
    try:
        submitted = submitted_coin_units(data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
    except ValueError as exc:
        raise serializers.ValidationError({'coin_units_per_coin': str(exc)}) from exc
    if submitted != units:
        raise ConfigCoinUnitChanged()


def canonical_config_amounts(data, fields, units, *, allow_null=False):
    if not isinstance(data, Mapping) or not any(field in data for field in fields):
        return data
    require_config_coin_units(data, units)
    if units == LEGACY_COIN_UNITS:
        return data
    canonical = data.copy()
    integer = serializers.IntegerField(min_value=0, max_value=coin_amount_limit(units), allow_null=allow_null)
    for field in fields:
        if field in data:
            amount = integer.run_validation(data[field])
            try:
                canonical[field] = None if amount is None else convert_coin_units(amount, units, LEGACY_COIN_UNITS)
            except ValueError as exc:
                raise serializers.ValidationError({field: '金额超出配置精度，请重新填写'}) from exc
    return canonical


def project_config_amounts(data, fields, units, *, allow_null=False):
    if units != LEGACY_COIN_UNITS:
        for field in fields:
            if not allow_null or data[field] is not None:
                data[field] = convert_coin_units(data[field], LEGACY_COIN_UNITS, units)
        data['coin_units_per_coin'] = units
    return data
