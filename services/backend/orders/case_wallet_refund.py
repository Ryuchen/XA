"""Bind a refund on the after-sale endpoint to its original case episode."""
from django.db import DatabaseError
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response

from console.models import AdminAuditLog
from engagement.default_funding_refunds import verify_full_restoration
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.receipts import fingerprint_for
from .customer_wallet_cancellation import original_source_rows, supports_receipt
from .models import AfterSale, OrderRefund
from .refunds import RefundError, current_refund_staff, request_fingerprint


MARKER = 'aftersale_refund_receipt'
AUDIT_RESOURCE = 'aftersale-refund'


class CaseRefundConflict(APIException):
    status_code = 409
    default_code = 'REFUND_REQUEST_CONFLICT'
    default_detail = '此操作凭证与当前售后轮次或退款请求不一致'


class CaseRefundReview(APIException):
    status_code = 409
    default_code = 'REFUND_RECEIPT_REVIEW'
    default_detail = '售后结案或原钱包返款凭证待核对'


def audits_for(refund):
    return AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(refund.pk))


def _supports_full_restoration(order):
    return bool(order.in_service_at and order.completed_at and not order.settled_at
        and not order.consumption_confirmed_at and not order.source_order_id and order.required_provider_count == 1
        and order.commission_type == 'PERCENT' and order.commission_rate == 0 and not order.commission_fixed
        and order.original_amount == order.amount
        and not order.inviter_account_id and not order.inviter_id and not order.inviter_commission
        and not order.addon_intents.filter(payment__isnull=False).exists() and not hasattr(order, 'reservation')
        and supports_receipt(order, for_new=False))


def _evidence(case, refund, request, actor):
    order = case.order
    scoped = (case.status == 'REFUNDED' and not case.affected_provider_account_ids and not case.affected_segment_ids
              and refund.amount == order.amount and _supports_full_restoration(order))
    credit = refund.customer_transaction
    return {
        'case_id': case.pk,
        'case_opened_at': case.created_at.isoformat(),
        'case_request_id': case.client_request_id,
        'case_resolved_at': case.resolved_at.isoformat() if case.resolved_at else None,
        'order_id': order.pk,
        'refund_id': refund.pk,
        'client_request_id': refund.client_request_id,
        'operator_cycle': actor.business_cycle,
        'request_fingerprint': fingerprint_for(request.path, request.data),
        'credit_id': credit.pk if credit else None,
        'credit_units': credit.coin_units_per_coin if credit else None,
        'original_sources': original_source_rows(order) if scoped else None,
    }


def record_case_refund(case, refund, request, actor):
    evidence = _evidence(case, refund, request, actor)
    _verify_case_episode(case, refund, request, actor)
    if evidence['original_sources'] is not None:
        try:
            _verify_full_refund(case, refund)
        except (ValidationError, ValueError) as exc:
            raise CaseRefundReview() from exc
    refund.benefit_effects = {**refund.benefit_effects, MARKER: evidence}
    refund.save(update_fields=['benefit_effects'])
    AdminAuditLog.objects.create(operator_id=refund.operator_id, operator_account=actor,
        operator_name=(actor.nickname or actor.username)[:150], path=request.path, method='POST',
        resource=AUDIT_RESOURCE, object_id=str(refund.pk), request_body=evidence, status_code=200)
    request._request._business_audit_recorded = True


def _verify_case_episode(case, refund, request, actor):
    if (case.addon_payment_id is not None or case.account_id != case.order.customer_account_id
            or case.operator_id != actor.pk or refund.operator_account_id != actor.pk
            or refund.operator_id != getattr(request.legacy_user, 'pk', None) or case.resolution != refund.reason
            or case.status not in ('REFUNDED', 'PARTIALLY_REFUNDED') or not case.resolved_at):
        raise CaseRefundConflict()
    opened_at, resolved_at = case.created_at.isoformat(), case.resolved_at.isoformat()
    if not isinstance(case.history, list) or any(not isinstance(entry, dict) for entry in case.history):
        raise CaseRefundReview()
    episode = [(index, entry) for index, entry in enumerate(case.history)
               if entry.get('created_at') == opened_at and entry.get('client_request_id') == case.client_request_id
               and entry.get('reason') == case.reason
               and entry.get('affected_provider_account_ids') == case.affected_provider_account_ids
               and entry.get('affected_segment_ids') == case.affected_segment_ids
               and entry.get('addon_payment_id') == case.addon_payment_id]
    openings = [index for index, entry in episode if entry.get('status') == 'OPEN' and not entry.get('resolved_at')]
    closures = [index for index, entry in episode if entry.get('status') == case.status
                and entry.get('resolved_at') == resolved_at and entry.get('resolution') == refund.reason
                and entry.get('operator_id') == actor.pk]
    if not closures or not case.created_at <= refund.created_at <= case.resolved_at:
        raise CaseRefundConflict()
    if len(openings) != 1 or len(closures) != 1 or openings[0] >= closures[0]:
        raise CaseRefundReview()


def verify_case_origin(case, refund, request, actor):
    _verify_case_episode(case, refund, request, actor)
    marker = refund.benefit_effects.get(MARKER) if isinstance(refund.benefit_effects, dict) else None
    audits = list(audits_for(refund).values_list('operator_id', 'operator_account_id', 'path', 'method',
        'status_code', 'request_body')[:2])
    if marker is not None or audits:
        if (not isinstance(marker, dict)
                or marker.get('request_fingerprint') != fingerprint_for(request.path, request.data)):
            raise CaseRefundConflict()
        expected = _evidence(case, refund, request, actor)
        if marker != expected or audits != [(refund.operator_id, actor.pk, request.path, 'POST', 200, marker)]:
            raise CaseRefundReview()
        return marker

    # Before case receipts, the route audit was written after the response.
    # Require the contemporaneous case closure and refund as separate evidence.
    historical = AdminAuditLog.objects.filter(resource='aftersales', object_id=str(case.pk), path=request.path,
        method='POST', status_code=200, operator_account=actor, operator_id=refund.operator_id,
        created_at__gte=case.resolved_at, request_body__client_request_id=refund.client_request_id,
        request_body__resolution=request.data.get('resolution')).exists()
    if not historical:
        raise CaseRefundConflict()
    return None


def verify_gift_case_origin(case, refund, request, actor):
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime
    from .precise_gift_refunds import posted_gift_refund

    proof = posted_gift_refund(case.order, refund)
    if not proof:
        raise CaseRefundReview()
    marker = refund.benefit_effects.get(MARKER)
    if marker is None or (isinstance(marker, dict) and marker.get('case_opened_at') == case.created_at.isoformat()
                          and marker.get('case_request_id') == case.client_request_id):
        return verify_case_origin(case, refund, request, actor)
    if (not isinstance(marker, dict)
            or marker.get('request_fingerprint') != fingerprint_for(request.path, request.data)
            or refund.operator_account_id != actor.pk or refund.operator_id != getattr(request.legacy_user, 'pk', None)):
        raise CaseRefundConflict()
    expected = _evidence(case, refund, request, actor)
    for key in ('case_opened_at', 'case_request_id', 'case_resolved_at'):
        expected[key] = marker.get(key)
    if (not isinstance(case.history, list) or any(not isinstance(entry, dict) for entry in case.history)
            or case.account_id != case.order.customer_account_id or expected != marker
            or marker['original_sources'] is not None or not isinstance(marker['case_request_id'], str)
            or not all(isinstance(marker[key], str) for key in ('case_opened_at', 'case_resolved_at'))):
        raise CaseRefundReview()
    opened, closed = (parse_datetime(marker[key]) for key in ('case_opened_at', 'case_resolved_at'))
    if (not opened or not closed or timezone.is_naive(opened) or timezone.is_naive(closed)
            or not opened <= refund.created_at <= refund.customer_transaction.created_at <= closed):
        raise CaseRefundReview()
    cumulative = sum(row.refund.amount for row in proof.recoveries if row.refund.pk <= refund.pk)
    status = 'REFUNDED' if cumulative == case.order.amount else 'PARTIALLY_REFUNDED'
    episode = [(index, entry) for index, entry in enumerate(case.history)
               if entry.get('created_at') == marker['case_opened_at']
               and entry.get('client_request_id') == marker['case_request_id']
               and not any(entry.get(key) for key in ('affected_provider_account_ids', 'affected_segment_ids', 'addon_payment_id'))]
    starts = [(i, row['reason']) for i, row in episode if row.get('status') == 'OPEN' and not row.get('resolved_at') and 'reason' in row]
    ends = [(i, row['reason']) for i, row in episode if row.get('status') == status and row.get('operator_id') == actor.pk
            and row.get('resolved_at') == marker['case_resolved_at'] and row.get('resolution') == refund.reason and 'reason' in row]
    audit = (refund.operator_id, actor.pk, request.path, 'POST', 200, marker)
    if (len(starts) != 1 or len(ends) != 1 or starts[0][0] >= ends[0][0] or starts[0][1] != ends[0][1]
            or list(audits_for(refund).values_list('operator_id', 'operator_account_id', 'path', 'method',
                                                 'status_code', 'request_body')[:2]) != [audit]):
        raise CaseRefundReview()
    return marker


def uses_gift_case_receipt(case, refund):
    from wallet.models import new_wallet_coin_units
    from .gift_wallet_evidence import gift_refund_uses_hundredths

    if not case.order.is_gift_snapshot:
        return False
    marker = refund.benefit_effects.get(MARKER) if isinstance(refund.benefit_effects, dict) else None
    if isinstance(marker, dict) and marker.get('case_id') == case.pk:
        opened = (marker.get('case_opened_at'), marker.get('case_request_id'))
        if opened != (case.created_at.isoformat(), case.client_request_id):
            return True
        if new_wallet_coin_units() == COIN_HUNDREDTHS:
            return True
    return gift_refund_uses_hundredths(case.order)


def _verify_full_refund(case, refund):
    order, credit = case.order, refund.customer_transaction
    if (order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.REFUNDED
            or not order.refunded_at or order.cancel_reason != refund.reason or refund.amount != order.amount
            or refund.request_fingerprint != request_fingerprint(refund.amount, refund.reason)
            or refund.recovered_amount or refund.negotiated_allocation or refund.recovery_lines.exists()
            or not credit or credit.order_id != order.pk or credit.tx_type != Transaction.TxType.REFUND
            or credit.status != Transaction.Status.SUCCESS or credit.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or credit.amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, credit.coin_units_per_coin)
            or (credit.wallet.account_id, credit.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or (credit.operator_account_id, credit.operator_id) != (refund.operator_account_id, refund.operator_id)
            or credit.balance_after != credit.balance_before + credit.amount or credit.reversal_of_id or credit.reversals.exists()
            or not refund.created_at <= credit.created_at <= order.refunded_at <= case.resolved_at
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]):
        raise CaseRefundReview()
    if order.status_logs.filter(action='REFUND', from_status=order.Status.COMPLETED, to_status=order.Status.CANCELLED,
            reason=refund.reason, operator_account_id=refund.operator_account_id, operator_id=refund.operator_id,
            created_at__gte=order.refunded_at, created_at__lte=case.resolved_at).count() != 1:
        raise CaseRefundReview()
    verify_full_restoration(order, refund, principal_only=True)


def recover_case_refund(view, request, case_id, request_id):
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
        return None
    try:
        with read_wallet_book():
            actor = current_refund_staff(request.account)
            case = AfterSale.objects.select_related('order').get(pk=case_id)
            refund = OrderRefund.objects.select_related('customer_transaction__wallet').filter(
                order=case.order, client_request_id=request_id).first()
            if refund is None:
                return None
            precise_gift = uses_gift_case_receipt(case, refund)
            marker = (verify_gift_case_origin if precise_gift else verify_case_origin)(case, refund, request, actor)
            if not precise_gift and (case.status != 'REFUNDED' or case.affected_provider_account_ids
                                     or case.affected_segment_ids or not _supports_full_restoration(case.order)):
                return None
            if marker is None:
                from rest_framework.serializers import CharField
                from .refunds import refund_amount_in_order_units, replay_refund
                amount = refund_amount_in_order_units(case.order, request.data.get('refund_amount'), request_id,
                    units=request.data.get('coin_units_per_coin'))
                resolution = CharField(min_length=2, max_length=1000).run_validation(request.data.get('resolution'))
                replay_refund(case.order, request_id, amount, resolution, operator_account=actor, case_id=case.pk)
            if not precise_gift:
                _verify_full_refund(case, refund)
            data = view.get_serializer(case).data
    except (DatabaseError, AfterSale.DoesNotExist) as exc:
        raise WalletBookGateUnavailable() from exc
    except RefundError as exc:
        if exc.code == 'REFUND_REQUEST_CONFLICT':
            raise CaseRefundConflict() from exc
        raise CaseRefundReview() from exc
    except (ValidationError, ValueError) as exc:
        raise CaseRefundReview() from exc
    current_refund_staff(request.account)
    request._request._business_audit_recorded = True
    return Response({'code': 0, 'data': data})
