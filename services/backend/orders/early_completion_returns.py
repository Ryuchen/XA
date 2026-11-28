"""Read the distinct receipts for applied service time or round returns."""
from django.conf import settings

from . import early_completion_hours as hours, precise_round_completion as rounds
from .settlement import SettlementError


def has_posted_return(order):
    return hours.has_posted_return(order) or (order.price_unit_snapshot == '局'
            and order.refund_records.filter(benefit_effects__has_key=rounds.RECEIPT).exists())


def posted_return(order):
    return hours.posted_return(order) or rounds.posted_return(order)


def is_completion_refund(refund):
    return (hours.is_hourly_refund(refund)
            or isinstance(refund.benefit_effects, dict) and rounds.RECEIPT in refund.benefit_effects)


def verify_refund(order, refund):
    if hours.is_hourly_refund(refund):
        return hours.verify_refund(order, refund)
    rounds.verify_refund(order, refund)
    return refund.customer_transaction


def verify_completion_receipt(order):
    if hours.verify_completion_receipt(order) or rounds.posted_return(order):
        return True
    if rounds.agreed_precise_rounds(order):
        raise SettlementError('原局单结单缺少提前完成执行凭证')
    return False


def lock_payroll_events_for_completion(order_id):
    if settings.EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED and settings.PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED:
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()
    else:
        hours.lock_payroll_events_for_completion(order_id)
