"""SA07 approval and posting for a completed, directly assigned main order."""
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db.models import Exists, F, OuterRef, Q
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from console.models import AdminAuditLog
from console.permissions import get_account_permissions, is_console_account
from engagement.confirmation import aftersale_deadline
from engagement.default_funding_refunds import refund_default_sources, verified_sources, verify_default_principal_posting
from stores.context import current_store
from stores.db import transaction
from users.models import EscortProfile
from wallet.models import IdempotencyKey, Transaction, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.receipts import fingerprint_for
from wallet.services import claim_idempotency_key, get_wallet
from wallet.settlement_clocks import require_clock

from .financial_lock import lock_order_money
from .models import AfterSale, Order, OrderRefund, PlatformServiceFeeAccrual
from .refund_math import paid_coin_refund_burden
from .refunds import posted_settlement
from .settlement import compute_provider_income


PERMISSION = 'aftersale:waive_order'
SCOPE = 'order.main_waiver'
SOURCE = 'FREE_ORDER'
PROOF = 'main_order_waiver_v1'
PARTIAL_PROOF = 'main_order_partial_waiver_v1'
AUDIT_RESOURCE = 'main-order-waiver-approval'
WAIVER_REFUND_QUERY = (Q(benefit_effects__source=SOURCE) | Q(benefit_effects__has_key=PROOF)
                      | Q(benefit_effects__has_key=PARTIAL_PROOF))
PARTIAL_STEP = LEGACY_COIN_UNITS  # SA07 specifies 0.1 yuan, or one store coin.


@dataclass(frozen=True)
class PartialWaiverHistory:
    refunds: tuple[OrderRefund, ...]
    payment: Transaction
    refunded: int
    deducted_pending: int
    recovered: int
    transaction_ids: frozenset[int]
    deposit_debit_ids: frozenset[int]
    zero_income_refund: OrderRefund | None


class WaiverConflict(APIException):
    status_code = 409
    default_code = 'MAIN_ORDER_WAIVER_CONFLICT'


def current_waiver_staff(actor, legacy_operator):
    store = current_store()
    if not store or not actor or actor._state.db != store.database_alias:
        raise PermissionDenied('无权审批本店免单')
    current = ClubAccount.objects.filter(
        pk=actor.pk, business_cycle=actor.business_cycle, account_type=ClubAccount.AccountType.STAFF,
        is_active=True, can_login=True, license_membership_active=True,
    ).first()
    if (not is_console_account(current) or PERMISSION not in get_account_permissions(current)
            or not legacy_operator or not LegacyAccountMap.objects.filter(
                account=current, legacy_user_id=legacy_operator.pk).exists()):
        raise PermissionDenied('当前账号无权审批本店免单')
    return current


def waiver_evidence(refund):
    terms = refund.benefit_effects
    if isinstance(terms, dict) and terms.get('source') == SOURCE:
        if (PROOF in terms) == (PARTIAL_PROOF in terms):
            return None
        proof = terms.get(PARTIAL_PROOF, terms.get(PROOF))
        if isinstance(proof, dict):
            return proof
    return None


def is_waiver_refund(refund):
    terms = refund.benefit_effects
    return isinstance(terms, dict) and (terms.get('source') == SOURCE or PROOF in terms or PARTIAL_PROOF in terms)


def has_partial_waivers(order):
    return order.refund_records.filter(benefit_effects__has_key=PARTIAL_PROOF).exists()


def has_pending_waiver(order):
    if not order.completed_at or order.payment_status not in (
            Order.PaymentStatus.PAID, Order.PaymentStatus.PARTIALLY_REFUNDED):
        return False
    completed = set()
    if order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
        for refund in order.refund_records.filter(benefit_effects__has_key=PARTIAL_PROOF):
            proof = waiver_evidence(refund)
            if proof and type(proof.get('approval_id')) is int:
                completed.add(proof['approval_id'])
    return AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(order.pk)).exclude(pk__in=completed).exists()


def posted_waivers():
    other_refunds = OrderRefund.objects.filter(order_id=OuterRef('order_id')).exclude(pk=OuterRef('pk'))
    return OrderRefund.objects.filter(
        benefit_effects__source=SOURCE, benefit_effects__has_key=PROOF,
        order__status=Order.Status.COMPLETED, order__payment_status=Order.PaymentStatus.REFUNDED,
        order__refunded_at=F('created_at'), amount=F('order__amount'),
        customer_transaction__status=Transaction.Status.SUCCESS, customer_transaction__tx_type=Transaction.TxType.REFUND,
        customer_transaction__order_id=F('order_id'),
        customer_transaction__wallet__account_id=F('order__customer_account_id'),
        customer_transaction__balance_after=F('customer_transaction__balance_before') + F('customer_transaction__amount'),
        customer_transaction__reversal_of__isnull=True, customer_transaction__reversals__isnull=True,
    ).filter(
        Q(customer_transaction__coin_units_per_coin=LEGACY_COIN_UNITS, customer_transaction__amount=F('amount'))
        | Q(customer_transaction__coin_units_per_coin=COIN_HUNDREDTHS,
            customer_transaction__amount=F('amount') * (COIN_HUNDREDTHS // LEGACY_COIN_UNITS)),
    ).filter(~Exists(other_refunds))


def _original_share(order, history=None):
    expected_status = Order.PaymentStatus.PARTIALLY_REFUNDED if history else Order.PaymentStatus.PAID
    if (order.status != Order.Status.COMPLETED or order.payment_status != expected_status
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or not order.in_service_at or not order.completed_at or order.in_service_at > order.completed_at
            or order.escort_mode != Order.EscortMode.SINGLE or order.required_provider_count != 1
            or order.dispatch_route != Order.DispatchRoute.PUBLIC or order.requires_boss_selection
            or order.is_gift_snapshot or order.source_order_id or order.experience_kind
            or not 0 < order.amount == order.original_amount or order.funding_terms is not None
            or order.inviter_id or order.inviter_account_id or order.inviter_commission or order.promotion_id
            or order.boss_discount or order.promo_discount or order.coupon_discount or order.commission_allocation_pending
            or order.consumption_confirmed_at or posted_settlement(order)
            or (not history and (order.refunded_at or order.refund_records.exists()))
            or hasattr(order, 'points_redemption') or hasattr(order, 'reservation')
            or hasattr(order, 'platform_subsidy') or hasattr(order, 'direct_payment') or order.used_coupons.exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or order.status_logs.filter(action__in=['GRAB', 'TRANSFER']).exists()
            or not order.status_logs.filter(action='START', to_status=Order.Status.IN_SERVICE).exists()
            or not order.status_logs.filter(action='COMPLETE', to_status=Order.Status.COMPLETED).exists()):
        raise ValidationError('只可免除已完成、未结算和未退款的普通指定单陪主单')
    rows = list(order.providers.select_for_update()[:2])
    if len(rows) != 1:
        raise ValidationError('原单陪玩份额待核对')
    share = rows[0]
    original_income = compute_provider_income(
        share.settlement_base, commission_type=share.commission_type,
        commission_rate=share.commission_rate, commission_fixed=share.commission_fixed,
    )
    if (not share.provider_id or not share.provider_account_id or not share.provider_business_cycle
            or (share.provider_id, share.provider_account_id) != (order.provider_id, order.provider_account_id)
            or share.released_at or share.settled_at or share.settlement_base != order.original_amount
            or share.provider_income != original_income or order.provider_income != original_income
            or original_income + order.shop_income != order.amount):
        raise ValidationError('原单陪玩份额或抽成待核对')
    return share


def _funding(order, share, history=None):
    owners = dict(ClubAccount.objects.filter(pk__in=[order.customer_account_id, share.provider_account_id],
        license_membership_active=True).values_list('pk', 'business_cycle'))
    if (not order.customer_account_id or order.customer_account_id == share.provider_account_id
            or owners != {order.customer_account_id: order.business_cycle,
                          share.provider_account_id: share.provider_business_cycle}):
        raise ValidationError('原付款或陪玩账号周期待核对')
    buyer = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                       for_update=True, create=False, bind_missing=False)
    profile = EscortProfile.objects.select_for_update().filter(
        user_id=share.provider_id, account_id=share.provider_account_id,
    ).first()
    provider = get_wallet(account_id=share.provider_account_id, user_id=share.provider_id,
                          for_update=True, create=False, bind_missing=False)
    if (not buyer or not provider or not profile or not buyer.is_active or not provider.is_active
            or (buyer.account_id, buyer.user_id) != (order.customer_account_id, order.customer_id)
            or (provider.account_id, provider.user_id) != (share.provider_account_id, share.provider_id)):
        raise ValidationError('原付款或陪玩钱包归属待核对')
    snapshot = verify_default_principal_posting(order, buyer)
    sources = verified_sources(order, snapshot)
    if any(row.kind != 'PREPAID' or (not history and row.refunded_amount) for row in sources):
        raise ValidationError('只可免除原主单实扣的未退本金')
    payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
    original_ids = history.transaction_ids if history else {payment.pk}
    if (payment.created_at > order.in_service_at
            or order.platform_service_fees.exists()
            or order.transactions.filter(status=Transaction.Status.SUCCESS).exclude(pk__in=original_ids).exists()):
        raise ValidationError('原订单付款或资金变动待核对')
    return payment, buyer, provider, profile


def _partial_pending_at_payment(order, assignment, payment):
    units = payment.coin_units_per_coin
    if units == LEGACY_COIN_UNITS:
        return assignment.provider_income
    from .precise_settlement_models import OrderPreciseSettlementShare
    share = OrderPreciseSettlementShare.objects.filter(
        settlement__order=order, settlement__payment=payment, settlement__coin_units_per_coin=units,
        settlement__paid_amount=-payment.amount, assignment=assignment, version=0,
        handoff__isnull=True, transfer_event__isnull=True,
    ).select_related('settlement').first()
    base = convert_coin_units(assignment.settlement_base, LEGACY_COIN_UNITS, units)
    fixed = convert_coin_units(assignment.commission_fixed, LEGACY_COIN_UNITS, units)
    income = compute_provider_income(base, assignment.commission_type, assignment.commission_rate, fixed)
    if (not share or share.settlement.shares.count() != 1
            or (share.provider_id, share.provider_account_id, share.provider_business_cycle,
                share.settlement_base, share.commission_type, share.commission_rate, share.commission_fixed,
                share.provider_income, share.settlement.shop_income) != (
                assignment.provider_id, assignment.provider_account_id, assignment.provider_business_cycle,
                base, assignment.commission_type, assignment.commission_rate, fixed, income, base - income)):
        raise ValueError('原付款的百分位陪玩收益待核对')
    return income


def _approval(order, case, receipt):
    body = receipt.response if isinstance(receipt.response, dict) else {}
    audit = AdminAuditLog.objects.filter(pk=body.get('approval_id'), resource=AUDIT_RESOURCE,
        object_id=str(order.pk), operator_account_id=receipt.account_id).first()
    terms = audit.request_body if audit else {}
    if (not audit or not isinstance(terms, dict) or not case
            or (terms.get('case_id'), terms.get('request_id'), terms.get('fingerprint'))
               != (case.pk, receipt.request_id, receipt.request_fingerprint)
            or (body.get('status') == 'PENDING_FUNDS' and terms.get('case_opened_at') != case.created_at.isoformat())):
        raise WaiverConflict('免单原审批凭证待核对')
    return audit


def _ledger_row(tx, refund, kind, amount, units):
    if (not tx or tx.order_id != refund.order_id or tx.tx_type != kind or tx.amount != amount
            or tx.coin_units_per_coin != units or tx.status != Transaction.Status.SUCCESS
            or tx.balance_after != tx.balance_before + amount or tx.reversal_of_id or tx.reversals.exists()
            or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)):
        raise ValueError('免单原资金流水待核对')


def _verified_approval(refund, data):
    order = refund.order
    approval = AdminAuditLog.objects.filter(pk=data.get('approval_id'), resource=AUDIT_RESOURCE,
        object_id=str(order.pk), operator_account_id=refund.operator_account_id, operator_id=refund.operator_id).first()
    terms = approval.request_body if approval else None
    if not isinstance(terms, dict):
        raise ValueError('免单原审批凭证待核对')
    case = order.aftersales.filter(pk=data.get('case_id')).first()
    partial = PARTIAL_PROOF in refund.benefit_effects
    opened = terms.get('case_opened_at')
    opened_at = parse_datetime(opened) if isinstance(opened, str) else None
    amount = terms.get('refund_order_units') if partial else terms.get('order_amount')
    if (not case or case.account_id != order.customer_account_id or case.addon_payment_id
            or (not partial and opened != case.created_at.isoformat())
            or terms.get('order_amount') != order.amount or amount != refund.amount
            or (terms.get('case_id'), terms.get('request_id'), terms.get('fingerprint'), terms.get('reason'))
               != (case.pk, refund.client_request_id, refund.request_fingerprint, refund.reason)):
        raise ValueError('免单原审批与售后记录待核对')
    input_units = terms.get('approved_coin_units_per_coin')
    approval_amount = terms.get('approved_amount')
    cycle = terms.get('actor_cycle')
    if (input_units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or type(approval_amount) is not int
            or type(cycle) is not int or cycle <= 0
            or approval_amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, input_units)
            or fingerprint_for(approval.path, {'order_id': order.pk, 'refund_amount': approval_amount,
                'coin_units_per_coin': input_units, 'reason': refund.reason, 'actor_cycle': cycle})
               != refund.request_fingerprint):
        raise ValueError('免单原审批金额或请求凭证待核对')
    moment = terms.get('approved_at')
    approved_at = parse_datetime(moment) if isinstance(moment, str) else None
    if (not approved_at or not approved_at.tzinfo or not opened_at or not opened_at.tzinfo
            or not order.completed_at or not aftersale_deadline(order)
            or not max(opened_at, order.completed_at) <= approved_at <= refund.created_at
            or approved_at >= aftersale_deadline(order)):
        raise ValueError('免单原审批时间待核对')
    return terms, case


def _verified_plan(refund, data):
    terms, case = _verified_approval(refund, data)
    order, credit = refund.order, refund.customer_transaction
    units = data.get('coin_units_per_coin')
    keys = ('pending_deduction', 'wallet_deduction', 'deposit_deduction', 'rounding_to_store')
    if (units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or any(type(data.get(key)) is not int or data[key] < 0 for key in keys)):
        raise ValueError('免单承担凭证待核对')
    pending, wallet_debit, deposit_debit, rounding = (data[key] for key in keys)
    amount = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)
    share = order.providers.filter(pk=terms.get('assignment_id'), provider_account_id=data.get('provider_account_id'),
                                   provider_business_cycle=data.get('provider_cycle')).first()
    partial = PARTIAL_PROOF in refund.benefit_effects
    pending_before = data.get('pending_before') if partial else (
        convert_coin_units(share.provider_income, LEGACY_COIN_UNITS, units) if share else None)
    if (data.get('refund_amount') != amount
            or not share or share.provider_income != terms.get('pending_income') or not share.settlement_base
            or refund.recovered_amount != wallet_debit + deposit_debit
            or refund.recovered_coin_units_per_coin != units or pending + refund.recovered_amount != amount + rounding
            or type(pending_before) is not int or pending_before < 0
            or pending != min(pending_before, amount + rounding)
            or rounding != convert_coin_units((-refund.amount) % LEGACY_COIN_UNITS, LEGACY_COIN_UNITS, units)):
        raise ValueError('免单原份额、扣款及归店差额待核对')
    _ledger_row(credit, refund, Transaction.TxType.REFUND, amount, units)
    if ((credit.wallet.account_id, credit.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or credit.created_at != refund.created_at):
        raise ValueError('免单实际返款钱包待核对')
    wallet_tx = order.transactions.filter(pk=data.get('wallet_debit_id')).first()
    if wallet_debit:
        _ledger_row(wallet_tx, refund, Transaction.TxType.REFUND, -wallet_debit, units)
        if ((wallet_tx.wallet.account_id, wallet_tx.wallet.user_id) != (share.provider_account_id, share.provider_id)
                or deposit_debit and wallet_tx.balance_after != 0):
            raise ValueError('免单陪玩钱包承担待核对')
    elif data.get('wallet_debit_id'):
        raise ValueError('免单钱包扣款凭证待核对')
    return terms, case, share


def verify_waiver_deposit_charge(refund, profile, wallet, amount, actor, units):
    data = waiver_evidence(refund)
    allowed = (Order.PaymentStatus.PAID, Order.PaymentStatus.PARTIALLY_REFUNDED) if (
        data and PARTIAL_PROOF in refund.benefit_effects) else (Order.PaymentStatus.PAID,)
    if (not data or refund.operator_account_id != actor.pk or refund.order.payment_status not in allowed
            or refund.order.status != Order.Status.COMPLETED
            or (data.get('deposit_deduction'), data.get('coin_units_per_coin')) != (amount, units)
            or not wallet.is_active or wallet.balance or amount <= 0):
        raise ValueError('免单原押金扣款或审批凭证待核对')
    terms, case, share = _verified_plan(refund, data)
    if (case.status != 'OPEN' or terms.get('case_opened_at') != case.created_at.isoformat()
            or (profile.account_id, profile.user_id, profile.deposit_business_cycle) !=
            (share.provider_account_id, share.provider_id, share.provider_business_cycle)
            or (wallet.account_id, wallet.user_id, wallet.coin_units_per_coin) !=
               (share.provider_account_id, share.provider_id, units)):
        raise ValueError('免单实缴押金归属待核对')


def _cash_debits(refund, data, share):
    ids = {data['wallet_debit_id']} if data['wallet_deduction'] else set()
    deposit_id = None
    if data['deposit_deduction']:
        gap = refund.deposit_deficits.filter(pk=data.get('deposit_deficit_id'), source_kind='DIRECT',
            account_id=share.provider_account_id, account_business_cycle=share.provider_business_cycle,
            coin_units_per_coin=data['coin_units_per_coin'], amount=data['deposit_deduction']).first()
        if not gap:
            raise ValueError('免单押金缺口回执待核对')
        debit = gap.source_store_transaction
        _ledger_row(debit, refund, Transaction.TxType.DEPOSIT_INCOME, -gap.amount, data['coin_units_per_coin'])
        if (debit.wallet.account_id or not debit.wallet.user_id
                or debit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or (debit.deposit_owner_id, debit.deposit_business_cycle) != (gap.account_id, gap.account_business_cycle)):
            raise ValueError('免单实缴押金流水归属待核对')
        ids.add(debit.pk)
        deposit_id = debit.pk
    elif data.get('deposit_deficit_id'):
        raise ValueError('免单押金扣款凭证待核对')
    return ids, deposit_id


def verify_partial_waivers(order):
    """Read each approval and the ordered returns against one original debit."""
    store = current_store()
    if (not store or order._state.db != store.database_alias or order.status != Order.Status.COMPLETED
            or order.payment_status != Order.PaymentStatus.PARTIALLY_REFUNDED or order.required_provider_count != 1
            or order.funding_terms is not None or not order.in_service_at
            or order.original_amount != order.amount or order.is_gift_snapshot
            or order.addon_intents.filter(payment__isnull=False).exists()):
        raise ValueError('主单部分免单的原订单待核对')
    assignments = list(order.providers.all()[:2])
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(assignments) != 1 or len(payments) != 1:
        raise ValueError('主单部分免单的原付款或陪玩待核对')
    refunds = tuple(order.refund_records.select_related('customer_transaction__wallet').order_by('pk'))
    payment = payments[0]
    units = payment.coin_units_per_coin
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    original_income = _partial_pending_at_payment(order, assignments[0], payment)
    sources = verified_sources(order, verify_default_principal_posting(order, payment.wallet), lock=False)
    if not refunds or payment.wallet.user_id != order.customer_id or payment.created_at > order.in_service_at:
        raise ValueError('主单部分免单的原付款待核对')
    movements = {payment.pk}
    refund_ids, deposits = set(), set()
    refunded = pending = recovered = 0
    zero_income_refund = None
    previous_at = payment.created_at
    for refund in refunds:
        data = waiver_evidence(refund)
        if not data or PARTIAL_PROOF not in refund.benefit_effects or refund.amount <= 0 or refund.amount % PARTIAL_STEP:
            raise ValueError('主单部分免单的原金额或来源待核对')
        terms, case, share = _verified_plan(refund, data)
        credit = refund.customer_transaction
        if (terms.get('payment_id') != payment.pk or data.get('payment_id') != payment.pk
                or data['coin_units_per_coin'] != units or credit.wallet_id != payment.wallet_id
                or credit.pk <= max(movements) or credit.created_at < previous_at
                or (share.provider_id, share.provider_account_id) != (order.provider_id, order.provider_account_id)
                or share.provider_income != order.provider_income or data.get('shop_credit_ids') != []
                or data.get('pending_before') != original_income - pending
                or data.get('pending_remaining') != original_income - pending - data['pending_deduction']
                or data.get('remaining_refundable') != paid - refunded - credit.amount):
            raise ValueError('主单部分免单的原付款及剩余金额待核对')
        if not isinstance(case.history, list) or sum(1 for entry in case.history if isinstance(entry, dict)
                and (entry.get('created_at'), entry.get('client_request_id'), entry.get('resolved_at'), entry.get('status'),
                     entry.get('operator_id'), entry.get('resolution')) == (
                    terms['case_opened_at'], terms.get('case_request_id'), refund.created_at.isoformat(), 'PARTIALLY_REFUNDED',
                    refund.operator_account_id, refund.reason)) != 1:
            raise ValueError('主单部分免单的原工单轮次待核对')
        debits, deposit_id = _cash_debits(refund, data, share)
        if movements.intersection(debits) or any(pk <= credit.pk for pk in debits):
            raise ValueError('主单部分免单资金流水重复或顺序不一致')
        movements.update({credit.pk, *debits})
        refund_ids.add(credit.pk)
        if deposit_id:
            deposits.add(deposit_id)
        refund_ids.update(debits - {deposit_id})
        refunded += credit.amount
        pending += data['pending_deduction']
        recovered += refund.recovered_amount
        previous_at = credit.created_at
        if data['pending_deduction'] and pending == original_income:
            zero_income_refund = refund
    restored = 0
    for row in sources:
        if row.kind != 'PREPAID' or row.refunded_amount != min(row.amount, max(0, refunded - restored)):
            raise ValueError('主单部分免单的原本金批次顺序待核对')
        restored += row.amount
    if (not 0 < refunded < paid or refunded != pending + recovered
            or order.refunded_at != previous_at
            or set(order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS)
                   .values_list('pk', flat=True)) != refund_ids
            or (not order.settled_at and set(order.transactions.filter(status=Transaction.Status.SUCCESS)
                   .values_list('pk', flat=True)) != movements)):
        raise ValueError('主单部分免单的原批次或实际退款不一致')
    return PartialWaiverHistory(refunds, payment, refunded, pending, recovered, frozenset(movements),
                                frozenset(deposits), zero_income_refund)


def verify_posted_waiver(refund):
    """Reconcile the approved operation with its actual original-source refund."""
    store = current_store()
    data = waiver_evidence(refund)
    order, credit = refund.order, refund.customer_transaction
    if data and PARTIAL_PROOF in refund.benefit_effects:
        history = verify_partial_waivers(order)
        if any(row.pk == refund.pk for row in history.refunds):
            return credit
    if (not store or refund._state.db != store.database_alias
            or not data or not posted_waivers().filter(pk=refund.pk).exists()):
        raise ValueError('订单原全额免单凭证待核对')
    terms, case, share = _verified_plan(refund, data)
    if (case.status != 'REFUNDED' or case.operator_id != refund.operator_account_id
            or case.resolved_at != refund.created_at or case.resolution != refund.reason):
        raise ValueError('免单原审批或结案凭证待核对')
    snapshot = verify_default_principal_posting(order, credit.wallet)
    sources = verified_sources(order, snapshot, lock=False)
    payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
    if (payment.pk != terms.get('payment_id') or payment.pk != data.get('payment_id')
            or payment.pk >= credit.pk or payment.created_at > refund.created_at
            or any(row.kind != 'PREPAID' or row.refunded_amount != row.amount for row in sources)):
        raise ValueError('免单原本金批次或付款待核对')
    units = data['coin_units_per_coin']
    debits, _ = _cash_debits(refund, data, share)
    transaction_ids = {payment.pk, credit.pk, *debits}
    shop_ids = data.get('shop_credit_ids')
    if not isinstance(shop_ids, list) or not all(type(pk) is int for pk in shop_ids):
        raise ValueError('免单门店到账凭证待核对')
    shop_amount = convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, units)
    expected = [amount for amount in (shop_amount, data['rounding_to_store']) if amount]
    credits = list(order.transactions.filter(pk__in=shop_ids).order_by('pk'))
    if len(credits) != len(expected) or shop_ids != [row.pk for row in credits]:
        raise ValueError('免单门店到账凭证待核对')
    for row, amount in zip(credits, expected):
        _ledger_row(row, refund, Transaction.TxType.SHOP_INCOME, amount, units)
        if row.wallet.account_id or not row.wallet.user_id or row.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME:
            raise ValueError('免单门店到账钱包待核对')
    if (set(order.transactions.filter(status=Transaction.Status.SUCCESS).values_list('pk', flat=True))
            != transaction_ids | set(shop_ids)):
        raise ValueError('免单订单对账发现其他资金流水')
    return credit


def read_waiver_credit(refund):
    try:
        return verify_posted_waiver(refund)
    except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned):
        return None


def verified_waiver_order_ids(order_ids):
    refunds = posted_waivers().filter(order_id__in=order_ids).select_related('order', 'customer_transaction__wallet')
    return {refund.order_id for refund in refunds if read_waiver_credit(refund) is not None}


def verify_waiver_deposit_origin(deficit):
    refund = deficit.refund
    verify_posted_waiver(refund)
    data = waiver_evidence(refund)
    if (data.get('deposit_deficit_id'), data.get('deposit_deduction'), data.get('coin_units_per_coin'),
            data.get('provider_account_id'), data.get('provider_cycle')) != (
            deficit.pk, deficit.amount, deficit.coin_units_per_coin, deficit.account_id, deficit.account_business_cycle):
        raise ValueError('免单原押金扣款凭证待核对')


def _post(order, case, refund, payment, plan, buyer, provider, profile, shop, clock, actor, legacy_operator):
    from common.logging_utils import new_trace_id
    from wallet.refund_deposit import charge_waiver_deposit
    from .aftersale import append_history
    from .notifier import notify_order_update
    from .refunds import schedule_refund_notices
    from .services import _credit_wallet
    from .state_machine import log_only

    units = plan['coin_units_per_coin']
    partial = PARTIAL_PROOF in refund.benefit_effects
    amount = plan['refund_amount']
    trace = new_trace_id()
    posting = dict(order=order, event=SCOPE, trace_id=trace, log_after_commit=True, posting_clock=clock,
                   operator=legacy_operator, operator_account=actor, coin_units_per_coin=units)
    refund_default_sources(order, refund.amount, wallet_units=units)
    refund.customer_transaction = _credit_wallet(**posting, amount=amount, tx_type=Transaction.TxType.REFUND,
        remark=f'主单免单返款：{order.order_no}', user_id=buyer.user_id, account_id=buyer.account_id)
    refund.recovered_amount = plan['wallet_deduction'] + plan['deposit_deduction']
    refund.recovered_coin_units_per_coin = units
    refund.save(update_fields=['customer_transaction', 'recovered_amount', 'recovered_coin_units_per_coin'])
    if plan['wallet_deduction']:
        debit_amount = plan['wallet_deduction']
        before = provider.balance
        provider.balance -= debit_amount
        provider.save(update_fields=['balance'])
        debit = Transaction.objects.create(wallet=provider, order=order, tx_type=Transaction.TxType.REFUND,
            amount=-debit_amount, balance_before=before, balance_after=provider.balance, coin_units_per_coin=units,
            operator=legacy_operator, operator_account=actor, remark=f'主单免单承担：{order.order_no}')
        plan['wallet_debit_id'] = debit.pk
    if plan['deposit_deduction']:
        refund.save(update_fields=['benefit_effects'])
        gap = charge_waiver_deposit(refund=refund, profile=profile, wallet=provider, platform=shop,
                                    amount=plan['deposit_deduction'], operator=legacy_operator,
                                    operator_account=actor, units=units)
        plan['deposit_deficit_id'] = gap.pk
    shop_amount = 0 if partial else convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, units)
    shop_ids = []
    for value, label in ((shop_amount, '主单免单门店收入'), (plan['rounding_to_store'], '主单免单取整差额')):
        credit = _credit_wallet(**posting, amount=value, tx_type=Transaction.TxType.SHOP_INCOME,
                                remark=f'{label}：{order.order_no}', platform=True)
        if credit:
            shop_ids.append(credit.pk)
    plan['shop_credit_ids'] = shop_ids
    refund.benefit_effects = {'source': SOURCE, (PARTIAL_PROOF if partial else PROOF): plan}
    refund.save(update_fields=['benefit_effects'])

    order.payment_status = (Order.PaymentStatus.PARTIALLY_REFUNDED if partial else Order.PaymentStatus.REFUNDED)
    order.refunded_at = clock.at
    if not partial:
        order.settled_at = clock.at
    order.save(update_fields=['payment_status', 'refunded_at', 'settled_at', 'updated_at'])
    case.status = 'PARTIALLY_REFUNDED' if partial else 'REFUNDED'
    case.resolution, case.operator, case.resolved_at = refund.reason, actor, clock.at
    append_history(case)
    from wallet.income_priority_evidence import attach_closure
    attach_closure(case)
    case.save(update_fields=['status', 'resolution', 'operator', 'resolved_at', 'history'])
    log_only(order, action='REFUND', operator=legacy_operator, operator_account=actor, reason=refund.reason)
    verify_posted_waiver(refund)
    if not partial and settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        from .platform_service_fee import record_at_settlement
        record_at_settlement(order, payment, clock.at, prior_refunds=(refund,))
        if not order.platform_service_fees.filter(payment=payment, status=PlatformServiceFeeAccrual.Status.NOT_DUE,
                                                 fee_coin_hundredths=0).exists():
            raise ValueError('原付款结算前全额免单的平台服务费凭证待核对')
    schedule_refund_notices(order, refund.amount, partial=partial)
    transaction.on_commit(lambda: notify_order_update(order), robust=True)
    from wallet.notifier import notify_wallet_update
    transaction.on_commit(lambda: notify_wallet_update(provider), robust=True)


@transaction.atomic
def approve_waiver(request, *, order_id, refund_amount, input_units, reason, request_id):
    from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
    from wallet.cash_deposits import verify_cash_deposit_balance
    from wallet.deposit_amounts import deposit_pool_balance
    from wallet.refund_deposit import enabled as deposit_enabled
    from .aftersale import append_history

    actor = current_waiver_staff(request.account, request.legacy_user)
    fingerprint = fingerprint_for(request.path, {'order_id': order_id, 'refund_amount': refund_amount,
        'coin_units_per_coin': input_units, 'reason': reason, 'actor_cycle': actor.business_cycle})
    pause = None
    try:
        admit_wallet_write()
    except WalletBookWritePaused as exc:
        pause = exc
    lifecycle = None
    if pause is None and settings.PROVIDER_LIFECYCLE_INTEGRATION_ENABLED:
        from engagement import settlement_lifecycle
        lifecycle = settlement_lifecycle.capture(order_id, include_inviter=False)
        settlement_lifecycle.lock(lifecycle)
    if pause is None and settings.PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED:
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise NotFound('本店订单不存在')
    case = order.aftersales.select_for_update().first()
    actor = current_waiver_staff(actor, request.legacy_user)
    receipt = IdempotencyKey.objects.select_for_update().filter(account=actor, request_id=request_id).first()
    if receipt:
        if receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint:
            raise WaiverConflict('此操作编号已用于其他请求')
        result = receipt.response
        if not isinstance(result, dict) or result.get('status') not in ('PENDING_FUNDS', 'POSTED'):
            raise WaiverConflict('免单原回执待核对')
        if (result['status'] == 'POSTED' and (type(result.get('refund_id')) is not int or result['refund_id'] <= 0)
                or result['status'] == 'PENDING_FUNDS' and 'refund_id' in result):
            raise WaiverConflict('免单原回执待核对')
    approval = _approval(order, case, receipt) if receipt else None
    if receipt and receipt.response.get('refund_id'):
        refund = order.refund_records.filter(pk=receipt.response['refund_id']).first()
        try:
            data = waiver_evidence(refund) if refund else None
            if (not data or data.get('approval_id') != approval.pk
                    or receipt.response != {**data, 'status': 'POSTED', 'refund_id': refund.pk}):
                raise ValueError('免单原回执待核对')
            verify_posted_waiver(refund)
        except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
            raise WaiverConflict('免单原返款凭证待核对') from exc
        request._request._business_audit_recorded = True
        return receipt.response
    if pause:
        raise pause
    if lifecycle is not None:
        settlement_lifecycle.verify(order_id, lifecycle, include_inviter=False)
    lock_order_money()
    history = verify_partial_waivers(order) if has_partial_waivers(order) else None
    share = _original_share(order, history)
    allowed_case_statuses = ('OPEN', 'PARTIALLY_REFUNDED') if history and not receipt else ('OPEN',)
    if (case and (case.account_id != order.customer_account_id or case.status not in allowed_case_statuses
                  or case.addon_payment_id or case.affected_segment_ids
                  or case.negotiation_proposals.exists() or case.withdrawal_holds.exists()
                  or case.income_adjustments.exists()
                  or case.affected_provider_account_ids not in (None, [], [share.provider_account_id]))):
        raise WaiverConflict('原售后范围或状态待核对')
    if not receipt and has_pending_waiver(order):
        raise WaiverConflict('本单已有免单审批，请使用原操作编号')
    payment, buyer, provider, profile = _funding(order, share, history)
    clock = require_clock()
    deadline = aftersale_deadline(order)
    if not receipt and (not deadline or not order.completed_at <= clock.at < deadline):
        raise ValidationError('订单已过售后期，不能发起免单')
    units = buyer.coin_units_per_coin
    if provider.coin_units_per_coin != units:
        raise ValidationError('老板和陪玩钱包精度待核对')
    requested = convert_coin_units(refund_amount, input_units, LEGACY_COIN_UNITS)
    returned = convert_coin_units(requested, LEGACY_COIN_UNITS, units)
    remaining = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units) - (history.refunded if history else 0)
    partial = requested < order.amount
    if requested <= 0 or returned > remaining:
        raise ValidationError('免单金额超过原付款剩余可退金额')
    if history and returned == remaining:
        raise ValidationError('本次将退清原付款，需另行核对累计全额免单')
    if partial and (requested % PARTIAL_STEP or payment.coin_units_per_coin != units):
        raise ValidationError('部分免单金额须为整店币，且沿用原付款钱包精度')
    if partial and any(value is None for value in (order.service_clock_version, order.service_aftersale_hours,
                                                   order.service_freeze_hours, order.service_deposit_percent)):
        raise ValidationError('原服务结算时点待核对')
    allocation = paid_coin_refund_burden(coin_units=requested, original_price_weights={share.pk: share.settlement_base})
    burden = convert_coin_units(allocation.amounts[share.pk], LEGACY_COIN_UNITS, units)
    pending_before = (_partial_pending_at_payment(order, share, payment) if partial else
                      convert_coin_units(share.provider_income, LEGACY_COIN_UNITS, units))
    if history:
        pending_before -= history.deducted_pending
    pending = min(pending_before, burden)
    rounding = burden - returned
    remainder = burden - pending
    wallet_debit = min(remainder, provider.balance)
    deposit_debit = 0
    shop = get_platform_wallet(for_update=True) if remainder else None
    if shop and (not shop.is_active or shop.coin_units_per_coin != units):
        raise ValidationError('门店钱包精度或状态待核对')
    if remainder > wallet_debit and profile.deposit_paid_hundredths and deposit_enabled():
        if profile.deposit_business_cycle != share.provider_business_cycle:
            raise ValidationError('原实缴押金周期待核对')
        verify_cash_deposit_balance(profile, provider, shop, now=clock.at)
        pool = deposit_pool_balance(shop)
        if shop.balance < pool:
            raise ValidationError('门店实缴押金账目待核对')
        deposit_available = convert_coin_units(profile.deposit_paid_hundredths, COIN_HUNDREDTHS, units)
        deposit_debit = min(remainder - wallet_debit, deposit_available, pool)
    if buyer.balance + returned > coin_amount_limit(units) or (
            not partial and shop and shop.balance + remainder - deposit_debit > coin_amount_limit(units)):
        raise ValidationError('入账金额超过钱包余额上限')

    actor = current_waiver_staff(actor, request.legacy_user)
    if not receipt:
        if not claim_idempotency_key(account=actor, request_id=request_id, scope=SCOPE):
            raise WaiverConflict('此操作编号已用于其他请求')
        receipt = IdempotencyKey.objects.get(account=actor, request_id=request_id)
        receipt.request_fingerprint = fingerprint
        if not case:
            case = AfterSale.objects.create(order=order, account_id=order.customer_account_id, reason=reason,
                                            client_request_id=request_id)
            case.created_at = clock.at
            append_history(case)
            case.save(update_fields=['created_at', 'history'])
        elif case.status == 'PARTIALLY_REFUNDED':
            case.created_at, case.client_request_id = clock.at, request_id
            case.status, case.reason = 'OPEN', reason
            case.resolution, case.operator, case.resolved_at = '', None, None
            append_history(case)
            case.save(update_fields=['created_at', 'client_request_id', 'status', 'reason',
                                     'resolution', 'operator', 'resolved_at', 'history'])
        terms = {'case_id': case.pk, 'case_opened_at': case.created_at.isoformat(),
            'payment_id': payment.pk, 'assignment_id': share.pk, 'order_amount': order.amount,
            'pending_income': share.provider_income, 'reason': reason, 'request_id': request_id,
            'fingerprint': fingerprint, 'approved_at': clock.at.isoformat(),
            'actor_cycle': actor.business_cycle,
            'approved_amount': refund_amount, 'approved_coin_units_per_coin': input_units}
        if partial:
            terms.update(refund_order_units=requested, case_request_id=case.client_request_id)
        approval = AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=actor,
            operator_name=(actor.nickname or actor.username)[:150], path=request.path, method='POST',
            resource=AUDIT_RESOURCE, object_id=str(order.pk), status_code=200,
            request_body=terms)
    elif (approval.request_body.get('payment_id'), approval.request_body.get('assignment_id'),
          approval.request_body.get('order_amount'), approval.request_body.get('pending_income')) != (
          payment.pk, share.pk, order.amount, share.provider_income):
        raise WaiverConflict('原付款或陪玩待结收益已变化，请核对免单审批')
    elif partial and approval.request_body.get('refund_order_units') != requested:
        raise WaiverConflict('原审批免单金额待核对')

    plan = {'approval_id': approval.pk, 'case_id': case.pk, 'payment_id': payment.pk,
            'refund_amount': returned, 'coin_units_per_coin': units, 'provider_account_id': share.provider_account_id,
            'provider_cycle': share.provider_business_cycle, 'pending_deduction': pending,
            'wallet_deduction': wallet_debit, 'deposit_deduction': deposit_debit, 'rounding_to_store': rounding}
    if partial:
        plan.update(pending_before=pending_before, pending_remaining=pending_before - pending,
                    remaining_refundable=remaining - returned)
    shortfall = remainder - wallet_debit - deposit_debit
    if shortfall:
        result = {**plan, 'status': 'PENDING_FUNDS', 'shortfall': shortfall}
    else:
        refund = OrderRefund.objects.create(order=order, amount=requested, reason=reason,
            operator=request.legacy_user, operator_account=actor, created_at=clock.at,
            client_request_id=request_id, request_fingerprint=fingerprint,
            benefit_effects={'source': SOURCE, (PARTIAL_PROOF if partial else PROOF): plan})
        _post(order, case, refund, payment, plan, buyer, provider, profile, shop, clock, actor, request.legacy_user)
        result = {**plan, 'status': 'POSTED', 'refund_id': refund.pk}
    receipt.response = result
    receipt.save(update_fields=['response', 'request_fingerprint'])
    request._request._business_audit_recorded = True
    return result
