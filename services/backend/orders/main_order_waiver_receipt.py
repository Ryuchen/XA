"""Read the original staff approval and the facts that support its receipt."""
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db import DatabaseError, InterfaceError
from django.utils.dateparse import parse_datetime
from rest_framework import serializers
from rest_framework.response import Response

from console.models import AdminAuditLog
from engagement.confirmation import aftersale_deadline
from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from stores.db import connection, transaction
from wallet.book_snapshot import read_wallet_book
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id

from .main_order_waiver import (
    AUDIT_RESOURCE, PARTIAL_STEP, PRIOR_NEGOTIATION, SCOPE, WaiverConflict, _approval, _dual_basis, _dual_case_scope,
    _partial_pending_at_payment, current_waiver_staff, verify_partial_waivers, verify_posted_waiver, waiver_evidence,
    waiver_fingerprint,
)
from .models import Order
from .points_main_order_waiver import (
    FULL_EQUIVALENT, PARTIAL_EQUIVALENT, POINTS_BASIS, initial_basis, verify_case_scope, verify_equivalent,
)
from .refund_math import paid_coin_refund_burden


MAX_ID = 2**63 - 1
RECEIPT_FIELDS = ('approval_id', 'case_id', 'payment_id', 'refund_amount', 'coin_units_per_coin')
FUNDING_TOTALS = ('pending_deduction', 'wallet_deduction', 'deposit_deduction', 'shortfall')


def _verify_dual_pending(order, case, terms, result, payment):
    units = result['coin_units_per_coin']
    shares = list(order.providers.order_by('provider_account_id')[:3])
    basis = _dual_basis(order, shares, payment, units)
    _dual_case_scope(case, basis)
    seats = result.get('providers')
    if terms.get('dual_seats') != basis or not isinstance(seats, list) or len(seats) != 2 or 'shop_credit_ids' in result:
        raise WaiverConflict()

    weights = {row['assignment_id']: row['original_share_order_units'] for row in basis}
    allocation = paid_coin_refund_burden(coin_units=order.amount, original_price_weights=weights)
    if result['rounding_to_store'] != convert_coin_units(allocation.rounding_to_store_units, LEGACY_COIN_UNITS, units):
        raise WaiverConflict()
    seat_amounts = (*FUNDING_TOTALS, 'burden', 'coin_units_per_coin')
    for seat, facts in zip(seats, basis):
        burden = convert_coin_units(allocation.amounts[facts['assignment_id']], LEGACY_COIN_UNITS, units)
        if (not isinstance(seat, dict)
                or any(key not in seat or type(seat[key]) is not type(value) or seat[key] != value
                       for key, value in facts.items())
                or any(type(seat.get(key)) is not int or seat[key] < 0 for key in seat_amounts)
                or seat['coin_units_per_coin'] != units or seat['burden'] != burden
                or seat['pending_deduction'] != min(facts['pending_income'], burden)
                or sum(seat[key] for key in FUNDING_TOTALS) != burden
                or 'wallet_debit_id' in seat or 'deposit_deficit_id' in seat):
            raise WaiverConflict()
    if any(result[key] != sum(seat[key] for seat in seats) for key in FUNDING_TOTALS):
        raise WaiverConflict()


def _verify_pending(order, case, terms, result, *, partial):
    units = result.get('coin_units_per_coin')
    dual = order.required_provider_count == 2
    points = hasattr(order, 'points_redemption')
    deductions = (*FUNDING_TOTALS, 'rounding_to_store')
    if (units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or any(type(result.get(key)) is not int or result[key] < 0 for key in (*deductions, 'refund_amount'))):
        raise WaiverConflict()
    pending, wallet, deposit, shortfall, rounding = (result[key] for key in deductions)
    if ('refund_id' in result or not shortfall or (dual and partial) or (not dual and rounding >= units)
            or pending + wallet + deposit + shortfall != result['refund_amount'] + rounding
            or order.status != Order.Status.COMPLETED or order.settled_at
            or case.status != 'OPEN' or case.resolved_at):
        raise WaiverConflict()

    history = None
    if partial and order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
        history = verify_partial_waivers(order, read_only=True)
    elif order.payment_status != Order.PaymentStatus.PAID or order.refunded_at or order.refund_records.exists():
        raise WaiverConflict()

    payment = history.payment if history else order.transactions.select_related('wallet').get(tx_type=Transaction.TxType.PAY)
    approved_at = parse_datetime(terms['approved_at']) if isinstance(terms.get('approved_at'), str) else None
    deadline = aftersale_deadline(order)
    if (payment.pk != result.get('payment_id')
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or not approved_at or not approved_at.tzinfo or not deadline
            or not max(case.created_at, order.completed_at, payment.created_at) <= approved_at < deadline):
        raise WaiverConflict()

    if history is None:
        if order.transactions.filter(status=Transaction.Status.SUCCESS).exclude(pk=payment.pk).exists():
            raise WaiverConflict()
        if not points:
            snapshot = verify_default_principal_posting(order, payment.wallet)
            if any(row.kind != 'PREPAID' or row.refunded_amount for row in verified_sources(order, snapshot, lock=False)):
                raise WaiverConflict()

    if dual:
        _verify_dual_pending(order, case, terms, result, payment)
        return

    share = order.providers.filter(pk=terms.get('assignment_id'), provider_account_id=result.get('provider_account_id'),
                                   provider_business_cycle=result.get('provider_cycle')).first()
    if (not share or (share.provider_account_id, share.provider_id) != (order.provider_account_id, order.provider_id)
            or (not points and share.provider_income != terms.get('pending_income')) or share.settled_at or share.released_at):
        raise WaiverConflict()

    if points:
        equivalent = verify_equivalent(order.points_redemption.deal_units, terms, result)
        basis, assets = initial_basis(order, share, equivalent=equivalent, lock=False)
        verify_case_scope(case, share, basis)
        amount = convert_coin_units(assets.coin_units, LEGACY_COIN_UNITS, units)
        if (partial or history or rounding or basis != terms.get(POINTS_BASIS) or basis != result.get(POINTS_BASIS)
                or units != payment.coin_units_per_coin or result['refund_amount'] != amount
                or pending != min(basis['pending_income'], amount + rounding) or 'returned_points_hundredths' in result
                or 'points_refund_id' in result):
            raise WaiverConflict()
        if not assets.is_final and (
                result.get('pending_before') != basis['pending_income']
                or result.get('pending_remaining') != basis['pending_income'] - pending
                or result.get('remaining_refundable') != -payment.amount - amount):
            raise WaiverConflict()
    elif partial:
        prior_id = history.prior_execution_id if history else None
        if (units != payment.coin_units_per_coin or rounding
                or terms.get(PRIOR_NEGOTIATION) != prior_id or result.get(PRIOR_NEGOTIATION) != prior_id
                or terms.get('case_request_id') != case.client_request_id):
            raise WaiverConflict()
        pending_before = _partial_pending_at_payment(order, share, payment)
        remaining = -payment.amount
        if history:
            pending_before -= history.deducted_pending
            remaining -= history.refunded
            if any((waiver_evidence(refund) or {}).get('approval_id') == result['approval_id']
                   for refund in history.refunds):
                raise WaiverConflict()
        amount = result['refund_amount']
        saved = (result.get('pending_before'), result.get('pending_remaining'), result.get('remaining_refundable'))
        if (pending_before < 0 or amount > remaining or pending != min(pending_before, amount)
                or any(type(value) is not int for value in saved)
                or saved != (pending_before, pending_before - pending, remaining - amount)):
            raise WaiverConflict()
    elif pending != convert_coin_units(share.provider_income, LEGACY_COIN_UNITS, units):
        raise WaiverConflict()


def _verify_posted(order, approval, receipt, result):
    refund_id = result.get('refund_id')
    if type(refund_id) is not int or not 0 < refund_id <= MAX_ID or 'shortfall' in result:
        raise WaiverConflict()
    refund = order.refund_records.select_related('customer_transaction__wallet').get(pk=refund_id)
    proof = waiver_evidence(refund)
    if (not proof or (refund.operator_id, refund.operator_account_id, refund.client_request_id,
                      refund.request_fingerprint) != (approval.operator_id, approval.operator_account_id,
                                                      receipt.request_id, receipt.request_fingerprint)
            or result != {**proof, 'status': 'POSTED', 'refund_id': refund.pk}):
        raise WaiverConflict()
    verify_posted_waiver(refund, read_only=True)


def _receipt_data(order_id, path, actor, legacy_user, request_id):
    scoped = AdminAuditLog.objects.filter(
        resource=AUDIT_RESOURCE, object_id=str(order_id), operator_account_id=actor.pk,
        operator_id=legacy_user.pk, request_body__actor_cycle=actor.business_cycle,
    )
    if request_id is not None:
        scoped = scoped.filter(request_body__request_id=request_id)
    approvals = list(scoped[:2])
    if not approvals:
        return None
    if len(approvals) != 1:
        raise WaiverConflict()
    approval = approvals[0]
    terms = approval.request_body
    if not isinstance(terms, dict):
        raise WaiverConflict()
    key = terms.get('request_id')
    if request_id is not None and request_id != key:
        return None
    points_partial = PARTIAL_EQUIVALENT in terms
    partial = 'refund_order_units' in terms and not points_partial
    amount, units = terms.get('approved_amount'), terms.get('approved_coin_units_per_coin')
    if (((partial or points_partial) and request_id is None)
            or approval.path != path or approval.method != 'POST' or approval.status_code != 200
            or type(terms.get('actor_cycle')) is not int or terms['actor_cycle'] != actor.business_cycle
            or not isinstance(key, str) or not key or normalize_request_id(key) != key or key.startswith(DERIVED_KEY_PREFIX)
            or type(amount) is not int or type(units) is not int or not isinstance(terms.get('reason'), str)):
        raise WaiverConflict()
    receipt = IdempotencyKey.objects.get(account=actor, request_id=key, scope=SCOPE)
    fingerprint = waiver_fingerprint(path, order_id, amount, units, terms['reason'], actor.business_cycle,
                                    terms.get(FULL_EQUIVALENT), terms.get(PARTIAL_EQUIVALENT))
    result = receipt.response
    if (key != receipt.request_id or fingerprint != receipt.request_fingerprint
            or not isinstance(result, dict) or result.get('status') not in ('PENDING_FUNDS', 'POSTED')
            or any(type(result.get(field)) is not int or result[field] < (
                0 if points_partial and field == 'refund_amount' else 1) for field in RECEIPT_FIELDS)
            or (result['approval_id'], result['payment_id']) != (approval.pk, terms.get('payment_id'))):
        raise WaiverConflict()

    order = Order.objects.get(pk=order_id)
    approved_order_units = terms.get('refund_order_units', order.amount)
    if partial and (type(approved_order_units) is not int or not 0 < approved_order_units < order.amount
                    or approved_order_units % PARTIAL_STEP):
        raise WaiverConflict()
    if points_partial and (POINTS_BASIS not in terms or 'refund_order_units' not in terms
                           or type(approved_order_units) is not int or not 0 <= approved_order_units < order.amount
                           or approved_order_units % PARTIAL_STEP):
        raise WaiverConflict()
    case = order.aftersales.first()
    if (_approval(order, case, receipt).pk != approval.pk or result['case_id'] != case.pk
            or case.account_id != order.customer_account_id or case.addon_payment_id
            or order.amount != terms.get('order_amount')
            or amount != convert_coin_units(approved_order_units, LEGACY_COIN_UNITS, units)
            or result['refund_amount'] != convert_coin_units(
                approved_order_units, LEGACY_COIN_UNITS, result['coin_units_per_coin'])):
        raise WaiverConflict()
    if result['status'] == 'PENDING_FUNDS':
        if order.refund_records.filter(client_request_id=key).exists():
            raise WaiverConflict()
        _verify_pending(order, case, terms, result, partial=partial)
        outcome = 'shortfall'
    else:
        _verify_posted(order, approval, receipt, result)
        outcome = 'refund_id'
    fields = (*RECEIPT_FIELDS, outcome)
    if POINTS_BASIS in terms:
        fields += (PARTIAL_EQUIVALENT if points_partial else FULL_EQUIVALENT,)
        if outcome == 'refund_id':
            fields += ('returned_points_hundredths',)
    return {'order_id': order_id, 'client_request_id': key, 'status': result['status'],
            **{field: result[field] for field in fields}}


def read_waiver_receipt(request):
    legacy_user = request.legacy_user
    actor = current_waiver_staff(request.account, legacy_user)
    order_id = serializers.IntegerField(min_value=1, max_value=MAX_ID).run_validation(
        request.query_params.get('order_id'))
    keys = request.query_params.getlist('client_request_id')
    request_id = None
    if keys:
        if len(keys) != 1:
            raise serializers.ValidationError('免单操作编号无效')
        request_id = serializers.CharField(min_length=1, max_length=64, trim_whitespace=False).run_validation(keys[0])
        if normalize_request_id(request_id) != request_id or request_id.startswith(DERIVED_KEY_PREFIX):
            raise serializers.ValidationError('免单操作编号无效')
    headers = {'Cache-Control': 'no-store'}
    try:
        snapshot = read_wallet_book() if connection.vendor == 'mysql' else transaction.atomic()
        with snapshot:
            try:
                data = _receipt_data(order_id, request.path, actor, legacy_user, request_id)
            except (ValueError, TypeError, OverflowError, serializers.ValidationError,
                    ObjectDoesNotExist, MultipleObjectsReturned) as exc:
                raise WaiverConflict() from exc
    except WaiverConflict:
        current_waiver_staff(actor, legacy_user)
        return Response({'code': 409, 'errorCode': WaiverConflict.default_code, 'msg': '免单结果待核对'},
                        status=409, headers=headers)
    except (DatabaseError, InterfaceError, ValueError):
        return Response({'code': 503, 'errorCode': 'WALLET_BOOK_READ_UNAVAILABLE', 'msg': '免单回执暂不可核对，请稍后重试'},
                        status=503, headers=headers)
    # Verify permissions again outside the receipt snapshot.
    current_waiver_staff(actor, legacy_user)
    if data is None:
        return Response({'code': 404, 'msg': '没有找到本人可恢复的原免单审批'}, status=404, headers=headers)
    return Response({'code': 0, 'data': data}, headers=headers)
