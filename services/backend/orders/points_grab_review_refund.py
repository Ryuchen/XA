"""Proof of a staff refund for a legacy points-paid order in grab review."""
from django.db import DatabaseError
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from console.models import AdminAuditLog
from stores.db import transaction
from wallet.book_write_gate import WalletBookGateUnavailable

from .models import Order, OrderGrabReviewCancellation, OrderGrabRound, OrderRefund


MARKER = 'staff_grab_points_wallet_cutover_v1'


def capture(order, receipt, wallet, *, refund=None):
    from .grab_round_facts import GrabRoundReviewRequired, latest_round_state
    from .grab_clock_contract import database_id, round_identity_valid
    from .points_service_refund import _cutover_principal_basis

    seats = order.required_provider_count
    if (seats, order.escort_mode) not in ((1, Order.EscortMode.SINGLE), (2, Order.EscortMode.DOUBLE)):
        raise ValidationError('积分订单的原抢单人数待核对')
    try:
        state = latest_round_state(order.pk, seats=seats, lock=True)
    except GrabRoundReviewRequired as exc:
        raise ValidationError('原积分核对轮次待核对') from exc
    opening = getattr(order, 'grab_opening_intent', None)
    application = OrderGrabReviewCancellation.objects.select_for_update().filter(order=order).first()
    if (order.dispatch_route != Order.DispatchRoute.PUBLIC or order.requires_boss_selection
            or not order.commission_allocation_pending or order.provider_id or order.provider_account_id
            or order.providers.exists() or order.aftersales.exists()
            or not opening or opening.payment_id != receipt.payment_id or opening.paid_amount != receipt.paid_units
            or not application or application.customer_id != order.customer_account_id or not application.request_key
            or application.status != ('CANCELLED' if refund else 'PENDING')
            or (not refund and application.completed_at is not None)):
        raise ValidationError('积分订单的原核对申请或支付待核对')
    paid_at = max(receipt.payment.created_at, receipt.ledger.created_at)
    if state:
        if (not isinstance(state.ranking_snapshot, dict) or state.winner_id
                or state.status != ('CANCELLED' if refund else 'REVIEW')
                or state.ranking_snapshot.get('review_phase') not in ('OPEN', 'PARKED')
                or state.ranking_snapshot.get(MARKER) != (refund.pk if refund else None)
                or state.round.receipt_probes.exclude(kind='BOSS_CANCEL').exists()
                or state.round.team_drafts.exists() or state.round.single_admissions.exists()
                or not round_identity_valid(state.round, recorded=refund is not None)
                or not paid_at <= state.round.opened_at <= application.created_at):
            raise ValidationError('积分订单的原核对轮次待核对')
        source = {'round_id': state.round_id, 'review_phase': state.ranking_snapshot['review_phase']}
    else:
        if (opening.state != 'REVIEW' or not opening.reason or not opening.commit_observed_at
                or type(opening.clock_precision_us) is not int or opening.clock_precision_us < 1
                or transaction.get_connection().vendor != 'mysql' or opening.database_identity != database_id()
                or not paid_at <= opening.commit_observed_at <= application.created_at):
            raise ValidationError('原付款已提交但未开池的证据待核对')
        source = {'round_id': None, 'review_phase': None, 'opening_reason': opening.reason,
                  'opening_observed_at': opening.commit_observed_at.isoformat(),
                  'opening_precision_us': opening.clock_precision_us, 'database_identity': opening.database_identity}
    if refund and (not application.completed_at or application.created_at > refund.created_at
            or not order.refunded_at or application.completed_at < order.refunded_at
            or (state and state.reason != refund.reason) or order.cancel_reason != refund.reason):
        raise ValidationError('积分抢单原核对结案凭证待核对')
    basis = _cutover_principal_basis(order, receipt, wallet, refund=refund, seats=seats)
    if seats == 2:
        source['required_provider_count'] = seats
    return {**basis, **source,
            'opening_id': opening.pk, 'application_id': application.pk,
            'application_request_id': application.request_key, 'application_reason': application.reason,
            'application_created_at': application.created_at.isoformat()}


def _audit_facts(order, refund, audit, operator_cycle):
    if (type(operator_cycle) is not int or operator_cycle <= 0 or not audit or audit.status_code != 200
            or audit.resource != 'grab-review' or audit.object_id != str(order.pk) or audit.method != 'POST'
            or audit.operator_account_id != refund.operator_account_id or audit.operator_id != refund.operator_id
            or not refund.operator_account_id or refund.operator_account_id == order.customer_account_id
            or not isinstance(audit.request_body, dict) or audit.request_body != {'action': 'CANCEL',
                'reason': refund.reason, 'client_request_id': refund.client_request_id}
            or AdminAuditLog.objects.filter(resource='grab-review', object_id=str(order.pk), method='POST', status_code=200,
                request_body__client_request_id=refund.client_request_id).count() != 1):
        raise ValidationError('积分抢单原退款经办或审计待核对')
    application = OrderGrabReviewCancellation.objects.get(order=order)
    from .models import OrderStatusLog
    if (not application.completed_at or application.completed_at > audit.created_at
            or OrderStatusLog.objects.filter(order=order, action='CANCEL', from_status=Order.Status.PENDING,
                to_status=Order.Status.CANCELLED, operator_id=refund.operator_id,
                operator_account_id=refund.operator_account_id, reason=refund.reason,
                created_at__gte=order.refunded_at, created_at__lte=application.completed_at).count() != 1):
        raise ValidationError('积分抢单原退款审计时间待核对')
    return {'audit_id': audit.pk, 'operator_cycle': operator_cycle, 'path': audit.path,
            'request_id': refund.client_request_id, 'application_completed_at': application.completed_at.isoformat()}


def completed_effect(order, receipt, posting, saved):
    refund = posting.refund
    if (not isinstance(saved, dict) or refund.recovered_amount or refund.negotiated_allocation
            or refund.recovery_lines.exists() or not posting.points_ledger_id or not (
            posting.coin_transaction.created_at <= posting.points_ledger.created_at <= order.refunded_at)):
        raise ValidationError('积分抢单实际返还时间待核对')
    audit_id = saved.get('audit_id')
    audit = AdminAuditLog.objects.filter(pk=audit_id).first() if type(audit_id) is int else None
    basis = capture(order, receipt, posting.coin_transaction.wallet, refund=refund)
    return {'basis': basis, **_audit_facts(order, refund, audit, saved.get('operator_cycle'))}


def record_finished(order, refund, state, audit, actor):
    if not refund or MARKER not in refund.benefit_effects:
        return
    from .grab_review_refund import GrabReviewReceiptReview
    from .points_service_refund import verify_refund_history_locked

    try:
        refund.benefit_effects[MARKER].update(_audit_facts(order, refund, audit, actor.business_cycle))
        refund.save(update_fields=['benefit_effects'])
        if state:
            state.ranking_snapshot = {**state.ranking_snapshot, MARKER: refund.pk}
            state.save(update_fields=['ranking_snapshot'])
        verify_refund_history_locked(refund.pk)
    except ValidationError as exc:
        raise GrabReviewReceiptReview() from exc


def recover_original(request, order_id):
    """Verify a posted refund without entering the wallet write gate."""
    from .financial_lock import lock_existing_order_money
    from .grab_review_refund import (GrabReviewReceiptConflict, GrabReviewReceiptReview, current_review_staff)
    from .points_service_refund import verify_refund_history_locked
    from .settlement import SettlementError

    try:
        observed = (OrderGrabRound.objects.filter(pool__order_id=order_id).filter(
            Q(single_state__ranking_snapshot__has_key=MARKER) | Q(team_state__ranking_snapshot__has_key=MARKER)).exists()
            or OrderRefund.objects.filter(order_id=order_id).filter(Q(benefit_effects__has_key=MARKER) | (
                Q(client_request_id__isnull=False, order__commission_allocation_pending=True,
                  order__points_redemption__isnull=False, operator_account__account_type='STAFF')
                & (Q(order__grab_pool_snapshot__isnull=False) | Q(order__grab_opening_intent__state='REVIEW')))).exists())
        if not observed:
            return None
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)
            lock_existing_order_money()
            actor = current_review_staff(request.account)
            refund = order.refund_records.get()
            if refund.client_request_id != request.data['client_request_id']:
                raise GrabReviewReceiptConflict()
            posting = verify_refund_history_locked(refund.pk)
            facts = posting.refund.benefit_effects.get(MARKER)
            if not isinstance(facts, dict):
                raise GrabReviewReceiptReview()
            audit = AdminAuditLog.objects.get(pk=facts['audit_id'])
            if (audit.operator_account_id != actor.pk or audit.operator_id != getattr(request.legacy_user, 'pk', None)
                    or facts['operator_cycle'] != actor.business_cycle or audit.path != request.path
                    or audit.request_body != dict(request.data)):
                raise GrabReviewReceiptConflict()
        current_review_staff(request.account)
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    except (ValidationError, SettlementError, Order.DoesNotExist, OrderRefund.DoesNotExist,
            OrderRefund.MultipleObjectsReturned, AdminAuditLog.DoesNotExist) as exc:
        raise GrabReviewReceiptReview() from exc
    request._request._business_audit_recorded = True
    return Response({'code': 0, 'data': {'order_id': order_id, 'action': 'CANCEL'}})
