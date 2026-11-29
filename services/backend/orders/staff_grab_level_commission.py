"""Payment-time rates and winning-seat evidence for ordinary staff grabs."""
from django.conf import settings
from django.core import signing
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

PAYMENT_KEY = 'staff_grab_level_commission'
SEATS_KEY = 'staff_grab_level_seats'
SOURCE = 'staff_level_default'


def sign_evidence(order, key, value):
    store = current_store()
    payment_id = order.funding_terms.get('payment_id')
    if not store or type(payment_id) is not int or payment_id < 1:
        raise ValidationError('客服抢单抽成证据缺少本店归属')
    return signing.dumps({'store': store.slug, 'order_id': order.pk, 'payment_id': payment_id,
                          'value': value}, salt=f'orders.{key}.v1')


def _read_evidence(order, key):
    store = current_store()
    raw = order.funding_terms.get(key) if isinstance(order.funding_terms, dict) else None
    if not store or not isinstance(raw, str):
        return None
    try:
        evidence = signing.loads(raw, salt=f'orders.{key}.v1')
    except signing.BadSignature:
        return None
    if (not isinstance(evidence, dict) or evidence.get('store') != store.slug or evidence.get('order_id') != order.pk
            or evidence.get('payment_id') != order.funding_terms.get('payment_id')):
        return None
    return evidence.get('value')


def payment_rules(order):
    return _read_evidence(order, PAYMENT_KEY)


def applies(order):
    return order.commission_source == SOURCE or (isinstance(order.funding_terms, dict) and PAYMENT_KEY in order.funding_terms)


def quote(service):
    from users.models import EscortLevel
    from wallet.models import COMMISSION_RATE_KEY, SystemConfig
    from .commission import TYPE_KEY, integer, metadata

    if (service.commission_policy not in ('REGULAR', 'FUN') or service.game_category_id or service.provider_grade
            or service.commission_override or not settings.BOSS_FUNDING_SELECTION_ENABLED):
        return None
    config = {row.key: row for row in SystemConfig.objects.filter(key__in=(TYPE_KEY, COMMISSION_RATE_KEY))}
    mode = config.get(TYPE_KEY)
    if mode and mode.value != 'PERCENT':
        return None
    row = config.get(COMMISSION_RATE_KEY)
    rate = integer(row.value if row else settings.PLATFORM_COMMISSION_RATE, '门店默认抽成', 100)
    default = {'source': 'global', 'id': row.pk if row else None,
               'version': row.updated_at.isoformat() if row else 'default-v1', 'rate': rate}
    levels = {str(level.pk): {'source': 'level', 'id': level.pk,
                             'version': level.updated_at.isoformat(), 'rate': level.commission_rate}
              for level in EscortLevel.objects.filter(is_active=True).order_by('pk')}
    return {**metadata('PERCENT', None, 0, SOURCE), 'commission_allocation_pending': True,
            'commission_fixed_shares': None, 'provider_shares': None,
            'staff_level_rules': {'version': 1, 'service_id': service.pk, 'default': default, 'levels': levels}}


def maximum_income(rules, amount, seats):
    from .settlement import compute_provider_income

    if (seats not in (1, 2) or not isinstance(rules, dict) or type(rules.get('version')) is not int
            or rules['version'] != 1):
        return None
    default, levels = rules.get('default'), rules.get('levels')
    if (not isinstance(default, dict) or default.get('source') != 'global' or not isinstance(levels, dict)
            or any(not isinstance(row, dict) or row.get('source') != 'level' or type(row.get('id')) is not int
                   or row['id'] < 1 or str(row['id']) != key for key, row in levels.items())):
        return None
    entries = [default, *levels.values()]
    if any(type(row.get('rate')) is not int or not 0 <= row['rate'] <= 100
           or not isinstance(row.get('version'), str) or not row['version'] for row in entries):
        return None
    base = convert_coin_units(amount // seats, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return seats * compute_provider_income(base, commission_rate=min(row['rate'] for row in entries))


def _seat(rules, account_id, cycle, level_id, level_active):
    rule = rules['levels'].get(str(level_id), rules['default']) if level_active else rules['default']
    return {'account_id': account_id, 'business_cycle': cycle,
            'level_id': level_id, 'level_active': level_active, 'rule': rule}


def assign(order, profiles):
    from .settlement import aggregate_order_split, build_provider_shares

    terms = payment_rules(order)
    rules = terms.get('payment_snapshot') if isinstance(terms, dict) else None
    if (not order.commission_allocation_pending or maximum_income(rules, order.amount, len(profiles)) is None
            or rules.get('service_id') != order.service_id or SEATS_KEY in order.funding_terms):
        raise ValueError('客服抢单的付款档位规则待核对')
    # Use the same locked profile and level lookup that checked eligibility.
    seats = [_seat(rules, profile.account_id, profile.account.business_cycle, profile.level_id,
                   bool(profile.level and profile.level.is_active))
             for profile in profiles]
    shares = build_provider_shares(order.amount, [{'commission_rate': seat['rule']['rate']} for seat in seats])
    order.funding_terms = {**order.funding_terms, SEATS_KEY: sign_evidence(order, SEATS_KEY, seats)}
    order.commission_allocation_pending = False
    order.save(update_fields=['funding_terms', 'commission_allocation_pending'])
    return shares, aggregate_order_split(order.amount, shares, 0)


def verify_shares(order, assignments, *, verify_segments=False, released_at=None):
    from .settlement import SettlementError

    terms = payment_rules(order)
    rules = terms.get('payment_snapshot') if isinstance(terms, dict) else None
    seats = _read_evidence(order, SEATS_KEY)
    if (order.commission_allocation_pending or maximum_income(rules, order.amount, order.required_provider_count) is None
            or not isinstance(seats, list) or len(seats) != len(assignments)
            or any(not isinstance(seat, dict) or type(seat.get('account_id')) is not int
                   or type(seat.get('level_active')) is not bool for seat in seats)):
        raise SettlementError('客服抢单的原档位或门店默认分账待核对')
    by_account = {seat['account_id']: seat for seat in seats}
    for row in assignments:
        seat = by_account.get(row.provider_account_id)
        if (not seat or seat != _seat(rules, row.provider_account_id, row.provider_business_cycle,
                                      seat.get('level_id'), seat['level_active'])
                or seat['rule']['rate'] != row.commission_rate or row.commission_type != 'PERCENT'):
            raise SettlementError('客服抢单的原档位或门店默认分账待核对')
    if verify_segments:
        from .models import OrderSegmentFinancialSnapshot

        original = list(OrderSegmentFinancialSnapshot.objects.filter(
            segment__attribution__order=order, segment__released_at=released_at).values_list(
                'segment__provider_account_id', 'segment__provider_business_cycle', 'commission_rate'))
        expected = {(row.provider_account_id, row.provider_business_cycle, row.commission_rate) for row in assignments}
        if len(original) != len(expected) or set(original) != expected:
            raise SettlementError('客服抢单的原履约抽成待核对')
    return by_account


def verify_pending(order):
    if applies(order) and (not order.commission_allocation_pending or SEATS_KEY in order.funding_terms):
        raise ValidationError('待开池客服订单的原档位抽成待核对')
