"""Project order pricing and refund amounts without rewriting their source records."""

from django.conf import settings

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


ORDER_AMOUNTS = (
    'amount', 'original_amount', 'unit_price_snapshot',
    'boss_discount', 'promo_discount', 'coupon_discount', 'commission_fixed',
    'expected_income', 'provider_income', 'inviter_commission', 'shop_income',
    'refund_day_amount', 'settlement_store_funding', 'settlement_addon_contribution',
)


def _project_fields(data, fields):
    for field in fields:
        amount = data.get(field)
        if amount is not None:
            data[field] = convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def order_amount_units():
    return COIN_HUNDREDTHS if getattr(settings, 'WALLET_HUNDREDTHS_API_ENABLED', False) else LEGACY_COIN_UNITS


def project_order_amounts(data, *, units=None):
    if (order_amount_units() if units is None else units) != COIN_HUNDREDTHS:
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
