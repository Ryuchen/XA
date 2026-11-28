"""Evidence for older admin refunds and the direct remainder after cutover."""
from django.core import signing
from django.urls import reverse
from rest_framework.exceptions import APIException
from rest_framework.response import Response

from console.models import AdminAuditLog
from wallet.book_snapshot import read_wallet_book
from wallet.models import new_wallet_coin_units
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from wallet.receipts import fingerprint_for

from .gift_wallet_evidence import GIFT_REFUND_CUTOVER, gift_wallet_units
from .refunds import PLAN_SALT, RefundError, current_refund_staff, refund_amount_from_api


RECEIPT = 'direct_gift_refund_receipt'
COMPAT_REASON_PREFIX = '客服强制退款：'


class DirectGiftRefundReplayNeeded(Exception):
    """Exit a write transaction so the route can recheck the original request."""


class DirectGiftRefundReview(APIException):
    status_code = 409
    default_code = 'REFUND_RECEIPT_REVIEW'
    default_detail = '原直接礼物退款凭证待核对'


class DirectGiftRefundConflict(APIException):
    status_code = 409
    default_code = 'REFUND_REQUEST_CONFLICT'
    default_detail = '请使用原后台订单退款请求核对'


def _path(order):
    return reverse('admin-order-refund', kwargs={'pk': order.pk})


def is_admin_refund_path(request, order):
    return request is not None and request.path == _path(order)


def legacy_admin_evidence(order, refund, *, full):
    if (not refund.client_request_id or not refund.operator_account_id or not refund.customer_transaction_id
            or refund.reason.startswith(COMPAT_REASON_PREFIX)):
        return None
    path = _path(order)
    audits = AdminAuditLog.objects.filter(resource='orders', object_id=str(order.pk), path=path, method='POST',
        status_code=200, operator_id=refund.operator_id, operator_account_id=refund.operator_account_id,
        created_at__gte=refund.customer_transaction.created_at,
        request_body__client_request_id=refund.client_request_id).order_by('pk')
    next_refund = order.refund_records.filter(pk__gt=refund.pk).order_by('pk').values_list('created_at', flat=True).first()
    for audit in audits:
        body = audit.request_body
        reason = body.get('reason') if isinstance(body, dict) else None
        token = body.get('plan_token') if isinstance(body, dict) else None
        if not isinstance(reason, str) or reason.strip()[:255] != refund.reason or not isinstance(token, str):
            continue
        try:
            amount = refund_amount_from_api(order, body.get('refund_amount'), body.get('coin_units_per_coin'))
            if isinstance(amount, str) and amount.isascii() and amount.isdigit():
                amount = int(amount)
            signed = signing.loads(token, salt=PLAN_SALT)
        except (RefundError, signing.BadSignature, ValueError, TypeError):
            continue
        if ((amount is None and not full) or (amount is not None and (type(amount) is not int or amount != refund.amount))
                or signed != {'order_id': order.pk, 'refund_amount': refund.amount, 'fingerprint': refund.plan_fingerprint}):
            continue
        logs = order.status_logs.filter(action='REFUND', from_status='COMPLETED', to_status='CANCELLED' if full else 'COMPLETED',
            operator_id=refund.operator_id, operator_account_id=refund.operator_account_id, reason=refund.reason,
            created_at__gte=refund.customer_transaction.created_at, created_at__lte=audit.created_at)
        if next_refund is not None:
            logs = logs.filter(created_at__lte=next_refund)
        log_ids = list(logs.values_list('pk', flat=True)[:2])
        if len(log_ids) == 1:
            return {'audit_id': audit.pk, 'status_log_id': log_ids[0], 'request_fingerprint': fingerprint_for(path, body)}
    return None


def record_remainder(request, order, refund, actor):
    if not is_admin_refund_path(request, order):
        raise RefundError('请从原后台订单退款入口办理余款', code='REFUND_CASE_REQUIRED')
    marker = {
        'order_id': order.pk,
        'refund_id': refund.pk,
        'credit_id': refund.customer_transaction_id,
        'client_request_id': refund.client_request_id,
        'operator_cycle': actor.business_cycle,
        'request_fingerprint': fingerprint_for(request.path, request.data),
    }
    refund.benefit_effects = {**refund.benefit_effects, RECEIPT: marker}
    refund.save(update_fields=['benefit_effects'])
    AdminAuditLog.objects.create(resource='direct-gift-refund', object_id=str(refund.pk), path=request.path,
        method='POST', status_code=200, operator_id=refund.operator_id, operator_account=actor,
        operator_name=(actor.nickname or actor.username)[:150], request_body=marker)
    request._request._business_audit_recorded = True


def verify_remainder(order, refund):
    marker = refund.benefit_effects.get(RECEIPT)
    if (not isinstance(marker, dict) or not refund.operator_account_id
            or type(marker.get('operator_cycle')) is not int or marker['operator_cycle'] <= 0
            or not isinstance(marker.get('request_fingerprint'), str) or len(marker['request_fingerprint']) != 64
            or (marker.get('order_id'), marker.get('refund_id'), marker.get('credit_id'), marker.get('client_request_id'))
                != (order.pk, refund.pk, refund.customer_transaction_id, refund.client_request_id)):
        return False
    audits = AdminAuditLog.objects.filter(resource='direct-gift-refund', object_id=str(refund.pk)).values_list(
        'path', 'method', 'status_code', 'operator_id', 'operator_account_id', 'request_body')
    return list(audits[:2]) == [(_path(order), 'POST', 200, refund.operator_id, refund.operator_account_id, marker)]


def requires_direct_recovery(order, refund):
    if (not order.is_gift_snapshot or gift_wallet_units(order) != LEGACY_COIN_UNITS
            or new_wallet_coin_units() != COIN_HUNDREDTHS):
        return False
    if not isinstance(refund.benefit_effects, dict) or not refund.customer_transaction_id:
        return True
    cutover = refund.benefit_effects.get(GIFT_REFUND_CUTOVER)
    return (refund.customer_transaction.coin_units_per_coin == LEGACY_COIN_UNITS
            or isinstance(cutover, dict) and cutover.get('direct') is True)


def recover_direct_refund(view, request, kind, order_id):
    from .models import OrderRefund
    from .precise_gift_refunds import posted_gift_refund

    key = request.data.get('client_request_id')
    if not isinstance(key, str) or not 1 <= len(key) <= 64:
        return None
    refunds = OrderRefund.objects.select_related('order', 'customer_transaction').filter(order_id=order_id, client_request_id=key)
    candidate = refunds.first()
    if not candidate or not candidate.order.is_gift_snapshot or gift_wallet_units(candidate.order) != LEGACY_COIN_UNITS:
        return None
    with read_wallet_book():
        refund = refunds.first()
        if not refund or not requires_direct_recovery(refund.order, refund):
            return None
        order = refund.order
        effects = refund.benefit_effects
        if not isinstance(effects, dict) or not refund.customer_transaction_id:
            raise DirectGiftRefundReview()
        cutover = effects.get(GIFT_REFUND_CUTOVER)
        actor = current_refund_staff(request.account)
        if (kind != 'order' or not is_admin_refund_path(request, order)
                or (refund.operator_account_id, refund.operator_id) != (actor.pk, getattr(request.legacy_user, 'pk', None))):
            raise DirectGiftRefundConflict()
        from .case_wallet_refund import MARKER, audits_for
        if MARKER in effects or audits_for(refund).exists():
            raise DirectGiftRefundConflict()
        proof = posted_gift_refund(order, refund)
        if proof is None:
            raise DirectGiftRefundReview()
        original = next(item for item in proof.recoveries if item.refund.pk == refund.pk)
        marker = effects.get(RECEIPT) if cutover else original.direct_evidence
        if not marker:
            raise DirectGiftRefundReview()
        if (marker['request_fingerprint'] != fingerprint_for(request.path, request.data)
                or marker.get('operator_cycle', actor.business_cycle) != actor.business_cycle):
            raise DirectGiftRefundConflict()
        data = view.get_serializer(order).data
    current_refund_staff(request.account)
    request._request._business_audit_recorded = True
    return Response({'code': 0, 'data': data, 'msg': '已退款'})
