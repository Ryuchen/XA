"""D207 fee adjustments, sourced from already authorized refund receipts."""
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.context import current_database
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderAddonRefund, PlatformServiceFeeAccrual, PlatformServiceFeeReversal
from .settlement import SettlementError


def _hundredths(amount, units):
    return convert_coin_units(amount, units, COIN_HUNDREDTHS)


def _primary_credit(refund, payment, *, basis_key=None, settled_at=None):
    from console.payroll_refund_performance import verify_refund_wallet_event
    from .early_completion_returns import is_completion_refund

    if not refund.customer_transaction_id:
        raise ValueError('退款缺少原返款关联')
    execution = getattr(refund, 'negotiation_execution', None)
    if execution and execution.proposal.precise_basis is not None:
        from .precise_negotiation import settled_refund_evidence

        share = settled_refund_evidence(refund.order)
        if not share or share.execution.refund_id != refund.pk:
            raise ValueError('原协商返款凭证待核对')
        if basis_key and (not share.execution.proposal.precise_basis.get(basis_key)
                          or share.execution.finalized_at != settled_at):
            raise ValueError('优惠订单的原协商结算待核对')
        credit = share.execution.customer_transaction
    else:
        if basis_key:
            raise ValueError('优惠订单缺少原协商结算')
        credit = verify_refund_wallet_event(refund)
        if is_completion_refund(refund):
            from .precise_settlement import verify_plan
            from .precise_settlement_models import OrderPreciseSettlement

            plan = OrderPreciseSettlement.objects.filter(order_id=refund.order_id, payment=payment).first()
            if not plan:
                raise ValueError('提前完成的订单缺少原百分位分账')
            verify_plan(refund.order, plan, list(refund.order.providers.order_by('pk')))
    if (credit.pk != refund.customer_transaction_id or credit.wallet_id != payment.wallet_id
            or refund.order_id != payment.order_id or credit.created_at < payment.created_at):
        raise ValueError('退款返款与原付款关联不唯一')
    return credit


def _verified_team_refund_credits(order, payment, settled_at, refunds):
    from .precise_negotiation import settled_refund_evidence
    from .staff_grab_funding import marked

    staff = marked(order)
    if (order.required_provider_count != 2 or (order.funding_terms is not None and not staff) or not settled_at
            or payment.coin_units_per_coin != COIN_HUNDREDTHS or settled_at != order.settled_at):
        raise ValueError('双陪原付款或结算待核对')
    current = settled_refund_evidence(order)
    if not current or current.execution.finalized_at != settled_at:
        raise ValueError('双陪协商结算凭证待核对')
    if (order.addon_intents.filter(payment__isnull=False).exists()
            and not (current.execution.proposal.precise_basis.get('team') or {}).get('retained_addon')):
        raise ValueError('双陪保留加购的结算凭证待核对')
    previous = getattr(current, '_verified_previous_share', None)
    executions = (previous.execution, current.execution) if previous else (current.execution,)
    if len(refunds) != len(executions) or {refund.pk for refund in refunds} != {item.refund_id for item in executions}:
        raise ValueError('双陪协商实退凭证不完整')
    credits = {}
    for item in executions:
        basis = item.proposal.precise_basis
        credit = item.customer_transaction
        if (not basis.get('team') or (staff and not basis['team'].get('staff_grab')) or basis.get('payment_id') != payment.pk
                or credit.wallet_id != payment.wallet_id or credit.created_at < payment.created_at):
            raise ValueError('双陪返款与原付款待核对')
        credits[item.refund_id] = credit
    return credits


def primary_cash_basis(payment, settled_at, gross, refunds, *, team_period_end=None):
    """Original basis after the cash actually returned by settlement."""
    paid = _hundredths(-payment.amount, payment.coin_units_per_coin)
    order = payment.order
    if (not order or paid != _hundredths(order.amount, LEGACY_COIN_UNITS)
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or payment.reversal_of_id or payment.reversals.exists() or payment.created_at > settled_at
            or payment.balance_after != payment.balance_before + payment.amount):
        raise ValueError('主单原付款待核对')
    from .main_order_waiver import DUAL_PROOF
    from .platform_service_fee import team_fee_proof_required, verify_team_fee_settlement
    from .precise_discount import requires_proof as discount_proof_required
    from .precise_vip_discount import fee_proof_required as vip_fee_proof_required, verify_fee_settlement

    refunds = list(refunds)
    from .dual_hourly_transfer_refund import PROOF, is_transferred_refund

    if len(refunds) == 1 and is_transferred_refund(refunds[0]):
        from .segment_settlement import verify_finalized
        from stores.db import transaction

        refund = refunds[0]
        manifest = getattr(order, 'segment_settlement_manifest', None)
        discount = _hundredths(order.coupon_discount, LEGACY_COIN_UNITS)
        if (not manifest or not settled_at or order.settled_at != settled_at
                or paid + discount != gross or refund.created_at > settled_at):
            raise ValueError('同席提前完成平台服务费基数待核对')
        # 逐段清单会重新核对付款时的共券分摊、原本金来源和实际返款。
        with transaction.atomic():
            verify_finalized(order, manifest)
        proof = manifest.plan.get(PROOF, {})
        credit = refund.customer_transaction
        if (proof.get('payment_id'), proof.get('refund_id'), proof.get('credit_id')) != (payment.pk, refund.pk, credit.pk):
            raise ValueError('同席提前完成平台服务费基数待核对')
        return gross - _hundredths(credit.amount, credit.coin_units_per_coin)
    team_credits = {}
    if team_fee_proof_required(order, payment):
        if refunds:
            if (len(refunds) == 1 and payment.coin_units_per_coin == LEGACY_COIN_UNITS
                    and hasattr(refunds[0], 'dual_hourly_completion')):
                from .early_completion_hours import dual_hourly_fee_basis

                return dual_hourly_fee_basis(payment, settled_at, gross, refunds[0])
            if not (len(refunds) == 1 and isinstance(refunds[0].benefit_effects, dict)
                    and DUAL_PROOF in refunds[0].benefit_effects):
                team_credits = _verified_team_refund_credits(order, payment, settled_at, refunds)
        elif not verify_team_fee_settlement(order, payment, settled_at, team_period_end=team_period_end):
            raise ValueError('双陪原分账待核对')
    plan = getattr(order, 'precise_settlement', None)
    discount = discount_proof_required(order, plan)
    vip = not discount and vip_fee_proof_required(order, payment)
    if discount:
        from .precise_settlement import verify_plan

        if not plan or plan.discount_terms is None or plan.payment_id != payment.pk:
            raise ValueError('百分位优惠订单的原分账或返款待核对')
        if not refunds:
            if plan.finalized_at != settled_at:
                raise ValueError('百分位优惠订单的原分账时点待核对')
            verify_plan(order, plan, list(order.providers.order_by('pk')))
    if vip and not refunds:
        verify_fee_settlement(order, payment, settled_at)
    returned = 0
    basis_key = 'ordinary_discount' if discount else 'vip_renewal' if vip else None
    for refund in refunds:
        credit = team_credits.get(refund.pk) or _primary_credit(
            refund, payment, basis_key=basis_key, settled_at=settled_at)
        if refund.created_at > settled_at or credit.created_at > settled_at:
            raise ValueError('原返款晚于结算')
        returned += _hundredths(credit.amount, credit.coin_units_per_coin)
    if not 0 <= returned <= paid <= gross:
        raise ValueError('原返款与原价待核对')
    return 0 if returned == paid else gross - returned


def _refund_source(fee):
    if fee.addon_settlement_id:
        addon = fee.addon_settlement.payment
        if addon.buyer_transaction_id != fee.payment_id or addon.intent.order_id != fee.order_id:
            raise ValueError('加购退款与原计提付款不符')
        return 'addon_refund', addon.refund_records.exclude(
            buyer_transaction__created_at__lte=fee.settled_at, created_at__lte=fee.settled_at
        ).select_related('buyer_transaction', 'proposal', 'payment')
    return 'order_refund', fee.order.refund_records.select_related('customer_transaction', 'order')


def _adjustment_facts(fee, refunds):
    from .platform_service_fee_evidence import accrued_license_matches
    from console.payroll_refund_performance import verify_addon_refund_wallet_event
    from .platform_service_fee import RATE_BPS, _addon_basis, _original_order_basis, fee_hundredths

    gross = fee.original_coin_hundredths
    basis = fee.net_original_coin_hundredths if fee.net_original_coin_hundredths is not None else gross
    retained = fee.fee_coin_hundredths
    payment = fee.payment
    if (fee.status != PlatformServiceFeeAccrual.Status.ACCRUED or gross is None or basis is None
            or retained is None or fee.rate_bps != RATE_BPS or fee.settled_at != fee.order.settled_at
            or not accrued_license_matches(fee)
            or fee_hundredths(basis, fee.rate_bps) != retained or payment.amount >= 0
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.created_at > fee.settled_at or payment.reversal_of_id or payment.reversals.exists()
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.wallet.account_id != fee.order.customer_account_id):
        raise ValueError('原计提或付款凭证待核对')
    paid = _hundredths(-payment.amount, payment.coin_units_per_coin)
    if fee.addon_settlement_id:
        addon_settlement = fee.addon_settlement
        if (addon_settlement.settled_at != fee.settled_at
                or _addon_basis(addon_settlement.payment, fee.settled_at) != (gross, basis) or gross != paid):
            raise ValueError('加购原计提基数待核对')
    elif (payment.order_id != fee.order_id or paid != _hundredths(fee.order.amount, LEGACY_COIN_UNITS)
            or gross != _original_order_basis(fee.order) or hasattr(fee.order, 'points_redemption')):
        raise ValueError('主单原付款或原计提基数待核对')

    events = []
    for refund in refunds:
        addon = isinstance(refund, OrderAddonRefund)
        if addon:
            credit = verify_addon_refund_wallet_event(refund)
        else:
            credit = _primary_credit(refund, payment)
        if (credit.wallet_id != payment.wallet_id or credit.created_at <= fee.settled_at
                or refund.created_at <= fee.settled_at):
            raise ValueError('原退款金额或结算次序待核对')
        events.append((credit.created_at, credit.pk, refund.pk, credit))

    returned = gross - basis
    facts = {}
    for at, _, refund_id, credit in sorted(events):
        returned += _hundredths(credit.amount, credit.coin_units_per_coin)
        if returned > paid or returned > gross:
            raise ValueError('累计原返款超过实付或原价待核对')
        net = 0 if returned == paid else gross - returned
        next_fee = fee_hundredths(net, fee.rate_bps)
        facts[refund_id] = {'refund_transaction_id': credit.pk, 'refunded_at': at,
            'refund_month': timezone.localdate(at, timezone.get_default_timezone()).replace(day=1),
            'net_original_coin_hundredths': net, 'retained_fee_coin_hundredths': next_fee,
            'reversed_fee_coin_hundredths': retained - next_fee}
        retained = next_fee
    return facts


def _verified_history(fee, *, pending_refund_id=None, cutoff=None):
    source, query = _refund_source(fee)
    rows_query = fee.reversals.all()
    if cutoff is not None:
        credit_field = 'customer_transaction' if source == 'order_refund' else 'buyer_transaction'
        actual_before = {f'{credit_field}__created_at__lt': cutoff}
        missing_credit = {f'{credit_field}__isnull': True, 'created_at__lt': cutoff}
        query = query.filter(Q(**actual_before) | Q(**missing_credit))
        rows_query = rows_query.filter(
            Q(**{f'{source}__{key}': value for key, value in actual_before.items()})
            | Q(**{f'{source}__{key}': value for key, value in missing_credit.items()})
            | Q(refunded_at__lt=cutoff))
    refunds = list(query)
    if source == 'order_refund':
        credits = fee.order.transactions.filter(
            tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS, amount__gt=0
        )
        if cutoff is not None:
            credits = credits.filter(created_at__lt=cutoff)
        actual = set(credits.values_list('pk', flat=True))
        if actual != {refund.customer_transaction_id for refund in refunds}:
            raise ValueError('主单实退流水与原退款凭证不完整')
        before = [refund for refund in refunds if refund.created_at <= fee.settled_at
                  and refund.customer_transaction.created_at <= fee.settled_at]
        from .platform_service_fee import team_fee_proof_required
        from .precise_discount import requires_proof as discount_proof_required
        from .precise_vip_discount import fee_proof_required as vip_fee_proof_required

        team = team_fee_proof_required(fee.order, fee.payment)
        plan = getattr(fee.order, 'precise_settlement', None)
        if (team or before or discount_proof_required(fee.order, plan) or vip_fee_proof_required(fee.order, fee.payment)
                or fee.net_original_coin_hundredths != fee.original_coin_hundredths):
            from .platform_service_fee import RATE_BPS, SUPPORTED_POLICY_VERSIONS, _original_order_basis, fee_hundredths

            original = _original_order_basis(fee.order)
            basis = fee.net_original_coin_hundredths
            if basis is None:
                basis = fee.original_coin_hundredths
            if (fee.settled_at != fee.order.settled_at or original is None or original != fee.original_coin_hundredths
                    or primary_cash_basis(fee.payment, fee.settled_at, original, before) != basis):
                raise ValueError('结算前实退与计提基数不符')
            if fee.status != PlatformServiceFeeAccrual.Status.REVIEW and (
                    fee.policy_version not in SUPPORTED_POLICY_VERSIONS or fee.rate_bps != RATE_BPS
                    or fee_hundredths(basis, fee.rate_bps) != fee.fee_coin_hundredths):
                raise ValueError('结算前实退款的计提值不符')
        before_ids = {refund.pk for refund in before}
        refunds = [refund for refund in refunds if refund.pk not in before_ids]
    rows = list(rows_query)
    if not refunds and not rows:
        return {}, True
    facts = _adjustment_facts(fee, refunds)
    recorded = {
        getattr(row, f'{source}_id'): {key: getattr(row, key) for key in event}
        for row in rows
        if (event := facts.get(getattr(row, f'{source}_id'))) and not row.review_reason
    }
    expected = {refund_id: event for refund_id, event in facts.items() if refund_id != pending_refund_id}
    return facts, len(recorded) == len(rows) and recorded == expected


def record_after_refund(refund):
    """Called after real asset posting under the order and money locks."""
    if refund._state.db != current_database():
        return
    scope = PlatformServiceFeeAccrual.objects.select_for_update().filter(order_id=refund.order_id)
    if isinstance(refund, OrderAddonRefund):
        scope = scope.filter(addon_settlement__payment_id=refund.payment_id)
        source, credit = 'addon_refund', refund.buyer_transaction
    else:
        scope = scope.filter(addon_settlement__isnull=True, payment__order_id=refund.order_id)
        source, credit = 'order_refund', refund.customer_transaction
    fee = scope.first()
    if fee is None or (fee.addon_settlement_id and credit and credit.created_at <= fee.settled_at
                       and refund.created_at <= fee.settled_at):
        return
    identity = {f'{source}_id': refund.pk}
    if PlatformServiceFeeReversal.objects.filter(**identity).exists():
        return
    try:
        facts, complete = _verified_history(fee, pending_refund_id=refund.pk)
        details = facts.get(refund.pk) if complete else None
    except (SettlementError, ValidationError, ValueError):
        details = None
    PlatformServiceFeeReversal.objects.create(accrual=fee, **identity,
        **(details or {'review_reason': 'REFUND_EVIDENCE_UNVERIFIED'}))


def fee_after_refunds(fee):
    if (not fee.addon_settlement_id and fee.status == PlatformServiceFeeAccrual.Status.NOT_DUE
            and fee.payment.order_id is None):
        # A fully refunded addon has no payout row. The order detail verifies
        # the original addon payment and zero net basis together.
        return 0, None
    if not fee.addon_settlement_id and hasattr(fee.order, 'points_redemption'):
        from .platform_service_fee_points import fee_for_settled_points
        return fee_for_settled_points(fee)
    if fee.status == PlatformServiceFeeAccrual.Status.REVIEW:
        return None, fee.review_reason or None
    from .platform_service_fee_evidence import accrued_amount

    try:
        original_fee = accrued_amount(fee)
    except (SettlementError, ValidationError, ValueError):
        # The original net basis can itself depend on refunds posted before settlement.
        if fee.cancellation_refund_id or (
            not fee.addon_settlement_id and fee.order.refund_records.filter(
                Q(created_at__lte=fee.settled_at) | Q(customer_transaction__created_at__lte=fee.settled_at)
            ).exists()
        ):
            return None, 'REFUND_EVIDENCE_UNVERIFIED'
        return None, 'ACCRUAL_EVIDENCE_UNVERIFIED'
    if original_fee is None:
        return None, 'ACCRUAL_EVIDENCE_UNVERIFIED'
    if fee.cancellation_refund_id:
        return original_fee, None
    try:
        facts, complete = _verified_history(fee)
    except (SettlementError, ValidationError, ValueError):
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    if not complete:
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    if facts:
        return next(reversed(facts.values()))['retained_fee_coin_hundredths'], None
    return fee.fee_coin_hundredths, fee.review_reason or None
