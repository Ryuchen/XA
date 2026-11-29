"""Proof of each funded-order source when refunding into a hundredth wallet."""
from rest_framework.exceptions import ValidationError
from django.core import signing

from engagement.funding_wallet import validate_order_funding_sources
from engagement.selected_funding_precision import uses_precise_funding, verify_sources
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.models import Transaction


EVIDENCE_KEY = 'legacy_funding_full_return'
PRECISE_EVIDENCE_KEY = 'precise_funding_full_return'


def evidence_key(basis):
    return PRECISE_EVIDENCE_KEY if basis['coin_units_per_coin'] == COIN_HUNDREDTHS else EVIDENCE_KEY


def requires_proof(refund, order=None):
    order = order or refund.order
    from .precise_negotiation import requires_selected_principal_refund_proof
    from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof
    if requires_selected_principal_refund_proof(refund, order) or requires_cutover_proof(refund):
        return False
    effects = refund.benefit_effects if isinstance(refund.benefit_effects, dict) else {}
    return (EVIDENCE_KEY in effects or PRECISE_EVIDENCE_KEY in effects or order.funding_terms is not None and (
        effects.get('wallet_coin_units_per_coin') == COIN_HUNDREDTHS
        or refund.customer_transaction_id and refund.customer_transaction.coin_units_per_coin == COIN_HUNDREDTHS))


def basis_for(order, wallet, amount, *, lock=False, refund=None):
    """Verify the first full refund of an unstarted order and its original sources."""
    from .models import OrderPlatformSubsidy, OrderPointsFundingAllocation, OrderPrestartHandoff
    from .precise_discount_funding import recorded
    from .refunds import RefundError, posted_settlement
    from .staff_assigned_refund import KEY as STAFF_WINNER, applies as staff_winner, basis as winner_basis

    assigned_staff_grab = staff_winner(order)
    previous_proof = refund.benefit_effects.get(PRECISE_EVIDENCE_KEY) if refund else None
    legacy_staff_refund = (assigned_staff_grab and refund and not refund.plan_fingerprint
                           and isinstance(previous_proof, dict) and STAFF_WINNER not in previous_proof)

    if (wallet.coin_units_per_coin != COIN_HUNDREDTHS or order.funding_terms is None
            or order.amount <= 0 or amount != order.amount
            or (order.required_provider_count != 1 and (not assigned_staff_grab or legacy_staff_refund))
            or order.is_gift_snapshot or order.experience_kind or order.in_service_at or order.source_order_id
            or not order.provider_account_id or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.consumption_confirmed_at or posted_settlement(order)
            or order.point_allocations.exists() or hasattr(order, 'default_points_snapshot')
            or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or (not recorded(order) and OrderPointsFundingAllocation.objects.filter(service_order=order).exists())
            or (not refund and (not wallet.is_active or order.refund_records.exists()
                or order.business_cycle != order.customer_account.business_cycle))):
        raise RefundError('该退款方式的钱包记账单位待核对')
    entries = order.transactions.filter(status=Transaction.Status.SUCCESS, tx_type=Transaction.TxType.PAY)
    payments = list((entries.select_for_update() if lock else entries).order_by('pk')[:2])
    units = COIN_HUNDREDTHS if uses_precise_funding(order) else LEGACY_COIN_UNITS
    original_amount = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
    if (len(payments) != 1 or payments[0].wallet_id != wallet.pk or wallet.user_id != order.customer_id
            or wallet.account_id != order.customer_account_id or payments[0].reversal_of_id
            or payments[0].reversals.exists() or payments[0].coin_units_per_coin != units
            or payments[0].amount != -original_amount
            or payments[0].balance_before + payments[0].amount != payments[0].balance_after):
        raise RefundError('原付款钱包或记账单位待核对', code='REFUND_LEDGER_INCOMPLETE')
    allocations = order.funding_allocations.select_related('lot').order_by('pk')
    rows = list(allocations.select_for_update() if lock else allocations)
    try:
        validate_order_funding_sources(order, rows)
        if units == COIN_HUNDREDTHS:
            verify_sources(order, payments[0], fully_refunded=bool(refund))
    except ValidationError as exc:
        raise RefundError('原付款批次待核对', code='REFUND_LEDGER_INCOMPLETE') from exc
    if (not rows or sum(row.amount for row in rows) != original_amount
            or any(row.refunded_amount != (row.amount if refund else 0) for row in rows)):
        raise RefundError('原付款批次与累计退额待核对', code='REFUND_LEDGER_INCOMPLETE')
    payment = payments[0]
    if refund and (payment.created_at > refund.created_at or payment.created_at > refund.customer_transaction.created_at):
        raise RefundError('原付款与退款的发生次序待核对', code='REFUND_RECEIPT_REVIEW')
    proof = {'payment_id': payment.pk, 'wallet_id': wallet.pk, 'coin_units_per_coin': units,
             'sources': [[row.pk, row.lot_id, row.kind, row.amount] for row in rows]}
    if assigned_staff_grab and not legacy_staff_refund:
        proof[STAFF_WINNER] = winner_basis(order, payment, lock=lock, refund=refund)
    return proof


def verify_confirmed_plan(order, amount, basis, token):
    from .refunds import PLAN_SALT, RefundError

    try:
        if not isinstance(token, str):
            raise signing.BadSignature('Missing refund confirmation')
        confirmed = signing.loads(token or '', salt=PLAN_SALT, max_age=600)
    except signing.BadSignature:
        confirmed = None
    if (not isinstance(confirmed, dict) or confirmed.get('order_id') != order.pk
            or confirmed.get('refund_amount') != amount or confirmed.get(evidence_key(basis)) != basis):
        raise RefundError('退款试算已变化或过期，请重新试算确认', code='REFUND_PLAN_CHANGED')


def verify_posted(refund, *, require_assigned_proof=False):
    from .models import Order
    from .refunds import RefundError
    from .staff_grab_funding import REFUND_KEY, verify_posted_refund
    from .staff_assigned_refund import KEY as STAFF_WINNER, fingerprint

    order = Order.objects.get(pk=refund.order_id)
    if isinstance(refund.benefit_effects, dict) and REFUND_KEY in refund.benefit_effects:
        try:
            return verify_posted_refund(order, refund)
        except (ValidationError, ValueError) as exc:
            raise RefundError('客服抢单的原关池退款凭证待核对', code='REFUND_RECEIPT_REVIEW') from exc
    tx = refund.customer_transaction
    if (not tx or tx.order_id != order.pk or tx.coin_units_per_coin != COIN_HUNDREDTHS
            or not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get('wallet_coin_units_per_coin') != COIN_HUNDREDTHS
            or tx.tx_type != Transaction.TxType.REFUND or tx.status != Transaction.Status.SUCCESS
            or tx.amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or tx.operator_account_id != refund.operator_account_id or tx.operator_id != refund.operator_id
            or tx.created_at < refund.created_at
            or tx.balance_after != tx.balance_before + tx.amount or tx.reversal_of_id or tx.reversals.exists()
            or not refund.client_request_id or refund.recovered_amount
            or order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.REFUNDED
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]
            or list(order.transactions.filter(status='SUCCESS', tx_type='REFUND').values_list('pk', flat=True)) != [tx.pk]):
        raise RefundError('原混合资金退款回执待核对', code='REFUND_RECEIPT_REVIEW')
    try:
        basis = basis_for(order, tx.wallet, refund.amount, refund=refund)
    except RefundError as exc:
        raise RefundError('原混合资金退款批次待核对', code='REFUND_RECEIPT_REVIEW') from exc
    if refund.benefit_effects.get(evidence_key(basis)) != basis:
        raise RefundError('原混合资金退款批次待核对', code='REFUND_RECEIPT_REVIEW')
    if ((require_assigned_proof and STAFF_WINNER not in basis)
            or (STAFF_WINNER in basis and refund.plan_fingerprint != fingerprint(basis))):
        raise RefundError('原胜出后开工前退款凭证待核对', code='REFUND_RECEIPT_REVIEW')
    return tx
