"""Original opening time of a funded discount case after natural completion."""
from django.core import signing
from django.utils import timezone

from engagement.confirmation import aftersale_deadline
from stores.context import current_store
from wallet.settlement_clocks import require_clock, sample

from .precise_discount_funding import allocation_started, permits_order_funding, recorded


OPENING_KEY = 'precise_discount_opening'
SALT = 'orders.precise-discount-aftersale.v1'


def applies(order):
    return recorded(order) and order.status == order.Status.COMPLETED


def accepts_new_case(order):
    return (applies(order) and order.completed_at is not None
            and order.service_clock_version is not None and order.service_aftersale_hours is not None
            and not order.settled_at and order.payment_status == order.PaymentStatus.PAID
            and order.required_provider_count == 1 and order.provider_account_id
            and permits_order_funding(order))


def _in_window(order, opened_at):
    deadline = aftersale_deadline(order)
    return bool(deadline and order.completed_at and opened_at and timezone.is_aware(opened_at)
                and order.completed_at <= opened_at < deadline)


def sample_opening(order):
    """For writes, call after locking the order, case and participant profiles."""
    clock = sample(fresh=True)
    return clock if _in_window(order, clock.at) and not allocation_started(order) else None


def _facts(order, case, opened_at, request_id):
    return [current_store().slug, order.pk, case.pk, request_id, opened_at.isoformat(),
            order.completed_at.isoformat(), aftersale_deadline(order).isoformat(), order.provider_account_id]


def append_opening_evidence(case, clock):
    """Sign the business timestamp from the locked store connection."""
    opened_at = require_clock(clock).at
    if case.created_at != opened_at:
        # auto_now_add overwrites the supplied time on the initial insert.
        type(case).objects.filter(pk=case.pk).update(created_at=opened_at)
        case.created_at = opened_at
        case.history[-1]['created_at'] = opened_at.isoformat()
    case.history[-1][OPENING_KEY] = signing.dumps(
        _facts(case.order, case, opened_at, case.client_request_id), salt=SALT)


def needs_opening_evidence(order, case, opened_at, request_id):
    return bool(recorded(order) and order.completed_at and opened_at
                and (opened_at >= order.completed_at or any(
                    isinstance(entry, dict) and entry.get('client_request_id') == request_id and OPENING_KEY in entry
                    for entry in (case.history if isinstance(case.history, list) else []))))


def verified_completed_opening(order, case, opened_at, request_id):
    """Use the original opening, even if the window has since closed."""
    if (not recorded(order) or case.order_id != order.pk or not request_id or not _in_window(order, opened_at)
            or not isinstance(case.history, list)):
        return False
    entries = [entry for entry in case.history if isinstance(entry, dict) and entry.get('status') == 'OPEN'
               and entry.get('created_at') == opened_at.isoformat() and entry.get('client_request_id') == request_id]
    if len(entries) != 1 or not isinstance(entries[0].get(OPENING_KEY), str):
        return False
    try:
        return signing.loads(entries[0][OPENING_KEY], salt=SALT) == _facts(order, case, opened_at, request_id)
    except signing.BadSignature:
        return False
