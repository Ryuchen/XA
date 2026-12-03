"""Original threshold and seat allocations for one shared hourly reservation coupon."""
from django.core import signing
from rest_framework.exceptions import ValidationError

from coupons.models import Coupon, SharedHourlyCouponPayment
from stores.context import current_store
from wallet.money import LEGACY_COIN_UNITS
from .points_coupon_payment import capture as redeemed_coupon, verify_facts
from .reservation_pricing import HOURLY_UNITS
from .settlement import SettlementError, split_settlement_bases


SALT = 'orders.dual-hourly-coupon.v1'


def _seat_rows(seats, assignments, original):
    rows = []
    for seat in sorted(seats, key=lambda seat: seat.number):
        share = assignments[seat.provider_account_id]
        rows.append({
            'seat': seat.number, 'assignment': share.pk, 'account': seat.provider_account_id,
            'cycle': seat.provider_business_cycle, 'original': original[seat.number - 1],
            'paid': share.settlement_base, 'commission_type': share.commission_type,
            'rate': share.commission_rate, 'income': share.provider_income,
        })
    return rows


def _payment_terms(order, payment, reservation, seats, assignments, original):
    store = current_store()
    if not store or order._state.db != store.database_alias:
        raise SettlementError('原付款共券不属于本店订单')
    return {
        'store': store.slug, 'order': order.pk, 'reservation': reservation.pk, 'service': order.service_id,
        'payment': payment.pk, 'units': payment.coin_units_per_coin, 'paid': -payment.amount,
        'minutes': reservation.duration_minutes, 'original': order.original_amount,
        'seats': _seat_rows(seats, assignments, original),
    }


def capture(order, payment, reservation, coupon):
    if (not coupon or coupon.coupon.discount_type != Coupon.DiscountType.THRESHOLD
            or order.required_provider_count != 2 or order.price_unit_snapshot not in HOURLY_UNITS
            or payment.coin_units_per_coin != LEGACY_COIN_UNITS or not order.coupon_discount
            or order.boss_discount or order.promo_discount or order.promotion_id or order.funding_terms is not None):
        return
    seats = list(reservation.seats.order_by('number'))
    assignments = {row.provider_account_id: row for row in order.providers.all()}
    attribution = getattr(order, 'original_attribution', None)
    if attribution:
        portions = dict(attribution.segments.values_list('provider_account_id', 'original_share'))
        if (attribution.status != 'ACTIVE' or attribution.original_amount != order.original_amount
                or attribution.rounding_surplus or set(portions) != set(assignments)):
            return
        original = [portions[seat.provider_account_id] for seat in seats]
    else:
        original = split_settlement_bases(order.original_amount, 2)
    facts = _payment_terms(order, payment, reservation, seats, assignments, original)
    facts.update(coupon=redeemed_coupon(order, coupon), kind=coupon.coupon.discount_type,
                 threshold=coupon.coupon.threshold, face=coupon.coupon.amount,
                 attribution=attribution.pk if attribution else None)
    SharedHourlyCouponPayment.objects.create(payment=payment, coupon=coupon,
                                              signed_terms=signing.dumps(facts, salt=SALT, compress=True))


def verified(order, payment, reservation, seats, assignments, *, lock=False):
    snapshots = SharedHourlyCouponPayment.objects.filter(payment=payment)
    snapshot = (snapshots.select_for_update() if lock else snapshots).first()
    if snapshot is None:
        raise SettlementError('原付款共券条款或席位优惠份额待核对')
    try:
        facts = signing.loads(snapshot.signed_terms, salt=SALT)
    except signing.BadSignature as exc:
        raise SettlementError('原付款共券条款签名待核对') from exc
    rows = facts.get('seats') if isinstance(facts, dict) else None
    if not isinstance(rows, list) or len(rows) != 2 or not all(isinstance(row, dict) for row in rows):
        raise SettlementError('原付款共券缺少两席分摊凭证')
    original = [row.get('original') for row in rows]
    if (not all(type(amount) is int and amount > 0 for amount in original)
            or sum(original) != order.original_amount
            or any(assignments[seat.provider_account_id].settlement_base > original[seat.number - 1] for seat in seats)):
        raise SettlementError('原两席的原价、优惠和成交份额待核对')
    expected = _payment_terms(order, payment, reservation, seats, assignments, original)
    if (any(facts.get(key) != value for key, value in expected.items())
            or facts.get('kind') != Coupon.DiscountType.THRESHOLD
            or type(facts.get('threshold')) is not int or not 0 <= facts['threshold'] <= order.original_amount
            or type(facts.get('face')) is not int or not 0 < order.coupon_discount <= facts['face']
            or not isinstance(facts.get('coupon'), dict) or facts['coupon'].get('user_coupon_id') != snapshot.coupon_id):
        raise SettlementError('原付款共券与当前席位份额不符，须核对')
    try:
        verify_facts(order, facts['coupon'], lock=lock)
    except ValidationError as exc:
        raise SettlementError('原双陪小时单优惠券核销待核对') from exc
    attribution = getattr(order, 'original_attribution', None)
    if facts.get('attribution') != (attribution.pk if attribution else None):
        raise SettlementError('原双陪席位原价分摊凭证待核对')
    if attribution is not None and (
            attribution.status != 'ACTIVE' or attribution.original_amount != order.original_amount
            or attribution.rounding_surplus
            or sorted(attribution.segments.values_list('provider_account_id', 'provider_business_cycle', 'original_share'))
               != sorted((row['account'], row['cycle'], row['original']) for row in facts['seats'])):
        raise SettlementError('原双陪席位原价分摊凭证待核对')
    return facts
