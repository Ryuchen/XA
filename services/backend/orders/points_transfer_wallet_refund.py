"""Bridge an accepted legacy points transfer refund to its converted wallet."""
from copy import copy

from rest_framework.exceptions import ValidationError

from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS

from .models import OrderOriginalShareTransfer, OrderSegmentSettlementManifest, PointsNegotiationPosting


MARKER = 'points_transfer_wallet_refund_v1'


def supports(order, case):
    if (order.required_provider_count != 1 or order.source_order_id
            or order.is_gift_snapshot or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or case.addon_payment_id or order.addon_intents.filter(payment__isnull=False).exists()):
        return False
    segments = list(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)
                    .values_list('next_segment_id', flat=True)[:2])
    return (len(segments) == 1 and case.affected_segment_ids == segments
            and order.funding_allocations.exists()
            and not order.funding_allocations.exclude(kind='PREPAID', lot__coin_units_per_coin=COIN_HUNDREDTHS).exists())


def executable(order, case, calculation):
    terms = calculation['provider_terms']
    return (len(terms) == 1 and not terms[0]['additional_units'] and not calculation['is_final']
            and calculation['coin_units'] > 0 and not calculation['rounding_to_store_units']
            and supports(order, case) and not OrderSegmentSettlementManifest.objects.filter(order=order).exists())


def basis(order, receipt, wallet, proposal, refund, *, posted):
    from .negotiation_proposals import _decisions, _verified
    from .points_negotiation_preview import verified_asset_terms
    from .refunds import request_fingerprint

    case = copy(proposal.case)
    case.created_at, case.client_request_id = proposal.case_opened_at, proposal.case_request_id
    case.affected_segment_ids = proposal.affected_segment_ids
    _verified(case, proposal)
    _decisions(case, proposal, lock=True)
    assets = verified_asset_terms(proposal)
    terms = proposal.provider_terms
    from .points_service_payment import uses_native_payment
    from .points_native_transfer_refund import signed, terms as native_terms, verify_opening
    from wallet.money import convert_coin_units
    native = uses_native_payment(order)
    source_units = COIN_HUNDREDTHS if native else LEGACY_COIN_UNITS
    if (case.order_id != order.pk or proposal.status != 'ACCEPTED' or not proposal.case_request_id
            or not supports(order, case) or len(terms) != 1 or (not native and terms[0]['additional_units'])
            or not 0 <= refund.amount <= receipt.paid_units
            or assets['is_final'] != (refund.amount == receipt.paid_units)
            or (assets['is_final'] and (not native or assets['points_hundredths'] != receipt.points_hundredths))
            or (not refund.amount and (not native or not assets['points_hundredths']))
            or assets['redemption_id'] != receipt.pk or assets['coin_units'] != refund.amount
            or assets['prepaid_units'] != refund.amount or assets.get('prior_refund_id')
            or native != signed(proposal)
            or terms[0]['burden_units'] != (convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
                                           if native else proposal.refund_units)
            or receipt.payment.coin_units_per_coin != source_units
            or receipt.payment.wallet_id != wallet.pk or wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or (wallet.account_id, wallet.user_id) != (order.customer_account_id, order.customer_id)
            or not refund.client_request_id or refund.order_id != order.pk or refund.reason != proposal.explanation
            or refund.request_fingerprint != request_fingerprint(refund.amount, refund.reason,
                {'proposal_id': proposal.pk, 'terms_hash': proposal.terms_hash, 'equivalent_units': proposal.refund_units})
            or not receipt.payment.created_at <= proposal.accepted_at <= refund.created_at):
        raise ValidationError('积分转单的原签名、付款或钱包待核对')
    if native:
        verify_opening(order, case)
        exact, term = native_terms(order, proposal.affected_accounts, proposal.affected_segment_ids,
                                   refund.amount, refund=refund)
        if exact != proposal.precise_basis or terms != [term]:
            raise ValidationError('原生积分转单的逐段退款承担待核对')
    rows = list(order.funding_allocations.select_for_update().select_related('lot').order_by('pk'))
    try:
        expected = plan_refund([RefundablePart(row.pk, row.kind, row.amount, 0) for row in rows],
                               convert_coin_units(refund.amount, LEGACY_COIN_UNITS, source_units), units=source_units)
    except FundingPlanError as exc:
        raise ValidationError('积分转单的原本金批次待核对') from exc
    if any(row.refunded_amount != (expected[row.pk] if posted else 0) for row in rows):
        raise ValidationError('积分转单退款与原本金批次不一致')
    return {'proposal_id': proposal.pk, 'terms_hash': proposal.terms_hash, 'wallet_id': wallet.pk,
            'payment_id': receipt.payment_id, 'points_ledger_id': receipt.ledger_id, 'refund_id': refund.pk,
            **({'source_coin_units_per_coin': source_units} if native else {}),
            'sources': [[row.pk, row.lot_id, row.amount, expected[row.pk]] for row in rows]}


def verify_credit(order, receipt, proof, saved):
    from .points_native_transfer_refund import signed

    refund, credit = proof.refund, proof.coin_transaction
    posting = PointsNegotiationPosting.objects.select_for_update().select_related('proposal__case').filter(
        points_refund=proof).first()
    if (not posting or posting.rounding_to_store_units
            or posting.operator_id != refund.operator_account_id or posting.terms_hash != posting.proposal.terms_hash
            or posting.proposal.refund_units != proof.equivalent_units):
        raise ValidationError('积分转单的百分位退款凭证待核对')
    native = signed(posting.proposal)
    if not native and (proof.is_final or refund.recovered_amount):
        raise ValidationError('积分转单的百分位退款凭证待核对')
    if proof.coin_units:
        if (not credit or not credit.created_at or refund.customer_transaction_id != credit.pk
                or not refund.created_at <= credit.created_at <= posting.created_at):
            raise ValidationError('积分转单的百分位钱包返款待核对')
        wallet, returned_at = credit.wallet, credit.created_at
        expected_credits = {credit.pk}
    else:
        if not native or not proof.points_hundredths or credit or refund.customer_transaction_id:
            raise ValidationError('纯退积分的原支付或钱包凭证待核对')
        wallet, returned_at = receipt.payment.wallet, refund.created_at
        expected_credits = set()
    if saved != basis(order, receipt, wallet, posting.proposal, refund, posted=True):
        raise ValidationError('积分转单的百分位退款凭证待核对')
    if (native and proof.points_hundredths and (
            not proof.points_ledger_id or not proof.points_ledger.created_at
            or not returned_at <= proof.points_ledger.created_at <= posting.created_at)):
        raise ValidationError('原生积分转单的积分返还时间待核对')
    credits = set(order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS,
                                            amount__gt=0).values_list('pk', flat=True))
    if credits != expected_credits:
        raise ValidationError('积分转单存在无法归属的退款入账')
    if native:
        from .points_native_transfer_recovery import verify
        verify(order, posting, refund)
