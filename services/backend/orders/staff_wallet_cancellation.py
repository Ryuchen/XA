"""Keep staff cancellation receipts distinct from discretionary refunds."""
from django.db import DatabaseError
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from club_accounts.models import ClubAccount
from console.models import AdminAuditLog
from console.permissions import get_account_permissions
from engagement.default_funding_refunds import verify_staff_prestart_refund
from stores.db import transaction
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable
from wallet.models import IdempotencyKey
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.receipts import fingerprint_for
from .customer_wallet_cancellation import CancellationReceiptConflict, CancellationReceiptUnavailable, original_sources_match
from .models import Order


SCOPE = 'staff.order_cancel'
AUDIT_RESOURCE = 'order-cancellation'


class CancellationStateChanged(APIException):
    status_code = 409
    default_code = 'CANCEL_STATE_CHANGED'
    default_detail = '订单当前不支持按此请求号取消，请刷新订单后重新核对'


def current_staff(actor):
    if actor._state.db != transaction.get_connection().alias:
        raise PermissionDenied('无权取消本店订单')
    account = ClubAccount.objects.filter(pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
        business_cycle=actor.business_cycle, is_active=True, can_login=True, license_membership_active=True).first()
    if not account or 'order:cancel' not in get_account_permissions(account):
        raise PermissionDenied('取消订单权限已变化，请重新登录核对')
    return account


def audit_body(refund, actor):
    return {'refund_id': refund.pk, 'client_request_id': refund.client_request_id, 'reason': refund.reason,
            'operator_cycle': actor.business_cycle}


def verify_staff_cancellation(order, refund, actor, key, reason):
    from .refunds import request_fingerprint

    if (not order.refunded_at or refund.order_id != order.pk or refund.operator_account_id != actor.pk or refund.reason != reason
            or refund.request_fingerprint != request_fingerprint(refund.amount, reason)
            or order.cancel_reason != reason or refund.client_request_id != key or not original_sources_match(order, refund)):
        raise CancellationReceiptUnavailable()
    logs = order.status_logs.filter(action='CANCEL', from_status=Order.Status.PENDING, to_status=Order.Status.CANCELLED,
        reason=reason, operator_id=refund.operator_id, operator_account_id=actor.pk, created_at__gte=order.refunded_at)
    if logs.count() != 1:
        raise CancellationReceiptUnavailable()
    return verify_staff_prestart_refund(refund, order, include_legacy=True)


def recover_cancellation(request, order_id, key, reason):
    if not key:
        return None
    try:
        with read_wallet_book():
            actor = current_staff(request.account)
            receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
            if receipt is None:
                return None
            if receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint_for(request.path, request.data):
                raise CancellationReceiptConflict()
            order = Order.objects.filter(pk=order_id).first()
            refund = order.refund_records.filter(client_request_id=key).first() if order else None
            if not refund:
                raise CancellationReceiptUnavailable()
            verify_staff_cancellation(order, refund, actor, key, reason)
            audits = list(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(order_id),
                method='POST', path=request.path, status_code=200).values_list('operator_account_id', 'request_body')[:2])
            body = receipt.response
            data = body.get('data') if isinstance(body, dict) and body.get('code') == 0 else None
            units = data.get('coin_units_per_coin', LEGACY_COIN_UNITS) if isinstance(data, dict) else None
            if (audits != [(actor.pk, audit_body(refund, actor))] or not isinstance(data, dict)
                    or data.get('id') != order_id or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
                    or data.get('status') != Order.Status.CANCELLED or data.get('payment_status') != Order.PaymentStatus.REFUNDED
                    or data.get('amount') != convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)):
                raise CancellationReceiptUnavailable()
            summary = data.get('refund_summary')
            if summary is not None and (not isinstance(summary, dict) or summary.get('id') != refund.pk
                    or summary.get('amount') != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)):
                raise CancellationReceiptUnavailable()
    except (ValidationError, ValueError) as exc:
        raise CancellationReceiptUnavailable() from exc
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    current_staff(request.account)
    request._request._business_audit_recorded = True
    return Response(body)
