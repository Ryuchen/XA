"""Collect original confirmations for a transferred hourly seat."""
from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from rest_framework.exceptions import NotFound

from wallet.models import IdempotencyKey
from wallet.services import claim_idempotency_key, get_wallet
from wallet.settlement_clocks import ClockUnavailable, clock_scope, sample

from . import early_completion_hours as hours
from .dual_hourly_transfer_plan import (
    Confirmation, FixedSegmentDurationExceeded, _checked_seconds, _checked_segment_start, _incoming_completion, _original_source,
    _require_within_aftersale, _seat_segments,
)
from .early_completion_models import TransferredHourlyAgreement, TransferredHourlyConfirmation
from .early_completion_rounds import EarlyCompletionConflict, _body, _participant_cycle
from .financial_lock import lock_existing_order_money
from .reservation_pricing import early_completion_seconds
from .settlement import SettlementError


CONFIRM_SCOPE = 'order.dual-hours.transfer'


class NewConfirmationDurationOutOfRange(SettlementError):
    """A rejected new request with no claimed number and a fixed duration limit."""


def _reject_fixed_duration(actor, key, message):
    if IdempotencyKey.objects.filter(account=actor, request_id=key).exists():
        raise EarlyCompletionConflict('请求编号已用于其他操作')
    raise NewConfirmationDurationOutOfRange(message)


def _segment_for(order, segments, actor):
    if actor.account_type == 'BOSS' and actor.pk == order.customer_account_id:
        return None
    for segment in segments:
        if actor.account_type == 'PROVIDER' and actor.pk == segment.provider_account_id:
            return segment
    raise NotFound('订单或目标席不存在')


def _fingerprint(order_id, seat_number, segment_id, cycle, actual):
    return sha256(f'{order_id}:{seat_number}:{segment_id or 0}:{cycle}:{actual}'.encode()).hexdigest()


def _state(order, seat_number, segments, purchased, agreement, rows, at, viewer_id, *, incoming_end=None):
    expected = {None: (order.customer_account_id, order.business_cycle),
                **{segment.pk: (segment.provider_account_id, segment.provider_business_cycle) for segment in segments}}
    confirmed = {}
    signed = {}
    for row in rows:
        receipt = row.receipt
        if (row.segment_id in signed or expected.get(row.segment_id) != (row.actor_id, row.business_cycle)
                or receipt.account_id != row.actor_id or receipt.scope != CONFIRM_SCOPE
                or receipt.request_fingerprint != _fingerprint(
                    order.pk, seat_number, row.segment_id, row.business_cycle, row.actual_seconds)):
            raise SettlementError('该席的原确认或请求编号待核对')
        signed[row.segment_id] = Confirmation(row.actor_id, row.business_cycle, row.actual_seconds, row.confirmed_at)
        confirmed[row.segment_id] = {
            'id': row.pk, 'confirmed_at': row.confirmed_at.isoformat(),
            'actual_seconds': row.actual_seconds,
        }
        if row.actor_id == viewer_id:
            confirmed[row.segment_id]['client_request_id'] = receipt.request_id

    ordered = [dict(segment_id=segment.pk, confirmation=confirmed.get(segment.pk)) for segment in segments]
    billable = None
    if len(signed) == 3:
        boss = signed.pop(None)
        actual = _checked_seconds(order, segments, boss, signed, at, incoming_end=incoming_end)
        billable = early_completion_seconds(purchased, actual, threshold_seconds=agreement.threshold_seconds)
        if billable >= purchased:
            raise SettlementError('该席实际时长取整后无可退差额')
    return {
        'order_id': order.pk, 'seat_number': seat_number,
        'state': 'CONFIRMED' if billable is not None else (
            'AWAITING_OTHER_PARTY' if rows else 'AWAITING_CONFIRMATIONS'),
        'purchased_seconds': purchased, 'billable_seconds': billable,
        'actual_seconds': confirmed[None]['actual_seconds'] if None in confirmed else None,
        'threshold_seconds': agreement.threshold_seconds if agreement else None,
        'threshold_version': agreement.threshold_version if agreement else None,
        'boss_confirmation': confirmed.get(None), 'segment_confirmations': ordered,
        'coin_units_per_coin': agreement.payment.coin_units_per_coin if agreement else None,
    }


def verified_signatures(order, agreement, segments, at):
    rows = list(agreement.confirmations.select_related('receipt').order_by('pk'))
    if len(rows) != 3 or rows[-1].confirmed_at > at:
        raise SettlementError('该席须取得三方原时长确认')
    for index, row in enumerate(rows):
        state = _state(order, agreement.seat_number, segments, agreement.purchased_seconds,
                       agreement, rows[:index + 1], row.confirmed_at, row.actor_id)
        if state != row.receipt.response:
            raise SettlementError('该席原确认回执待核对')
    if state['state'] != 'CONFIRMED':
        raise SettlementError('该席须取得三方原时长确认')
    return rows


def confirmation(order, seat_number, actor, *, key=None, actual=None):
    """Run inside the API's store transaction with the order already locked."""
    agreement = TransferredHourlyAgreement.objects.filter(order=order).select_related(
        'payment', 'transfer__previous_segment', 'transfer__next_segment').first()
    if agreement:
        if agreement.seat_number != seat_number or agreement.payment.order_id != order.pk:
            raise NotFound('订单或目标席不存在')
        purchased = agreement.purchased_seconds
        segments = (agreement.transfer.previous_segment, agreement.transfer.next_segment)
        if any(segment.attribution.order_id != order.pk for segment in segments):
            raise SettlementError('保存的履约段与原订单不一致')
    else:
        purchased, segments, _ = _seat_segments(order, seat_number)
    outgoing, incoming = segments
    segment = _segment_for(order, segments, actor)
    cycle = _participant_cycle(order, segment, actor)
    segment_id = segment.pk if segment else None
    completed = order.status == order.Status.COMPLETED
    rows = list(agreement.confirmations.select_related('receipt').order_by('pk')) if agreement else []
    if key is None:
        from .dual_hourly_completion_views import _refund_data
        from .dual_hourly_transfer_refund import ready_amount, transferred_refund, verify_transferred_refund

        try:
            clock = sample()
        except ClockUnavailable:
            if not agreement:
                raise
            clock = None
        at = clock.at if clock else rows[-1].confirmed_at if rows else None
        if not agreement:
            _original_source(order, seat_number)
            _require_within_aftersale(order, at)
            _incoming_completion(order, outgoing, incoming, at, required=completed)
        state = _state(order, seat_number, segments, purchased, agreement, rows, at, actor.pk)
        refund = transferred_refund(order) if agreement else None
        if refund:
            verify_transferred_refund(order, refund)
            state.update(_refund_data(order.pk, seat_number, refund))
        if segment is None or segment.pk == incoming.pk:
            amount = None
            if clock and state['state'] == 'CONFIRMED':
                with clock_scope(clock):
                    amount = ready_amount(order, agreement)
            state['ready_refund_amount'] = amount
            state['can_apply_refund'] = amount is not None and segment is not None
        return _body(state)

    fingerprint = _fingerprint(order.pk, seat_number, segment_id, cycle, actual)
    receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
    if receipt:
        if (receipt.request_id, receipt.scope, receipt.request_fingerprint) != (key, CONFIRM_SCOPE, fingerprint):
            raise EarlyCompletionConflict('请求编号已用于其他操作、履约段或实际时长')
        row = next((row for row in rows if row.receipt_id == receipt.pk), None)
        if row is None:
            raise SettlementError('该席原请求编号对应的确认待核对')
        saved = _state(order, seat_number, segments, purchased, agreement,
                       [prior for prior in rows if prior.pk <= row.pk], row.confirmed_at, actor.pk)
        if saved != receipt.response:
            raise SettlementError('该席原请求编号对应的回执待核对')
        return _body(saved, status=201)

    if not settings.EARLY_COMPLETION_HOURS_ENABLED or not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        raise NotFound('双陪小时单按席提前完成尚未开放')
    if any(row.actor_id == actor.pk for row in rows):
        raise EarlyCompletionConflict('本次时长已确认，请使用原请求编号')

    lock_existing_order_money()
    wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                        for_update=True, create=False, bind_missing=False)
    _participant_cycle(order, segment, actor, lock=True)
    payment, source, _ = _original_source(order, seat_number, lock=True)
    current_purchased, current_segments, _ = _seat_segments(order, seat_number)
    if (not wallet or not wallet.is_active or wallet.pk != payment.wallet_id
            or purchased != current_purchased or [seg.pk for seg in current_segments] != [seg.pk for seg in segments]
            or order.dual_hourly_agreements.exists()
            or (agreement and (agreement.payment_id, agreement.source_id) != (payment.pk, source.pk))):
        raise SettlementError('原付款、履约段或席位状态待核对')
    at = sample(fresh=True).at
    _require_within_aftersale(order, at)
    fact = _incoming_completion(order, outgoing, incoming, at, required=completed)
    incoming_end = fact.completed_at if fact else None
    if segment:
        try:
            _checked_segment_start(order, segment, Confirmation(actor.pk, cycle, actual, at), at,
                                   incoming_end=incoming_end)
        except FixedSegmentDurationExceeded as exc:
            _reject_fixed_duration(actor, key, str(exc))
    else:
        if incoming_end and (not outgoing.started_at or not outgoing.completion_image):
            raise SettlementError('原陪玩的履约段凭证待核对')
        available = 0
        fixed_segments = 0
        for part, end in ((outgoing, outgoing.released_at), (incoming, incoming_end or at)):
            if (not part.entry_image or part.started_at is None or part.started_at < part.accepted_at
                    or (part.released_at and not part.completion_image)):
                continue
            start = max(part.started_at, order.in_service_at)
            available += max(0, (min(end, at) - start) // timedelta(seconds=1))
            if incoming_end and start <= end <= at:
                fixed_segments += 1
        if actual > available:
            message = '老板确认时长超出目标席可核对时间'
            if fixed_segments == len(segments):
                _reject_fixed_duration(actor, key, message)
            raise SettlementError(message)
    rules = hours.current_rules() if agreement is None else {
        'threshold_seconds': agreement.threshold_seconds, 'version': agreement.threshold_version,
    }
    if early_completion_seconds(purchased, actual, threshold_seconds=rules['threshold_seconds']) >= purchased:
        raise SettlementError('实际时长取整后无可退差额')
    if not claim_idempotency_key(account=actor, request_id=key, scope=CONFIRM_SCOPE):
        raise EarlyCompletionConflict('请求编号已用于其他操作')
    if agreement is None:
        agreement = TransferredHourlyAgreement.objects.create(
            order=order, seat_number=seat_number, transfer=outgoing.original_transfer_out,
            payment=payment, source=source, purchased_seconds=purchased,
            threshold_seconds=rules['threshold_seconds'], threshold_version=rules['version'])
    receipt = IdempotencyKey.objects.get(account=actor, request_id=key)
    receipt.request_fingerprint = fingerprint
    row = TransferredHourlyConfirmation.objects.create(
        agreement=agreement, segment=segment, actor=actor, receipt=receipt,
        business_cycle=cycle, actual_seconds=actual, confirmed_at=at)
    result = _state(order, seat_number, segments, purchased, agreement, [*rows, row], at, actor.pk,
                    incoming_end=incoming_end)
    receipt.response = result
    receipt.save(update_fields=['request_fingerprint', 'response'])
    return _body(result, status=201)
