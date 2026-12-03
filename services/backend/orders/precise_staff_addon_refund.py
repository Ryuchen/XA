"""Verify a first, principal-only refund of one staff team's independent add-ons."""
import json

from django.core import signing
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS
from .models import OrderAddonFundingReleaseRun, OrderAddonPayment
from .points_funding_allocation import plan_rebalance
from .precise_team_retained_addon import independent_staff_intent, staff_order, verify_staff_reservation


KIND = 'precise_staff_addon_refund_v1'
SALT = 'orders.precise-staff-addon-refund.v1'


def original_payments(order, plan):
    if not staff_order(order, plan) or order.refund_records.exists() or order.prestart_handoffs.exists():
        return []
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related(
        'intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk')[:3])
    if (len(payments) != 2 or len({(row.intent.provider_id, row.intent.segment_id) for row in payments}) != 1
            or any(not independent_staff_intent(row.intent) or row.coin_units_per_coin != COIN_HUNDREDTHS
                   or row.funding_required or row.store_income or row.handovers.exists() for row in payments)):
        return []
    return payments


def tied_payout_follows_refund(refund, share):
    from wallet.models import Transaction
    from .addon_refund import _wallet_execution_receipt
    from .precise_settlement import _valid_credit

    income = share.income_transaction
    if income is None or income.amount <= 0:
        return False
    credit = refund.buyer_transaction
    store = current_store()
    assignment = share.assignment
    # Both original writers insert Transaction rows under the same store's order money lock.
    # Their wallet row order is meaningful only after proving both rows belong to these operations.
    return bool(store and income._state.db == credit._state.db == refund._state.db == store.database_alias
                and income.pk > credit.pk
                and assignment.order_id == share.settlement.order_id == income.order_id == refund.order_id
                and share.posted_at == assignment.settled_at == income.created_at == refund.created_at
                and (assignment.provider_account_id, assignment.provider_id) ==
                    (share.provider_account_id, share.provider_id) == (income.wallet.account_id, income.wallet.user_id)
                and income.remark == f'订单收入：{refund.order.order_no}'
                and _valid_credit(income, order_id=refund.order_id, amount=share.provider_income,
                                  kind=Transaction.TxType.INCOME, units=COIN_HUNDREDTHS)
                and _wallet_execution_receipt(refund.proposal, refund, verify_payment=False))


def _facts(refund):
    from .addon_payment import verify_order_debit_links
    from .precise_addon import _hundredths, _payment_amounts
    from .settlement import SettlementError
    from .staff_grab_funding import verified_shortfall

    order = refund.order
    plan = getattr(order, 'precise_settlement', None)
    store = current_store()
    payments = original_payments(order, plan)
    if (not store or refund._state.db != store.database_alias
            or refund.payment_id not in {row.pk for row in payments}
            or list(order.addon_refunds.values_list('pk', flat=True)[:2]) != [refund.pk]):
        raise ValidationError('客服双陪须核对唯一实退和两笔原加购付款')
    shares = list(plan.shares.select_related('assignment', 'income_transaction__wallet')[:3])
    if len(shares) != 2:
        raise ValidationError('客服双陪加购返款须早于两席入账')
    for share in shares:
        observations = (share.posted_at, share.assignment.settled_at,
                        share.income_transaction.created_at if share.income_transaction else None)
        if (any(at is not None and at < refund.created_at for at in observations)
                or (refund.created_at in observations and not tied_payout_follows_refund(refund, share))):
            raise ValidationError('客服双陪加购返款须早于两席入账')
    verify_order_debit_links(order, table_exists=True)
    allocations = verify_staff_reservation(order, plan, cutoff=min(row.paid_at for row in payments),
                                           verify_usage=True)
    allocation = allocations[0]
    if allocation.addon_releases.exists() or allocation.precise_releases.exists():
        raise ValidationError('客服双陪原补资已有其他释放，须按原凭证处理')
    credit = refund.buyer_transaction
    net_addons = []
    try:
        main_required = verified_shortfall(order, plan)
        for payment in payments:
            line = _payment_amounts(order, plan, payment)
            principal = _hundredths(payment.principal)
            income = _hundredths(payment.provider_income)
            returned = credit.amount if payment.pk == refund.payment_id else 0
            net_principal = sum(row.amount - row.refunded_amount for row in payment.allocations.filter(kind='PREPAID'))
            if (income != principal or net_principal != principal - returned or line.provider != income - returned
                    or line.shop or line.main_deduction or line.cash_deficit):
                raise ValidationError('客服双陪加购只支持本笔本金和本人原待结等额退款')
            net_addons.append([payment.pk, payment.buyer_transaction_id, principal, income, net_principal, line.provider])
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    before = max(0, main_required + sum(income - principal for _, _, principal, income, _, _ in net_addons))
    after = max(0, main_required + sum(income - principal for _, _, _, _, principal, income in net_addons))
    rebalance = plan_rebalance(allocations=[(allocation.pk, allocation.amount, 0)], required=after)
    if (credit.amount <= 0 or refund.buyer_coin_units_per_coin != COIN_HUNDREDTHS
            or any(part['kind'] != 'PREPAID' for part in refund.proposal.source_plan)
            or before != rebalance.allocated_before or rebalance.release_parts or rebalance.remaining):
        raise ValidationError('客服双陪加购退款后的原补资净额待核对')
    return {'store': store.slug, 'order_id': order.pk, 'refund_id': refund.pk, 'credit_id': credit.pk,
            'proposal_id': refund.proposal_id, 'payments': net_addons, 'required_before': before, 'required': after,
            'allocations': [[allocation.pk, allocation.receipt_id, allocation.amount, 0]]}


def record(refund):
    facts = _facts(refund)
    return OrderAddonFundingReleaseRun.objects.create(
        refund=refund, required_amount=facts['required'], allocated_before=facts['required_before'],
        released_amount=0, allocation_snapshot=facts['allocations'],
        ordinary_refund_snapshot={'kind': KIND, 'signature': signing.dumps(facts, salt=SALT)})


def verify(refund):
    run = OrderAddonFundingReleaseRun.objects.filter(refund=refund).first()
    snapshot = run.ordinary_refund_snapshot if run else None
    if not isinstance(snapshot, dict) or snapshot.get('kind') != KIND:
        raise ValidationError('客服双陪加购原补资回执待核对')
    try:
        saved = signing.loads(snapshot['signature'], salt=SALT)
    except (signing.BadSignature, KeyError, TypeError, ValueError) as exc:
        raise ValidationError('客服双陪加购原补资回执待核对') from exc
    facts = _facts(refund)
    # Python equality treats False and 0.0 as 0. The stored accounting facts require integers.
    actual = [saved, run.allocation_snapshot, run.allocated_before, run.required_amount, run.released_amount]
    expected = [facts, facts['allocations'], facts['required_before'], facts['required'], 0]
    if (json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True)
            or run.created_at < refund.created_at or run.releases.exists()
            or (refund.order.settled_at and run.created_at > refund.order.settled_at)):
        raise ValidationError('客服双陪加购原补资回执待核对')
    return run
