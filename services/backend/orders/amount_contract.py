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
DISCOUNT_AMOUNTS = ('original_amount', 'boss_discount', 'promo_discount', 'coupon_discount', 'amount')


def _project_fields(data, fields):
    for field in fields:
        amount = data.get(field)
        if amount is not None:
            data[field] = convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def _store_order_amount_units():
    if getattr(settings, 'WALLET_HUNDREDTHS_API_ENABLED', False):
        return new_wallet_coin_units()
    return LEGACY_COIN_UNITS


def order_amount_units(context=None):
    if context is None:
        return _store_order_amount_units()
    if '_order_amount_units' not in context:
        context['_order_amount_units'] = _store_order_amount_units()
    return context['_order_amount_units']


def project_discount_option(option, units):
    if option is None or units == LEGACY_COIN_UNITS:
        return option
    projected = option.copy()
    _project_fields(projected, DISCOUNT_AMOUNTS)
    return projected


def _project_refund_summary(data):
    refund = data.get('refund_summary')
    if refund is not None:
        _project_fields(refund, ('amount', 'original_amount', 'remaining_amount'))
        refund['coin_units_per_coin'] = COIN_HUNDREDTHS
        for record in refund['records']:
            _project_fields(record, ('amount',))


def project_order_amounts(data, context):
    units = context.get('_receipt_coin_units_per_coin')
    if units is None:
        units = order_amount_units(context)
    if units != COIN_HUNDREDTHS:
        return data

    _project_fields(data, ORDER_AMOUNTS)
    data['coin_units_per_coin'] = COIN_HUNDREDTHS
    points = data.get('points_payment')
    if points is not None and points.get('state') == 'CONFIRMED':
        _project_fields(points, ('discount_units',))
        points['coin_units_per_coin'] = COIN_HUNDREDTHS
    precise = data.get('precise_income')
    if 'expected_income' in data and precise is not None:
        amount = precise['expected_income']
        data['expected_income'] = (convert_coin_units(amount, precise['coin_units_per_coin'], COIN_HUNDREDTHS)
                                   if amount is not None else None)
    _project_refund_summary(data)
    return data


def project_report_amounts(data, context, report):
    if order_amount_units(context) != COIN_HUNDREDTHS:
        from wallet.dual_hourly_display import for_report as dual_hourly_display
        dual = dual_hourly_display(report)
        if dual is not None:
            data['expected_income'] = dual.expected_income
            data['payout_amount'] = dual.expected_income if data['status'] == 'APPROVED' else None
        return data

    _project_fields(data, ('amount', 'commission_fixed', 'platform_subsidy_income'))
    data['coin_units_per_coin'] = COIN_HUNDREDTHS
    if data['status'] == 'APPROVED' and data['settlement_status'] == 'REVIEW':
        data.update(expected_income=None, payout_amount=None)
        if 'platform_subsidy_income' in data:
            data['platform_subsidy_income'] = None
    elif data.get('precise_income') is None:
        _project_fields(data, ('expected_income', 'payout_amount'))
    else:
        from wallet.settlement_display import precise_report_income
        precise = precise_report_income(report, include_addons=False)
        units = precise['coin_units_per_coin']
        expected, posted = precise['expected_income'], precise['posted_income']
        data['expected_income'] = convert_coin_units(expected, units, COIN_HUNDREDTHS) if expected is not None else None
        if data.get('platform_subsidy_income') is not None:
            # The direct subsidy is the provider's whole entitlement on a zero-payment order.
            data['platform_subsidy_income'] = data['expected_income']
        award = posted if posted is not None else expected
        data['payout_amount'] = (convert_coin_units(award, units, COIN_HUNDREDTHS)
                                 if data['status'] == 'APPROVED' and award is not None else None)
    _project_refund_summary(data)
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
