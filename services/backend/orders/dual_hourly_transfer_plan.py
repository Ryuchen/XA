"""Verify and price a signed hourly seat before any refund is written."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from stores.db import transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.settlement_clocks import clock_scope, require_clock

from .dual_hourly_coupon import verified as verified_coupon
from .early_completion_hours import (
    _dual_hourly_recharge, _require_dual_hourly_principal_scope, hourly_seat_amounts, shared_coupon_seat_amounts,
)
from .models import Order, OrderOriginalShareTransfer, OrderSegmentFinancialSnapshot, Reservation, ReservationSeat
from .refund_math import _allocate_provider_burden
from .reservation_pricing import HOURLY_UNITS, early_completion_seconds
from .segment_settlement_plan import SegmentSettlementPlan, build_segment_settlement_plan
from .settlement import SettlementError, compute_provider_income


@dataclass(frozen=True)
class Confirmation:
    actor_id: int
    business_cycle: int
    actual_seconds: int
    confirmed_at: datetime


@dataclass(frozen=True)
class TransferredSeatCompletionPlan:
    payment_id: int
    source_id: int
    seat_number: int
    actual_seconds: int
    billable_seconds: int
    refund_amount: int
    provider_deductions: dict[int, int]
    rounding_to_store: int
    settlement: SegmentSettlementPlan


def _seat_segments(order, seat_number):
    if type(seat_number) is not int or seat_number not in (1, 2):
        raise SettlementError('提前完成席位无效')
    reservation = Reservation.objects.filter(order=order, status=Reservation.Status.CONVERTED).first()
    if (not reservation or reservation.required_provider_count != 2 or reservation.service_id != order.service_id
            or reservation.end_time - reservation.start_time != timedelta(minutes=reservation.duration_minutes)
            or (reservation.customer_id, reservation.customer_account_id, reservation.customer_business_cycle)
               != (order.customer_id, order.customer_account_id, order.business_cycle)):
        raise SettlementError('原双陪预约归属或时长待核对')
    seats = {row.number: row for row in reservation.seats.all()}
    if set(seats) != {1, 2} or any(
        row.status != ReservationSeat.Status.CONFIRMED or not row.confirmed_at for row in seats.values()
    ):
        raise SettlementError('原双陪预约席位待核对')

    events = list(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)
                  .select_related('previous_segment', 'next_segment', 'previous_segment__attribution')[:2])
    if len(events) != 1 or not events[0].agreement:
        raise SettlementError('目标席须有一笔可核验的原价份额转单')
    event = events[0]
    outgoing, incoming = event.previous_segment, event.next_segment
    seat, other_seat = seats[seat_number], seats[3 - seat_number]
    others = list(outgoing.attribution.segments.exclude(slot=outgoing.slot)[:2])
    if (len(others) != 1 or others[0].released_at or incoming.released_at
            or outgoing.released_at is None or outgoing.released_at != incoming.accepted_at
            or outgoing.released_at != event.created_at
            or (outgoing.attribution_id, outgoing.slot) != (incoming.attribution_id, incoming.slot)
            or (outgoing.provider_account_id, outgoing.provider_business_cycle)
               != (seat.provider_account_id, seat.provider_business_cycle)
            or (others[0].provider_account_id, others[0].provider_business_cycle)
               != (other_seat.provider_account_id, other_seat.provider_business_cycle)
            or len({outgoing.provider_account_id, incoming.provider_account_id, others[0].provider_account_id}) != 3):
        raise SettlementError('转出、接替与另一席原预约归属待核对')
    return reservation.duration_minutes * 60, (outgoing, incoming), others[0]


def _incoming_completion(order, outgoing, incoming, at, *, required=False):
    """Resolve the current seat's own immutable completion from both work records."""
    stints = list(order.work_stints.filter(account_id=incoming.provider_account_id,
        incoming__seat__order=order, incoming__seat__initial_account_id=outgoing.provider_account_id,
        incoming__seat__current_account_id=incoming.provider_account_id,
        incoming__old_account_id=outgoing.provider_account_id, incoming__new_account_id=incoming.provider_account_id,
        incoming__sequence=1, released_at__isnull=True)[:2])
    facts = list(order.provider_completion_facts.filter(provider_account_id=incoming.provider_account_id)[:2])
    if len(stints) != 1:
        raise SettlementError('接替陪玩的原交接履约凭证待核对')
    stint = stints[0]
    if (not required and not facts and not stint.completed_at and not incoming.completion_image):
        return None
    if (len(facts) != 1 or facts[0].segment_id != incoming.pk
            or not incoming.started_at or not incoming.entry_image or not incoming.completion_image
            or not order.in_service_at or facts[0].evidence != incoming.completion_image.name
            or stint.started_at != incoming.started_at or stint.entry_image.name != incoming.entry_image.name
            or stint.completed_at != facts[0].completed_at
            or not max(incoming.started_at, order.in_service_at) <= facts[0].completed_at <= at
            or (order.completed_at and facts[0].completed_at > order.completed_at)):
        raise SettlementError('接替陪玩的本人结单凭证待核对')
    return facts[0]


def _require_within_aftersale(order, at):
    from engagement.confirmation import aftersale_deadline

    if order.status == Order.Status.COMPLETED:
        deadline = aftersale_deadline(order)
        if not deadline or at >= deadline:
            raise SettlementError('该席已过订单售后期限')


class FixedSegmentDurationExceeded(SettlementError):
    """The evidence fixes the segment's upper bound."""


def _checked_segment_start(order, segment, signed, now, *, incoming_end=None):
    if ((signed.actor_id, signed.business_cycle) != (segment.provider_account_id, segment.provider_business_cycle)
            or not segment.entry_image or segment.started_at is None or segment.started_at < segment.accepted_at
            or (segment.released_at and not segment.completion_image)
            or type(signed.actual_seconds) is not int or signed.actual_seconds <= 0):
        raise SettlementError('履约段本人、证据或实际时长待核对')
    started = max(segment.started_at, order.in_service_at)
    ended = segment.released_at or incoming_end
    bound = min(signed.confirmed_at, ended or now)
    if signed.confirmed_at > now or signed.actual_seconds > (bound - started) // timedelta(seconds=1):
        if (ended and started <= ended <= signed.confirmed_at <= now
                and signed.actual_seconds > (ended - started) // timedelta(seconds=1)):
            raise FixedSegmentDurationExceeded('本人确认时长超出履约段可核对时间')
        raise SettlementError('本人确认时长超出履约段可核对时间')
    return started


def _checked_seconds(order, segments, boss, confirmations, now, *, incoming_end=None):
    if (boss.actor_id, boss.business_cycle) != (order.customer_account_id, order.business_cycle):
        raise SettlementError('原订单老板确认人或账号周期待核对')
    if set(confirmations) != {segment.pk for segment in segments}:
        raise SettlementError('目标席须取得各段陪玩的本人时长确认')
    actual = 0
    performed_through = order.in_service_at
    for segment in segments:
        signed = confirmations[segment.pk]
        started = _checked_segment_start(order, segment, signed, now, incoming_end=incoming_end)
        actual += signed.actual_seconds
        performed_through = max(performed_through, started + timedelta(seconds=signed.actual_seconds))
    if (type(boss.actual_seconds) is not int or boss.actual_seconds != actual
            or not performed_through <= boss.confirmed_at <= now):
        raise SettlementError('老板确认时长与该席各履约段合计待核对')
    return actual


def _original_source(order, seat_number, *, lock=False, refund=None):
    if (order.required_provider_count != 2 or order.escort_mode != Order.EscortMode.DOUBLE
            or order.price_unit_snapshot not in HOURLY_UNITS or order.amount != order.original_amount - order.coupon_discount
            or not order.amount or order.is_gift_snapshot or order.source_order_id or order.room_required_snapshot
            or order.experience_kind or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or order.boss_discount or order.promo_discount or (not order.coupon_discount and order.used_coupons.exists())
            or order.inviter_account_id or order.inviter_id or order.inviter_commission or order.promotion_id
            or order.funding_terms is not None or hasattr(order, 'points_redemption')
            or hasattr(order, 'precise_settlement') or order.prestart_handoffs.exists()):
        raise SettlementError('原双陪预约付款不在同席转单提前完成范围')
    if refund is None:
        if (order.status not in (Order.Status.IN_SERVICE, Order.Status.COMPLETED) or not order.in_service_at
                or bool(order.completed_at) != (order.status == Order.Status.COMPLETED)
                or order.payment_status != Order.PaymentStatus.PAID or order.settled_at or order.refunded_at
                or order.consumption_confirmed_at or order.refund_records.exists()
                or order.addon_intents.filter(payment__isnull=False).exists() or order.aftersales.filter(status='OPEN').exists()
                or order.platform_service_fees.exists() or hasattr(order, 'segment_settlement_manifest')
                or order.providers.filter(settled_at__isnull=False).exists()
                or order.transactions.exclude(tx_type=Transaction.TxType.PAY).exists()):
            raise SettlementError('该席须完成报单审核且没有既有资金变动')
    else:
        _require_dual_hourly_principal_scope(order, refund)
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if (len(payments) != 1 or payments[0].coin_units_per_coin != LEGACY_COIN_UNITS
            or payments[0].wallet.coin_units_per_coin != LEGACY_COIN_UNITS or not payments[0].wallet.is_active
            or payments[0].wallet.user_id != order.customer_id):
        raise SettlementError('原双陪预约付款流水待核对')
    payment = payments[0]
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        sources = verified_sources(order, snapshot, lock=lock)
    except ValidationError as exc:
        raise SettlementError('原双陪预约付款来源待核对') from exc
    returned = refund.amount if refund else 0
    if (len(sources) != 1 or sources[0].kind != 'PREPAID' or sources[0].refunded_amount != returned
            or sources[0].amount != order.amount):
        raise SettlementError('原双陪预约的单一未退本金待核对')
    _dual_hourly_recharge(order, payment, sources[0], LEGACY_COIN_UNITS)

    coupon = None
    if order.coupon_discount:
        _, segments, other = _seat_segments(order, seat_number)
        outgoing = segments[0]
        reservation = order.reservation
        seats = list(reservation.seats.all())
        accounts = {outgoing.provider_account_id: outgoing, other.provider_account_id: other}
        assignments = {row.provider_account_id: row for row in order.providers.filter(provider_account_id__in=accounts)}
        if set(assignments) != set(accounts) or any(
            (assignments[seat.provider_account_id].provider_id, assignments[seat.provider_account_id].provider_business_cycle,
             assignments[seat.provider_account_id].released_at)
            != (seat.provider_id, seat.provider_business_cycle, accounts[seat.provider_account_id].released_at)
            for seat in seats
        ):
            raise SettlementError('原共券席位的陪玩归属待核对')
        coupon = verified_coupon(order, payment, reservation, seats, assignments, lock=lock,
                                 transfer=outgoing.original_transfer_out, untouched=other)
    return payment, sources[0], coupon


def incoming_seat_for_early_review(order, segment):
    from django.conf import settings

    if (order.status != Order.Status.IN_SERVICE or segment.released_at
            or not settings.EARLY_COMPLETION_HOURS_ENABLED or not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED):
        return None
    event = getattr(segment, 'original_transfer_in', None)
    if not event:
        return None
    numbers = list(ReservationSeat.objects.filter(reservation__order=order,
        provider_account_id=event.previous_segment.provider_account_id).values_list('number', flat=True)[:2])
    if len(numbers) != 1:
        return None
    try:
        _original_source(order, numbers[0])
        _, segments, _ = _seat_segments(order, numbers[0])
    except SettlementError:
        return None
    return segments if segment.pk == segments[1].pk else None


def can_review_incoming_segment(order, segment, at):
    segments = incoming_seat_for_early_review(order, segment)
    return bool(segments and _incoming_completion(order, *segments, at))


@transaction.atomic
def plan_transferred_seat_completion(order_id, seat_number, *, boss, confirmations, threshold_seconds):
    """Propose a refund from authenticated confirmation evidence for locked recheck at execution."""
    order = Order.objects.select_for_update().get(pk=order_id)
    completed = order.status == Order.Status.COMPLETED
    payment, source, coupon = _original_source(order, seat_number)
    _, segments, _ = _seat_segments(order, seat_number)
    fact = _incoming_completion(order, *segments, require_clock().at, required=completed)
    return _plan(order, seat_number, boss, confirmations, threshold_seconds, payment, source, coupon,
                 incoming_end=fact.completed_at if fact else None)


def _plan(order, seat_number, boss, confirmations, threshold_seconds, payment, source, coupon, *, incoming_end, refund=None):
    purchased, affected, other = _seat_segments(order, seat_number)
    clock = require_clock()
    actual = _checked_seconds(order, affected, boss, confirmations, clock.at, incoming_end=incoming_end)
    billable = early_completion_seconds(purchased, actual, threshold_seconds=threshold_seconds)
    with clock_scope(clock):
        original = build_segment_settlement_plan(order, allow_recorded=refund is not None, _sa08_gross_refund=refund)
    weights = {segment.pk: segment.original_share for segment in affected}
    original_by_id = {line.segment_id: line for line in original.segments}
    if set(original_by_id) != set(weights) | {other.pk} or any(weight <= 0 for weight in weights.values()):
        raise SettlementError('原席实付和各段原价份额待核对')
    rates = dict(OrderSegmentFinancialSnapshot.objects.filter(
        segment_id__in=original_by_id, commission_type='PERCENT',
    ).values_list('segment_id', 'commission_rate'))
    if (set(rates) != set(original_by_id)
            or rates[affected[0].pk] != rates[affected[1].pk]):
        raise SettlementError('同席各段的原比例抽成待核对')
    rate = rates[affected[0].pk]
    if coupon:
        paid_seat, untouched = coupon['seats'][seat_number - 1], coupon['seats'][2 - seat_number]
        if (sum(original_by_id[pk].basis for pk in weights) != paid_seat['paid']
                or original_by_id[other.pk].basis != untouched['paid']
                or (rate, rates[other.pk]) != (paid_seat['rate'], untouched['rate'])
                or original_by_id[other.pk].income != untouched['income']):
            raise SettlementError('原共券成交份额或抽成与履约段不符')
        seat_paid = paid_seat['paid']
    else:
        if (any(original_by_id[pk].basis != weight for pk, weight in weights.items())
                or sum(weights.values()) != original_by_id[other.pk].basis):
            raise SettlementError('原席实付和各段原价份额待核对')
        seat_paid = sum(weights.values())
    income_before = sum(original_by_id[pk].income for pk in weights)
    def hundredths(amount):
        return convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)

    def quote(scale):
        if coupon:
            return shared_coupon_seat_amounts(seat_paid, original=paid_seat['original'], purchased_seconds=purchased,
                                              billable_seconds=billable, commission_rate=rate, coupon=coupon, scale=scale)
        return hourly_seat_amounts(seat_paid * scale, purchased_seconds=purchased,
                                   billable_seconds=billable, commission_rate=rate)

    amounts, exact = quote(1), quote(hundredths(1))
    if (not amounts.refund_amount or income_before != compute_provider_income(seat_paid, commission_rate=rate)
            or (exact.refund_amount, exact.provider_income)
               != (hundredths(amounts.refund_amount), hundredths(amounts.provider_income))):
        raise SettlementError('目标席无可核验的十分位退款和收益差额')
    burden = _allocate_provider_burden(income_before - amounts.provider_income, weights)
    lines = tuple(replace(line, income=line.income - burden.amounts.get(line.segment_id, 0))
                  for line in original.segments)
    if any(line.income < 0 for line in lines):
        raise SettlementError('原履约段收益不足以承担该席提前完成的退款')
    income = {line.account_id: line.income for line in lines}
    shop = original.deal_amount - amounts.refund_amount - sum(income.values())
    if (shop < 0 or shop != amounts.shop_income + original_by_id[other.pk].fee + burden.rounding_to_store_units):
        raise SettlementError('目标席退款、各段收益与门店留存不守恒')
    people = tuple(replace(person, income=income[person.account_id]) for person in original.persons)
    settlement = replace(original, segments=lines, persons=people, store_income=shop)
    return TransferredSeatCompletionPlan(payment.pk, source.pk, seat_number, actual, billable,
                                         amounts.refund_amount, burden.amounts, burden.rounding_to_store_units, settlement)
