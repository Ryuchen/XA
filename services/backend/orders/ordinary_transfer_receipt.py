"""Recover committed ordinary transfers and their original main refund."""
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from stores.db import transaction
from wallet.models import IdempotencyKey
from wallet.receipts import fingerprint_for

from .financial_lock import lock_existing_order_money
from .models import (NegotiationExecution, OrderOriginalShareTransfer, OrderStatusLog, OrderTransferSeatEvent,
                     OrdinaryPostRefundTransferRevision)
from .ordinary_post_refund_transfer import verify_locked
from .settlement import SettlementError
from .transfer_penalties import current_staff, participant_id, request_key


SCOPE = 'admin.transfer.ordinary_refund'


def _verified_transfer(order, request, body):
    data = body.get('data') if isinstance(body, dict) and body.get('code') == 0 else None
    proof = data.get('ordinary_transfer_receipt') if isinstance(data, dict) else None
    if (not isinstance(proof, dict) or data.get('id') != order.pk
            or proof.get('client_request_id') != request.data.get('client_request_id')
            or proof.get('operator_cycle') != request.account.business_cycle
            or any(type(proof.get(key)) is not int or proof[key] <= 0
                   for key in ('revision_id', 'seat_event_id', 'transfer_log_id'))):
        return False
    revision = OrdinaryPostRefundTransferRevision.objects.filter(
        pk=proof['revision_id'], order=order, source_kind='TRANSFER').select_related(
            'transfer__previous_segment', 'transfer__next_segment').first()
    event = OrderTransferSeatEvent.objects.filter(pk=proof['seat_event_id'], seat__order=order).select_related('seat').first()
    if (not revision or not isinstance(revision.snapshot, dict)
            or not revision.snapshot.get('positive_pretransfer_execution_id') or not event):
        return False
    transfer = revision.transfer
    # Each transfer and its log commit under the same order lock, ahead of the next transfer.
    next_at = (OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order,
        created_at__gte=transfer.created_at).exclude(pk=transfer.pk).order_by('created_at', 'pk')
        .values_list('created_at', flat=True).first())
    logs = order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER, from_status=order.Status.IN_SERVICE,
                                    to_status=order.Status.IN_SERVICE, created_at__gte=transfer.created_at)
    if next_at is not None:
        logs = logs.filter(created_at__lt=next_at)
    candidates = list(logs.order_by('pk')[:2])
    if len(candidates) != 1 or candidates[0].pk != proof['transfer_log_id']:
        return False
    log = candidates[0]
    previous, incoming = transfer.previous_segment, transfer.next_segment
    move, = request.data['transfers']
    split = move['original_share']
    if (revision.source_id != transfer.pk or transfer.operator_id != request.account.pk
            or log.operator_account_id != request.account.pk
            or log.reason != (request.data.get('reason') or '转单').strip()[:255]
            or incoming.attribution_id != previous.attribution_id or previous.slot != event.seat.slot
            or previous.slot != incoming.slot or not event.created_at <= transfer.created_at <= log.created_at
            or previous.released_at != transfer.created_at or incoming.accepted_at != transfer.created_at
            or (previous.provider_account_id, incoming.provider_account_id) != (event.old_account_id, event.new_account_id)
            or (event.old_account_id, event.new_account_id) != (participant_id(move['old_provider_id']),
                                                               participant_id(move['new_provider_id']))
            or (transfer.retained_share, transfer.transferred_share, transfer.agreement)
               != (split['retained'], split['transferred'], split['agreement'].strip())
            or not order.work_stints.filter(incoming=event, account_id=event.new_account_id).exists()):
        return False
    verify_locked(revision)
    return True


def replay_transfer(order, request):
    key = request_key(request.data.get('client_request_id'))
    if not key:
        return None
    receipt = IdempotencyKey.objects.filter(account=request.account, request_id=key, scope=SCOPE).first()
    if not receipt:
        return None
    if receipt.request_fingerprint != fingerprint_for(request.path, request.data):
        return Response({'code': 409, 'errorCode': 'REQUEST_ID_CONFLICT', 'msg': '操作编号已用于其他请求'}, status=409)
    try:
        with transaction.atomic():
            order = type(order).objects.select_for_update().get(pk=order.pk)
            lock_existing_order_money()
            current_staff(request.account)
            if _verified_transfer(order, request, receipt.response):
                return Response(receipt.response)
    except (ValidationError, SettlementError, KeyError, TypeError, ValueError):
        pass
    return Response({'code': 409, 'errorCode': 'SERVICE_TRANSFER_RECEIPT_REVIEW',
                     'msg': '原转单及资金凭证待核对'}, status=409)


def replay_main_refund(case, proposal_id, *, operator, legacy_operator, request_id):
    execution = NegotiationExecution.objects.filter(proposal_id=proposal_id, proposal__case=case,
        refund__order_id=case.order_id, termination_processed_at__isnull=False).select_related(
            'refund').defer('store_card_return').first()
    if not execution:
        return None
    revisions = OrdinaryPostRefundTransferRevision.objects.filter(order_id=case.order_id, source_kind='TRANSFER',
        snapshot__positive_pretransfer_execution_id=execution.pk)
    if not revisions.exists():
        return None
    from club_accounts.models import LegacyAccountMap
    from .negotiation_execution import verify_execution
    from .negotiation_proposals import _lock_case
    from .refunds import current_refund_staff

    with transaction.atomic():
        order, locked_case = _lock_case(case.pk)
        lock_existing_order_money()
        staff = current_refund_staff(operator)
        execution = NegotiationExecution.objects.select_for_update().filter(pk=execution.pk,
            proposal__case=locked_case, refund__order=order, termination_processed_at__isnull=False).defer(
                'store_card_return').first()
        legacy_id = getattr(legacy_operator, 'pk', None)
        if (not execution or execution.operator_id != staff.pk or execution.refund.client_request_id != request_id
                or execution.refund.operator_id != legacy_id or (legacy_id is not None
                    and not LegacyAccountMap.objects.filter(account=staff, legacy_user_id=legacy_id).exists())):
            raise ValidationError('退款操作凭证不匹配，请联系原经办人核对')
        revision = revisions.select_for_update().order_by('pk').first()
        if not revision:
            raise ValidationError('转单前正退款凭证待核对')
        verify_locked(revision)
        verify_execution(execution)
        if order.addon_intents.filter(payment__refund_records__created_at__lt=execution.created_at).exists():
            from .ordinary_addon_prior_refund import verify_locked as verify_prior_addon_refund
            verify_prior_addon_refund(order, boundary=execution.created_at)
        return execution
