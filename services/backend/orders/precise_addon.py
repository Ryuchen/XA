"""Exact, single-provider add-on receipts linked to the original service split."""
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderAddonPayment, OrderAddonSettlement, OrderOriginalShareTransfer, OrderPointsFundingAllocation
from .precise_settlement_models import OrderPreciseSettlement
from .settlement import SettlementError


def _hundredths(amount):
    return convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def _original_provider(order, intent, plan):
    shares = list(plan.shares.all()[:2])
    if (order.required_provider_count != 1 or order.service_clock_version is None
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or order.refund_records.exists()
            or OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or len(shares) != 1 or shares[0].provider_account_id != intent.provider_id
            or shares[0].commission_type != 'PERCENT'
            or shares[0].provider_business_cycle != intent.segment.provider_business_cycle
            or intent.segment.provider_account_id != intent.provider_id
            or intent.segment.attribution.order_id != order.pk
            or intent.buyer_id != order.customer_account_id
            or intent.confirmation_coin_units_per_coin != COIN_HUNDREDTHS
            or not isinstance(intent.commission_snapshot, dict)
            or intent.commission_snapshot.get('type') != 'PERCENT'
            or intent.commission_snapshot.get('rate') != shares[0].commission_rate
            or intent.principal != intent.amount or intent.gift or intent.compensation
            or intent.amount * shares[0].commission_rate % 100):
        raise SettlementError('加购原付款、陪玩或比例抽成待核对')
    return shares[0]


def verify_purchase(order, intent, wallet, *, lock):
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from users.models import EscortProfile
    from .addon_payment import _commission_plan
    from .precise_settlement import verify_plan

    if (not getattr(settings, 'ORDINARY_SERVICE_FUNDING_ENABLED', False)
            or order.status != order.Status.IN_SERVICE or order.settled_at
            or not wallet or wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or wallet.account_id != intent.buyer_id or wallet.user_id != order.customer_id
            or order.aftersales.filter(status='OPEN').exists()
            or OrderAddonPayment.objects.filter(intent__order=order).exists()):
        raise ValidationError('当前订单尚不能按百分位支付加购')
    plan = OrderPreciseSettlement.objects.select_related('payment__wallet').filter(order=order).first()
    if not plan:
        raise ValidationError('加购缺少原百分位主单分账')
    try:
        share = _original_provider(order, intent, plan)
        verify_plan(order, plan, list(order.providers.order_by('pk')))
        snapshot = verify_default_principal_posting(order, wallet)
        sources = verified_sources(order, snapshot, lock=lock)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    if any(item.kind != 'PREPAID' or item.refunded_amount for item in sources):
        raise ValidationError('主单原本金来源待核对')
    fee, _ = _commission_plan(intent, 0)
    if fee and _hundredths(fee) >= share.provider_income:
        raise ValidationError('原主单待结收益不足以覆盖加购全退')
    profile = EscortProfile.objects.filter(account_id=share.provider_account_id, user_id=share.provider_id).first()
    if (not profile or profile.deposit_mode != 'CASH' or profile.deposit_paid < profile.effective_deposit_required
            or not Wallet.objects.filter(account_id=share.provider_account_id, user_id=share.provider_id,
                                         is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists()
            or not Wallet.objects.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME,
                                         is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists()):
        raise ValidationError('加购陪玩押金或收款钱包待核对')


@dataclass(frozen=True)
class AddonAmounts:
    payment: OrderAddonPayment
    provider: int
    shop: int
    main_deduction: int


def first_refund_deductions(payment, amount):
    """Return the add-on and main pending deductions supported for the first refund."""
    if amount <= 0 or amount % LEGACY_COIN_UNITS:
        return None
    if amount == payment.intent.amount:
        return payment.provider_income, payment.store_income
    if amount < payment.intent.amount and amount <= payment.provider_income:
        return amount, 0
    return None


def amounts_for_order(order, plan):
    """Verify the part added to the main split, keeping the original share unchanged."""
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related(
        'intent__segment__attribution', 'buyer_transaction__wallet')[:2])
    if not payments:
        if plan.addon_settlements.exists():
            raise SettlementError('缺少已结算加购的原付款')
        return None
    if len(payments) != 1:
        raise SettlementError('当前百分位主单只能核对一笔原加购')
    payment = payments[0]
    share = _original_provider(order, payment.intent, plan)
    from .addon_payment import _verify_intent, verify_order_debit_links, verify_receipt
    try:
        _verify_intent(payment.intent, order)
        verify_receipt(payment)
        verify_order_debit_links(order, table_exists=True)
    except ValidationError as exc:
        raise SettlementError(str(exc)) from exc
    if (payment.buyer_transaction.wallet_id != plan.payment.wallet_id
            or payment.buyer_transaction.created_at < plan.payment.created_at
            or payment.inviter_id or payment.funding_required or payment.handovers.exists()):
        raise SettlementError('百分位加购原资金或履约归属待核对')
    refunds = list(payment.refund_records.select_related('proposal', 'buyer_transaction')[:2])
    if not refunds:
        return AddonAmounts(payment, _hundredths(payment.provider_income), _hundredths(payment.store_income), 0)
    refund = refunds[0]
    from .addon_refund import _execution_receipt, case_opening_records
    from .addon_refund_share_allocation import verify as verify_share_allocations
    deductions = first_refund_deductions(payment, refund.amount)
    if (len(refunds) != 1 or not deductions
            or (refund.addon_pending_deduction, refund.main_pending_deduction) != deductions
            or refund.wallet_deduction or refund.deposit_deduction or refund.rounding_surplus
            or refund.buyer_coin_units_per_coin != COIN_HUNDREDTHS
            or _hundredths(refund.main_pending_deduction) >= share.provider_income > 0
            or not _execution_receipt(refund.proposal, refund)):
        raise SettlementError('百分位加购首笔退款或原待结收益凭证待核对')
    proposal = refund.proposal
    if not proposal.case_opened_at:
        raise SettlementError('百分位加购退款缺少原售后时点')
    try:
        openings = case_opening_records(proposal.case, payment.pk, proposal.case_request_id, proposal.case_opened_at)
    except ValidationError as exc:
        raise SettlementError(str(exc)) from exc
    if (len(openings) != 1 or openings[0].get('affected_segment_ids') != [payment.intent.segment_id]
            or openings[0].get('affected_provider_account_ids') != [payment.intent.provider_id]):
        raise SettlementError('百分位加购退款的原付款售后待核对')
    try:
        verify_share_allocations(refund)
    except DjangoValidationError as exc:
        raise SettlementError('百分位加购退款的原份额待核对') from exc
    provider = payment.provider_income - refund.addon_pending_deduction
    shop = payment.store_income if refund.amount < payment.intent.amount else 0
    return AddonAmounts(payment, _hundredths(provider), _hundredths(shop), _hundredths(refund.main_pending_deduction))


def refundable(order, payment):
    if (payment.coin_units_per_coin != COIN_HUNDREDTHS or order.settled_at
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or payment.refund_records.exists()):
        return False
    plan = OrderPreciseSettlement.objects.select_related('payment__wallet').filter(order=order).first()
    if not plan:
        return False
    try:
        from .precise_settlement import verify_plan
        shares = verify_plan(order, plan, list(order.providers.order_by('pk')))
    except SettlementError:
        return False
    return bool(shares and all(not row.posted_at for row in shares.values()))


def verified_credits(order, plan, addon, shares):
    rows = list(plan.addon_settlements.select_related(
        'report', 'income_transaction__wallet', 'shop_income_transaction__wallet__user')[:2])
    if not addon or not plan.finalized_at:
        if rows:
            raise SettlementError('存在与主单结算时点不一致的加购收益')
        return set()
    from .precise_settlement import _valid_credit
    share = next(iter(shares.values()))
    if len(rows) != 1:
        raise SettlementError('百分位加购结算缺少原收益凭证')
    row = rows[0]
    if (row.payment_id != addon.payment.pk or row.segment_id != addon.payment.intent.segment_id
            or row.amount != addon.provider or row.settled_at != plan.finalized_at
            or row.report.order_id != order.pk or row.report.provider_id != share.provider_id
            or row.report.provider_account_id != share.provider_account_id):
        raise SettlementError('百分位加购收益与原履约不一致')
    credits = set()
    for amount, tx, kind in (
        (addon.provider, row.income_transaction, Transaction.TxType.INCOME),
        (addon.shop, row.shop_income_transaction, Transaction.TxType.SHOP_INCOME),
    ):
        if not amount and tx is None:
            continue
        if (not amount or not _valid_credit(tx, order_id=order.pk, amount=amount, kind=kind, units=COIN_HUNDREDTHS)
                or tx.created_at < addon.payment.buyer_transaction.created_at):
            raise SettlementError('百分位加购实际收益流水待核对')
        if (kind == Transaction.TxType.INCOME
                and (tx.wallet.account_id != share.provider_account_id or tx.wallet.user_id != share.provider_id)
                or kind == Transaction.TxType.SHOP_INCOME
                and (tx.wallet.account_id or not tx.wallet.user_id or tx.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME)):
            raise SettlementError('百分位加购入账钱包归属待核对')
        credits.add(tx.pk)
    return credits


def post_addon(order, plan, addon, report, trace_id):
    from stores.db import transaction
    from wallet.notifier import notify_wallet_update
    from .services import _credit_wallet

    share = plan.shares.get()
    income = _credit_wallet(order=order, amount=addon.provider, tx_type=Transaction.TxType.INCOME,
        remark=f'订单 {order.order_no} 加购收益', event='order.settle.addon.provider', trace_id=trace_id,
        user_id=share.provider_id, account_id=share.provider_account_id, coin_units_per_coin=COIN_HUNDREDTHS,
        log_after_commit=True)
    shop = _credit_wallet(order=order, amount=addon.shop, tx_type=Transaction.TxType.SHOP_INCOME,
        remark=f'订单 {order.order_no} 加购门店收益', event='order.settle.addon.shop', trace_id=trace_id,
        platform=True, coin_units_per_coin=COIN_HUNDREDTHS, log_after_commit=True)
    row = OrderAddonSettlement.objects.create(payment=addon.payment, segment_id=addon.payment.intent.segment_id,
        precise_settlement=plan, report=report, amount=addon.provider, income_transaction=income,
        shop_income_transaction=shop, settled_at=plan.finalized_at)
    for credit in (income, shop):
        if credit:
            transaction.on_commit(lambda wallet=credit.wallet: notify_wallet_update(wallet))
    return row
