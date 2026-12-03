"""Verify first full SA07 refunds of completed, assigned points orders."""
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import Order, OrderPointsFundingAllocation, OrderPointsSettlement, OrderPrestartHandoff
from .points_service_payment import MARKER, verify_original_payment
from .segment_financial_capture import verified_points_shares


POINTS_PROOF = 'main_order_points_waiver_v1'
POINTS_BASIS = 'points_basis'
FULL_EQUIVALENT = 'full_waiver_equivalent_amount'


def original_basis(order, share, receipt):
    """Return original facts common to approval, recovery and read-only verification."""
    try:
        attribution = order.original_attribution
        coverage = attribution.financial_coverage
        segment = attribution.segments.get()
        snapshot = segment.financial_snapshot
    except (ObjectDoesNotExist, MultipleObjectsReturned) as exc:
        raise ValidationError('积分免单缺少唯一原履约或待结收益凭证') from exc
    payment = receipt.payment
    units = verify_original_payment(order, receipt)
    sources = list(order.funding_allocations.select_related('lot').order_by('pk'))
    if (order.status != Order.Status.COMPLETED
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or order.dispatch_route != Order.DispatchRoute.PUBLIC or order.requires_boss_selection
            or order.escort_mode != Order.EscortMode.SINGLE or order.required_provider_count != 1
            or order.is_gift_snapshot or order.source_order_id or order.experience_kind
            or order.boss_discount or order.promo_discount or order.coupon_discount or order.promotion_id
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.commission_allocation_pending or order.consumption_confirmed_at
            or hasattr(order, 'reservation') or hasattr(order, 'platform_subsidy') or hasattr(order, 'direct_payment')
            or order.used_coupons.exists() or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderPointsSettlement.objects.filter(order=order).exists()
            or OrderPointsFundingAllocation.objects.filter(redemption=receipt).exists()
            or OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
            or not isinstance(order.funding_terms, dict) or order.funding_terms.get(MARKER) != {'receipt_id': receipt.pk}
            or receipt.order_id != order.pk or not 0 < receipt.paid_units == order.amount < receipt.deal_units
            or not receipt.points_hundredths or receipt.deal_units != order.original_amount
            or not order.in_service_at or not order.completed_at or not segment.started_at
            or not max(payment.created_at, receipt.ledger.created_at) <= order.in_service_at <= order.completed_at
            or not payment.created_at <= segment.started_at <= order.completed_at
            or order.status_logs.filter(action__in=('GRAB', 'TRANSFER')).exists()
            or not order.status_logs.filter(action='START', to_status=Order.Status.IN_SERVICE).exists()
            or not order.status_logs.filter(action='COMPLETE', to_status=Order.Status.COMPLETED).exists()
            or attribution.status != 'ACTIVE' or attribution.original_amount != receipt.deal_units
            or attribution.rounding_surplus
            or (coverage.status, coverage.source, coverage.deal_amount) != ('ACTIVE', 'WALLET_POINTS', receipt.deal_units)
            or not share or not share.provider_account_id or not share.provider_id or not share.provider_business_cycle
            or share.order_id != order.pk or share.released_at or share.settled_at or order.providers.count() != 1
            or (share.provider_account_id, share.provider_id) != (order.provider_account_id, order.provider_id)
            or segment.released_at or segment.original_share != receipt.deal_units
            or (segment.provider_account_id, segment.provider_business_cycle)
               != (share.provider_account_id, share.provider_business_cycle)
            or not sources or any(row.kind != 'PREPAID' or row.lot.coin_units_per_coin != units for row in sources)):
        raise ValidationError('积分免单的原付款或履约凭证待核对')
    expected = verified_points_shares(order, [share], [segment], receipt)[segment.provider_account_id]
    if (snapshot.retained_basis is not None
            or (snapshot.incoming_basis, snapshot.commission_type, snapshot.commission_rate,
                snapshot.commission_fixed, snapshot.income_at_entry) !=
               (expected.settlement_base, expected.commission_type, expected.commission_rate,
                expected.commission_fixed, expected.provider_income)
            or snapshot.game_commission_snapshot != share.game_commission_snapshot
            or snapshot.commission_source != order.commission_source
            or snapshot.fixed_rule_total != (order.commission_fixed if expected.commission_type == 'FIXED' else None)
            or not 0 <= expected.provider_income <= receipt.paid_units):
        raise ValidationError('积分免单的原待结收益待核对')
    pending = convert_coin_units(snapshot.income_at_entry, LEGACY_COIN_UNITS, units)
    if units != LEGACY_COIN_UNITS:
        from .points_service_payment import verify_native_split

        pending = verify_native_split(order, receipt, share, snapshot.income_at_entry)['provider_income']
    return {'redemption_id': receipt.pk, 'points_ledger_id': receipt.ledger_id,
            'equivalent_units': receipt.deal_units, 'points_hundredths': receipt.points_hundredths,
            'points_config_version': receipt.config_version, 'group_coin_units': receipt.group_coin_units,
            'group_points_hundredths': receipt.group_points_hundredths,
            'segment_id': segment.pk, 'snapshot_id': snapshot.pk, 'pending_income': pending,
            'sources': [[row.pk, row.lot_id, row.amount] for row in sources]}


def initial_basis(order, share, *, lock):
    from .points_service_refund import _plan

    receipt, assets, sources = _plan(order, None, order.points_redemption.deal_units, lock=lock)
    require_full_assets(receipt, assets, sources)
    return original_basis(order, share, receipt)


def require_full_assets(receipt, assets, sources):
    if (not assets.is_final or (assets.coin_units, assets.point_hundredths, sources.prepaid_units) !=
            (receipt.paid_units, receipt.points_hundredths, receipt.paid_units)):
        raise ValidationError('积分主单首次全免须按原付款退清本金和积分')


def verify_full_equivalent(basis, approval, result):
    for record, unit_field in ((approval, 'approved_coin_units_per_coin'), (result, 'coin_units_per_coin')):
        units = record.get(unit_field)
        amount = record.get(FULL_EQUIVALENT)
        if (units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or type(amount) is not int
                or amount != convert_coin_units(basis['equivalent_units'], LEGACY_COIN_UNITS, units)):
            raise ValidationError('积分免单成交等值与原付款不符')


def verify_case_scope(case, share, basis):
    if (case.affected_segment_ids not in (None, [], [basis['segment_id']])
            or case.affected_provider_account_ids not in (None, [], [share.provider_account_id])):
        raise ValidationError('积分免单售后范围与原履约待核对')


def posting_units(refund, order, receipt, wallet, assets, sources, *, clock):
    from .main_order_waiver import _verified_approval, waiver_evidence

    data = waiver_evidence(refund)
    if (POINTS_PROOF not in refund.benefit_effects or not data
            or refund.created_at != clock.at or order.settled_at or order.refunded_at
            or order.payment_status != Order.PaymentStatus.PAID
            or refund.customer_transaction_id or receipt.payment.wallet_id != wallet.pk
            or not wallet.is_active or wallet.coin_units_per_coin != receipt.payment.coin_units_per_coin):
        raise ValidationError('积分免单原批准或当前钱包待核对')
    require_full_assets(receipt, assets, sources)
    approval, case = _verified_approval(refund, data)
    share = order.providers.filter(pk=approval.get('assignment_id')).first()
    basis = original_basis(order, share, receipt)
    verify_case_scope(case, share, basis)
    verify_full_equivalent(basis, approval, data)
    if (case.status != 'OPEN' or case.resolved_at or approval.get(POINTS_BASIS) != basis
            or data.get(POINTS_BASIS) != basis or data.get('coin_units_per_coin') != wallet.coin_units_per_coin
            or approval.get('payment_id') != receipt.payment_id or data.get('payment_id') != receipt.payment_id):
        raise ValidationError('积分免单原批准与原付款待核对')
    return wallet.coin_units_per_coin


def verify_asset_link(order, receipt, row):
    """Bind the dual-asset history entry to the same refund and original clock."""
    from .main_order_waiver import waiver_evidence

    refund, credit, ledger = row.refund, row.coin_transaction, row.points_ledger
    proof = waiver_evidence(refund)
    if (not proof or refund.customer_transaction_id != row.coin_transaction_id
            or not credit or not ledger or not row.is_final or row.created_at != refund.created_at
            or credit.created_at != refund.created_at or ledger.created_at != refund.created_at
            or (order.settled_at, order.refunded_at) != (refund.created_at, refund.created_at)
            or order.status != Order.Status.COMPLETED or order.payment_status != Order.PaymentStatus.REFUNDED
            or (row.equivalent_units, row.coin_units, row.points_hundredths, row.prepaid_units)
                != (receipt.deal_units, receipt.paid_units, receipt.points_hundredths, receipt.paid_units)
            or (proof.get('payment_id'), proof.get('points_refund_id'), proof.get('returned_points_hundredths'))
                != (receipt.payment_id, row.pk, row.points_hundredths)):
        raise ValidationError('积分免单实际返款和返还积分待核对')
