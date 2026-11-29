"""Exact first partial refunds of a native points transfer."""
from django.core import signing
from django.db.models import Q
from rest_framework.exceptions import APIException, ValidationError

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import OrderSegmentSettlementManifest
from .points_service_payment import uses_native_payment
from .segment_native_wallet import requires_transfer_proof, verify
from .settlement import SettlementError, compute_provider_income


KEY = 'native_points_transfer'
OPENING_KEY = 'native_points_transfer_opening'
OPENING_SALT = 'orders.native-points-transfer-aftersale.v1'


class NativeRefundRequestConflict(APIException):
    status_code = 409
    default_code = 'REFUND_REQUEST_CONFLICT'
    default_detail = '退款请求金额与原办理凭证不一致，请使用原内容重试。'


def applies(order):
    return uses_native_payment(order) and requires_transfer_proof(order)


def terms(order, scope, segments, coin_amount, *, refund=None):
    try:
        proof = verify(order, refund=refund)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    transfer = proof['transfer']
    segment, account, _cycle, _snapshot, _source, rate, base = transfer['segments'][1]
    if scope != [account] or segments != [segment]:
        raise ValidationError('请选择原接替陪玩及已完成的履约段')
    original = compute_provider_income(convert_coin_units(base, LEGACY_COIN_UNITS, COIN_HUNDREDTHS), commission_rate=rate)
    burden = convert_coin_units(coin_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return {KEY: {'transfer_id': transfer['event_id'], 'segment_id': segment},
            'coin_units_per_coin': COIN_HUNDREDTHS}, {
        'account_id': account, 'original_income_units': original, 'burden_units': burden,
        'retained_units': max(original - burden, 0), 'additional_units': max(burden - original, 0)}


def preview(order, case, refund_equivalent_units):
    from .points_service_refund import _plan

    if (order.status != order.Status.COMPLETED or case.addon_payment_id or order.settled_at
            or OrderSegmentSettlementManifest.objects.filter(order=order).exists()):
        raise ValidationError('原生积分转单须在服务完成后及收益结算前核对原售后')
    verify_opening(order, case)
    receipt, assets, sources = _plan(order, None, refund_equivalent_units)
    from .points_negotiation_preview import PAID_COINS_V1
    basis, term = terms(order, case.affected_provider_account_ids, case.affected_segment_ids, assets.coin_units)
    extra = term['additional_units']
    return {'order_id': order.pk, 'case_id': case.pk, 'redemption_id': receipt.pk,
            'refund_equivalent_units': refund_equivalent_units, 'coin_units': assets.coin_units,
            'points_hundredths': assets.point_hundredths, 'returned_prepaid_units': sources.prepaid_units,
            'returned_gift_units': sources.gift_units, 'returned_compensation_units': sources.compensation_units,
            'is_final': assets.is_final, 'provider_burden_basis': PAID_COINS_V1,
            'provider_terms': [term], 'precise_basis': basis, 'rounding_to_store_units': 0,
            'provider_recovery_coin_units_per_coin': COIN_HUNDREDTHS,
            'provider_recovery_preview': [{'account_id': term['account_id'], 'pending_units': term['burden_units'] - extra,
                'wallet_units': 0, 'deposit_units': 0, 'shortfall_units': extra}],
            'estimated_sufficient': extra == 0}


def signed(proposal):
    return isinstance(proposal.precise_basis, dict) and KEY in proposal.precise_basis


def executable(calculation):
    return (not calculation['is_final'] and (calculation['coin_units'] > 0 or calculation['points_hundredths'] > 0)
            and calculation['estimated_sufficient'])


def refund_evidence_query():
    from .points_transfer_wallet_refund import MARKER
    return (Q(benefit_effects__has_key=MARKER) |
            Q(points_refund__negotiation_posting__proposal__precise_basis__has_key=KEY))


def recorded(order):
    """Identify the native posting independently of the mutable order state."""
    return order.refund_records.filter(refund_evidence_query()).first() if applies(order) else None


def verify_original_locked(order):
    """Reconcile the original transfer and any later return under the existing money lock."""
    from .points_service_refund import verify_refund_history_locked

    refund = recorded(order)
    proof = verify(order, refund=refund)
    try:
        returned = verify_refund_history_locked(refund.pk) if refund else None
    except ValidationError as exc:
        raise SettlementError('原生积分转单的返款凭证待核对') from exc
    return proof, returned


def _opening_facts(order, case):
    return [current_store().slug, order.pk, case.pk, case.client_request_id, case.created_at.isoformat(),
            order.in_service_at.isoformat(), order.service_clock_version, order.service_aftersale_hours,
            case.affected_provider_account_ids, case.affected_segment_ids]


def sample_opening(order):
    from .refunds import sample_service_aftersale_opening
    from wallet.settlement_clocks import sample

    if order.status == order.Status.COMPLETED:
        return sample_service_aftersale_opening(order)
    opened_at = sample(fresh=True).at
    return opened_at if order.in_service_at and opened_at >= order.in_service_at else None


def remember_opening(case):
    case.history[-1][OPENING_KEY] = signing.dumps(_opening_facts(case.order, case), salt=OPENING_SALT)


def verify_opening(order, case):
    from engagement.confirmation import aftersale_deadline

    deadline = aftersale_deadline(order)
    if (not case.created_at or not case.client_request_id or not order.in_service_at
            or case.created_at < order.in_service_at or (order.status == order.Status.COMPLETED
                and (not deadline or case.created_at >= deadline))):
        raise ValidationError('售后申请时间超出订单售后期')
    entries = [entry.get(OPENING_KEY) for entry in (case.history or []) if isinstance(entry, dict)
               and entry.get('status') == 'OPEN' and entry.get('client_request_id') == case.client_request_id
               and entry.get('created_at') == case.created_at.isoformat()]
    try:
        valid = (len(entries) == 1 and isinstance(entries[0], str)
                 and signing.loads(entries[0], salt=OPENING_SALT) == _opening_facts(order, case))
    except signing.BadSignature:
        valid = False
    if not valid:
        raise ValidationError('原积分转单售后开案凭证待核对')


def verify_closed(order, refund):
    from .models import PointsNegotiationPosting
    from .points_negotiation_termination import verify_termination_locked
    from .points_transfer_refund_access import verification_scope

    posting = PointsNegotiationPosting.objects.filter(points_refund__refund=refund).select_related(
        'proposal', 'points_refund__refund').first()
    if not posting or not signed(posting.proposal):
        raise SettlementError('原生积分转单的首退过账凭证缺失')
    try:
        with verification_scope(order):
            return verify_termination_locked(posting)
    except ValidationError as exc:
        raise SettlementError('原生积分转单的首退结案待核对') from exc


def verify_requested_amount(proposal, data, *, recorded_request_id=None):
    if signed(proposal):
        requested = convert_coin_units(proposal.refund_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        units, amount = data.get('coin_units_per_coin'), data.get('refund_units')
        if ((amount is not None or units is not None)
                and (str(units) != str(COIN_HUNDREDTHS) or str(amount) != str(requested))):
            if recorded_request_id is not None and recorded_request_id == data.get('client_request_id'):
                raise NativeRefundRequestConflict()
            raise ValidationError('退款金额与原确认凭证不一致')
