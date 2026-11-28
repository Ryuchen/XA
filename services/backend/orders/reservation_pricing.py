"""Pricing inputs derived from an appointment, never from client quantities."""

from datetime import timedelta

from rest_framework.exceptions import ValidationError

HOURLY_UNITS = frozenset(('小时', '时', 'hour', '人·小时'))
LEDGER_UNITS_PER_COIN = 10
HOUR_SECONDS = 3600
DEFAULT_EARLY_COMPLETION_THRESHOLD_SECONDS = 45 * 60


def hourly_purchase_minutes(service, start_time, end_time):
    if service.price_unit not in HOURLY_UNITS:
        return None
    duration = end_time - start_time
    if duration <= timedelta(0) or duration % timedelta(hours=1):
        raise ValidationError('小时服务只支持按整小时预约购买')
    return duration // timedelta(minutes=1)


def hourly_minutes(reservation):
    """Return the booked duration for hourly services, otherwise None."""
    if reservation.service.price_unit not in HOURLY_UNITS:
        return None
    if reservation.end_time - reservation.start_time != timedelta(minutes=reservation.duration_minutes):
        raise ValidationError('预约时间与时长不一致，请联系客服核对')
    return hourly_purchase_minutes(reservation.service, reservation.start_time, reservation.end_time)


def early_completion_seconds(purchased_seconds, actual_seconds, *,
                             threshold_seconds=DEFAULT_EARLY_COMPLETION_THRESHOLD_SECONDS):
    if type(purchased_seconds) is not int or purchased_seconds <= 0 or purchased_seconds % HOUR_SECONDS:
        raise ValidationError('原购买时长须为整小时')
    if type(actual_seconds) is not int or actual_seconds <= 0:
        raise ValidationError('实际服务时长须为正整数秒')
    if type(threshold_seconds) is not int or not 0 < threshold_seconds < HOUR_SECONDS:
        raise ValidationError('本店小时单取整门槛待核对')
    complete_hours, remainder = divmod(min(purchased_seconds, actual_seconds), HOUR_SECONDS)
    billable = complete_hours * HOUR_SECONDS
    if remainder:
        billable += HOUR_SECONDS if remainder >= threshold_seconds else HOUR_SECONDS // 2
    return billable


def original_amount(service, units, duration_minutes=None):
    if duration_minutes is None:
        return service.price * units * service.billing_provider_count
    if (service.price_unit not in HOURLY_UNITS or type(duration_minutes) is not int
            or duration_minutes <= 0):
        raise ValidationError('预约时长或服务计价单位无效')
    # The hourly price is in ledger units; customers pay whole store coins.
    numerator = service.price * service.billing_provider_count * duration_minutes
    divisor = 60 * LEDGER_UNITS_PER_COIN
    return ((numerator + divisor - 1) // divisor) * LEDGER_UNITS_PER_COIN


def limited_coupon_basis(service, units, limit_units, duration_minutes=None):
    # One limited unit means an order unit, including each billed provider.
    billed_unit = service.price * service.billing_provider_count
    if duration_minutes is None:
        return billed_unit * min(units, limit_units)
    # The cap applies to the qualifying hours, not the full appointment.
    return billed_unit * min(duration_minutes, limit_units * 60) // 60
