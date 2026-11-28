"""Project order pricing and refund amounts without rewriting their source records."""

from django.conf import settings

from wallet.models import new_wallet_coin_units
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


ORDER_AMOUNTS = (
    'amount', 'original_amount', 'unit_price_snapshot',
    'boss_discount', 'promo_discount', 'coupon_discount', 'commission_fixed',
    'expected_income', 'provider_income', 'inviter_commission', 'shop_income',
    'refund_day_amount', 'settlement_store_funding', 'settlement_addon_contribution',
)
REFUND_PREVIEW_AMOUNTS = (
    'original_amount', 'refunded_amount', 'remaining_amount', 'refund_amount', 'remaining_after_refund',
    'recovery_total', 'referral_store_funding',
)


def _project_fields(data, fields):
    for field in fields:
        amount = data.get(field)
        if amount is not None:
            data[field] = convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def order_amount_units():
    if getattr(settings, 'WALLET_HUNDREDTHS_API_ENABLED', False):
        return new_wallet_coin_units()
    return LEGACY_COIN_UNITS


def project_order_amounts(data, context):
    units = context.get('_receipt_coin_units_per_coin')
    if units is None:
        if '_order_amount_units' not in context:
            context['_order_amount_units'] = order_amount_units()
        units = context['_order_amount_units']
    if units != COIN_HUNDREDTHS:
        return data

    _project_fields(data, ORDER_AMOUNTS)
    data['coin_units_per_coin'] = COIN_HUNDREDTHS
    precise = data.get('precise_income')
    if 'expected_income' in data and precise is not None:
        amount = precise['expected_income']
        data['expected_income'] = (convert_coin_units(amount, precise['coin_units_per_coin'], COIN_HUNDREDTHS)
                                   if amount is not None else None)
    refund = data.get('refund_summary')
    if refund is not None:
        _project_fields(refund, ('amount', 'original_amount', 'remaining_amount'))
        refund['coin_units_per_coin'] = COIN_HUNDREDTHS
        for record in refund['records']:
            _project_fields(record, ('amount',))
    return data


def project_refund_preview(data):
    if order_amount_units() != COIN_HUNDREDTHS or 'coin_units_per_coin' in data:
        return data
    _project_fields(data, REFUND_PREVIEW_AMOUNTS)
    for recovery in data.get('recoveries', ()):
        _project_fields(recovery, ('income_amount', 'held_amount', 'deposit_amount', 'available_required',
                                   'available_balance', 'protected_deposit_amount', 'shortfall'))
    for shortfall in data.get('shortfalls', ()):
        _project_fields(shortfall, ('required', 'available', 'shortfall'))
    data['coin_units_per_coin'] = COIN_HUNDREDTHS
    return data
