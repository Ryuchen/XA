"""Original winner and no-service proof for a staff grab's full return."""
import hashlib
import json

from rest_framework.exceptions import ValidationError

from stores.context import current_store
from .refunds import RefundError, request_fingerprint
from .settlement import SettlementError
from .staff_grab_funding import marked, verify_winning_team

KEY = 'assigned_staff_grab'


def applies(order):
    return marked(order) and bool(order.provider_account_id)


def before_service(order):
    return (applies(order) and order.status == order.Status.GRABBED
            and order.payment_status == order.PaymentStatus.PAID and not order.in_service_at)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _unstarted(order, *, refund):
    from django.db.models import Q
    from engagement.models import ConsumptionConfirmation
    from .models import Order, OrderParticipationSegment, Reservation

    status = order.Status.CANCELLED if refund else order.Status.GRABBED
    paid = order.PaymentStatus.REFUNDED if refund else order.PaymentStatus.PAID
    return (type(order.required_provider_count) is int and order.required_provider_count in (1, 2)
            and type(order.provider_account_id) is int and order.grabbed_at
            and not order.in_service_at and not order.completed_at and not order.settled_at
            and not order.consumption_confirmed_at and not order.commission_allocation_pending
            and order.payment_status == paid and Order.objects.filter(pk=order.pk, status=status).exists()
            and not order.status_logs.filter(Q(action__in=['START', 'COMPLETE', 'TRANSFER'])
                | Q(to_status__in=['IN_SERVICE', 'COMPLETED'])).exists()
            and not order.work_stints.filter(started_at__isnull=False).exists()
            and not OrderParticipationSegment.objects.filter(attribution__order=order).filter(
                Q(started_at__isnull=False) | (Q(entry_image__isnull=False) & ~Q(entry_image=''))
                | (Q(completion_image__isnull=False) & ~Q(completion_image=''))).exists()
            and not order.provider_reports.exists()
            and not order.provider_completion_facts.exists()
            and not order.aftersales.exists()
            and not order.service_funding_allocations.exists()
            and not Reservation.objects.filter(order=order).exists()
            and not ConsumptionConfirmation.objects.filter(order=order).exists())


def basis(order, payment, *, lock=False, refund=None):
    from site_messages.grab_cycle import receipt_cycle
    from .grab_round_facts import latest_round_state
    from .models import OrderGrabPoolOpeningIntent, OrderParticipationSegment
    from .original_share_rules import initial_shares
    from .precise_settlement import verify_plan
    from .precise_settlement_models import OrderPreciseSettlement

    def review():
        return RefundError('客服抢单的原胜出席位或开工记录待核对', code='REFUND_LEDGER_INCOMPLETE')

    store = current_store()
    if not store or not _unstarted(order, refund=refund):
        raise review()
    try:
        state = latest_round_state(order.pk, seats=order.required_provider_count, lock=lock)
    except ValueError as exc:
        raise review() from exc
    if not state or state.status != 'ASSIGNED' or not state.winner_id:
        raise review()
    opening = OrderGrabPoolOpeningIntent.objects.filter(order=order, payment=payment,
        state='OBSERVED', paid_amount=order.amount).first()
    plan = OrderPreciseSettlement.objects.filter(order=order, payment=payment).select_related('payment__wallet').first()
    assigned_at = list(order.status_logs.filter(action='GRAB', from_status='PENDING', to_status='GRABBED',
        operator_id=order.provider_id, operator_account_id=order.provider_account_id).order_by('pk'))
    assignments = list(order.providers.order_by('pk'))
    movements = [payment.pk, refund.customer_transaction_id] if refund else [payment.pk]
    segments = list(OrderParticipationSegment.objects.filter(attribution__order=order).order_by('pk').values_list(
        'pk', 'slot', 'provider_account_id', 'provider_business_cycle', 'original_share', 'released_at'))
    try:
        original = initial_shares(order.original_amount, [row.provider_account_id for row in assignments])
    except ValueError as exc:
        raise review() from exc
    attribution = getattr(order, 'original_attribution', None)
    people = {(slot, row.provider_account_id, row.provider_business_cycle, original_share)
              for slot, (row, (_, original_share)) in enumerate(zip(assignments, original.shares, strict=True), start=1)}
    if (not opening or not plan or plan.finalized_at or plan.shop_transaction_id or len(assigned_at) != 1
            or payment.created_at > order.grabbed_at or order.grabbed_at > assigned_at[0].created_at
            or len(assignments) != order.required_provider_count
            or any(row.released_at or row.settled_at for row in assignments)
            or not attribution or (attribution.original_amount, attribution.rounding_surplus)
                != (order.original_amount, original.rounding_surplus)
            or len(segments) != len(assignments) or any(row[-1] for row in segments)
            or {row[1:5] for row in segments} != people
            or order.transactions.exclude(pk__in=movements).exists()):
        raise review()
    try:
        if order.required_provider_count == 2:
            verify_winning_team(order)
        else:
            seat = assignments[0]
            cycle = receipt_cycle(state.winner, order.provider_account_id, round_id=state.round_id, kind='SINGLE')
            if (not cycle or (seat.provider_id, seat.provider_account_id, seat.provider_business_cycle)
                    != (order.provider_id, order.provider_account_id, cycle)):
                raise review()
        if not refund:
            verify_plan(order, plan, assignments)
    except (SettlementError, ValidationError) as exc:
        raise review() from exc
    if refund:
        _verify_refund_action(order, refund, assigned_at[0])
    shares = list(plan.shares.order_by('pk').values_list('pk', 'assignment_id', 'settlement_base',
        'commission_type', 'commission_rate', 'provider_income', 'version', 'posted_at', 'income_transaction_id'))
    if len(shares) != len(assignments) or any(row[-2] or row[-1] for row in shares):
        raise review()
    return {'store': store.slug, 'opening_id': opening.pk, 'round_id': state.round_id, 'winner_id': state.winner_id,
            'grab_action_id': assigned_at[0].pk, 'payment_id': payment.pk, 'plan_id': plan.pk,
            'plan_amounts': [plan.paid_amount, plan.shop_income, plan.coin_units_per_coin],
            'provider_seats': [[row.pk, row.provider_id, row.provider_account_id, row.provider_business_cycle]
                               for row in assignments],
            'segments': [list(row[:-1]) for row in segments],
            'shares': [list(row[:-2]) for row in shares],
            'funding_terms': fingerprint(order.funding_terms)}


def _verify_refund_action(order, refund, assigned):
    credit = refund.customer_transaction
    logs = list(order.status_logs.filter(action='REFUND', from_status='GRABBED', to_status='CANCELLED',
        operator_id=refund.operator_id, operator_account_id=refund.operator_account_id, reason=refund.reason))
    if (not refund.operator_account_id or refund.operator_account.account_type != 'STAFF'
            or refund.request_fingerprint != request_fingerprint(refund.amount, refund.reason, None)
            or refund.reason != order.cancel_reason or refund.negotiated_allocation or refund.recovery_lines.exists()
            or len(logs) != 1 or not order.cancelled_at or not order.refunded_at
            or not assigned.created_at <= order.cancelled_at <= refund.created_at <= credit.created_at
                <= order.refunded_at <= logs[0].created_at):
        raise RefundError('客服抢单的原协调退款凭证待核对', code='REFUND_RECEIPT_REVIEW')
