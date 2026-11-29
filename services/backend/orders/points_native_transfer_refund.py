"""Exact first refunds of a native points transfer."""
from copy import copy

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


def recovery_preview(order, term):
    """Apply D105 in the locked store book, using only verified cash deposit."""
    account = term['account_id']
    extra = term['additional_units']
    breakdown = {'account_id': account, 'pending_units': term['burden_units'] - extra,
                 'wallet_units': 0, 'deposit_units': 0, 'shortfall_units': 0}
    if not extra:
        return breakdown
    from django.conf import settings
    from club_accounts.provider_lifecycle import lock_provider_accounts_for_read
    from users.models import EscortProfile
    from wallet.cash_deposits import verify_cash_deposit_balance
    from wallet.deposit_amounts import deposit_pool_balance, precise_cash_deposit_ready
    from wallet.models import Wallet
    from wallet.refund_recovery_order import enabled as deposit_enabled

    assignment = order.providers.get(provider_account_id=account)
    profile = EscortProfile.objects.select_for_update().filter(account_id=account, user_id=assignment.provider_id).first()
    current = lock_provider_accounts_for_read([account]).get(account)
    wallet = Wallet.objects.select_for_update().filter(account_id=account, user_id=assignment.provider_id,
        is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).first()
    if (not wallet or wallet.balance < 0 or not profile or not current or not current.is_active
            or not current.license_membership_active or current.business_cycle != assignment.provider_business_cycle):
        raise ValidationError('接替陪玩的百分位钱包或现金押金归属待核对')
    breakdown['wallet_units'] = min(wallet.balance, extra)
    extra -= breakdown['wallet_units']
    if extra and deposit_enabled() and precise_cash_deposit_ready(profile):
        platform = Wallet.objects.select_for_update().filter(user__username=settings.PLATFORM_SYSTEM_USERNAME,
            account_id__isnull=True, is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).first()
        if not platform:
            raise ValidationError('本店现金押金钱包待核对')
        try:
            verify_cash_deposit_balance(profile, wallet, platform)
            pool = deposit_pool_balance(platform)
        except ValueError as exc:
            raise ValidationError('本店实缴现金押金凭证待核对') from exc
        if platform.balance < pool or pool < 0:
            raise ValidationError('本店现金押金资金待核对')
        breakdown['deposit_units'] = min(extra, profile.deposit_paid_hundredths, pool)
    breakdown['shortfall_units'] = extra - breakdown['deposit_units']
    return breakdown


def preview(order, case, refund_equivalent_units):
    from .points_service_refund import _plan

    if (order.status != order.Status.COMPLETED or case.addon_payment_id or order.settled_at
            or OrderSegmentSettlementManifest.objects.filter(order=order).exists()):
        raise ValidationError('原生积分转单须在服务完成后及收益结算前核对原售后')
    verify_opening(order, case)
    receipt, assets, sources = _plan(order, None, refund_equivalent_units)
    from .points_negotiation_preview import PAID_COINS_V1
    basis, term = terms(order, case.affected_provider_account_ids, case.affected_segment_ids, assets.coin_units)
    recovery = recovery_preview(order, term)
    return {'order_id': order.pk, 'case_id': case.pk, 'redemption_id': receipt.pk,
            'refund_equivalent_units': refund_equivalent_units, 'coin_units': assets.coin_units,
            'points_hundredths': assets.point_hundredths, 'returned_prepaid_units': sources.prepaid_units,
            'returned_gift_units': sources.gift_units, 'returned_compensation_units': sources.compensation_units,
            'is_final': assets.is_final, 'provider_burden_basis': PAID_COINS_V1,
            'provider_terms': [term], 'precise_basis': basis, 'rounding_to_store_units': 0,
            'provider_recovery_coin_units_per_coin': COIN_HUNDREDTHS,
            'provider_recovery_preview': [recovery], 'estimated_sufficient': recovery['shortfall_units'] == 0}


def signed(proposal):
    return isinstance(proposal.precise_basis, dict) and KEY in proposal.precise_basis


def executable(calculation):
    return ((calculation['coin_units'] > 0 or calculation['points_hundredths'] > 0)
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


def verify_full_refund_for_reporting(order, proof, *, as_of):
    """Verify the signed first closure without locking a historical order."""
    from .negotiation_proposals import _decisions, _verified
    from .points_native_transfer_recovery import verify as verify_recovery
    from .points_negotiation_execution import verify_participants
    from .points_negotiation_termination import _verify_termination_from_verified_posting

    posting = getattr(proof, 'negotiation_posting', None)
    proposal = posting.proposal if posting else None
    if (not proposal or not signed(proposal) or proposal.status != 'ACCEPTED'
            or proposal.case.order_id != order.pk or posting.terms_hash != proposal.terms_hash
            or posting.accepted_at != proposal.accepted_at
            or posting.operator_id != proof.refund.operator_account_id or posting.rounding_to_store_units
            or not posting.termination_processed_at or posting.termination_processed_at > as_of):
        raise ValidationError('原生积分转单全退凭证待核对')
    case = copy(proposal.case)
    case.created_at, case.client_request_id = proposal.case_opened_at, proposal.case_request_id
    case.affected_segment_ids = proposal.affected_segment_ids
    _verified(case, proposal)
    _decisions(case, proposal)
    verify_participants(posting)
    verify_opening(order, case)
    if not proposal.provider_terms[0]['additional_units']:
        exact, term = terms(order, proposal.affected_accounts, proposal.affected_segment_ids,
                            proof.coin_units, refund=proof.refund)
        shares = list(posting.shares.select_related('assignment')[:2])
        if exact != proposal.precise_basis or proposal.provider_terms != [term] or len(shares) != 1:
            raise ValidationError('原生积分转单全退承担凭证待核对')
        share = shares[0]
        if ((share.account_id, share.assignment.order_id, share.assignment.provider_account_id) !=
                (term['account_id'], order.pk, term['account_id'])
                or (share.original_income, share.burden, share.retained_income, share.pending_deduction) !=
                   (term['original_income_units'], term['burden_units'], term['retained_units'], term['burden_units'])
                or any((share.wallet_deduction, share.wallet_transaction_id, share.deposit_deduction, share.deposit_deficit_id))):
            raise ValidationError('原生积分转单全退待结分项待核对')
    verify_recovery(order, posting, proof.refund)
    _verify_termination_from_verified_posting(posting)


def verify_requested_amount(proposal, data, *, recorded_request_id=None):
    if signed(proposal):
        requested = convert_coin_units(proposal.refund_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        units, amount = data.get('coin_units_per_coin'), data.get('refund_units')
        if ((amount is not None or units is not None)
                and (str(units) != str(COIN_HUNDREDTHS) or str(amount) != str(requested))):
            if recorded_request_id is not None and recorded_request_id == data.get('client_request_id'):
                raise NativeRefundRequestConflict()
            raise ValidationError('退款金额与原确认凭证不一致')
