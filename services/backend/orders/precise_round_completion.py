"""Apply and reconcile agreed early completion of an original round purchase."""
from dataclasses import dataclass

from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from club_accounts.models import ClubAccount
from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from stores.db import transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .early_completion_rounds import EarlyCompletionConflict, _assignment, _state
from .models import Order, OrderOriginalShareTransfer, OrderRefund, OrderStatusLog
from .precise_settlement import _valid_credit
from .settlement import SettlementError, compute_provider_income


RECEIPT = 'rounds_completion'


@dataclass(frozen=True)
class Basis:
    assignment: object
    payment: Transaction
    plan_id: int
    share_id: int
    stint_id: int


def basis(order, *, returned=0):
    legacy_income = compute_provider_income(order.amount, commission_rate=order.commission_rate)
    if (order.price_unit_snapshot != '局' or order.required_provider_count != 1
            or order.escort_mode != Order.EscortMode.SINGLE or not order.in_service_at
            or not 0 < order.amount == order.original_amount == order.unit_price_snapshot * order.game_rounds
            or order.status not in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            or order.commission_type != 'PERCENT' or not 0 <= order.commission_rate <= 100
            or order.provider_income != legacy_income or order.shop_income != order.amount - legacy_income
            or order.commission_allocation_pending
            or order.boss_discount or order.promo_discount or order.coupon_discount or order.funding_terms is not None
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.room_required_snapshot or order.experience_kind or order.is_gift_snapshot or order.source_order_id
            or hasattr(order, 'reservation') or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or order.service_clock_version is None or order.addon_intents.filter(payment__isnull=False).exists()
            or Order.objects.filter(source_order=order, is_gift_snapshot=False).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        raise SettlementError('当前只支持原价纯本金按比例抽成的单陪局单提前完成')
    try:
        assignment = _assignment(order)
    except EarlyCompletionConflict as exc:
        raise SettlementError('原局单陪玩席位待核对') from exc
    stints = list(order.work_stints.all()[:2])
    if (len(stints) != 1 or stints[0].account_id != assignment.provider_account_id or stints[0].incoming_id
            or stints[0].released_at or stints[0].started_at != order.in_service_at
            or assignment.provider_id != order.provider_id or assignment.commission_type != 'PERCENT'
            or assignment.commission_rate != order.commission_rate or assignment.settlement_base != order.amount
            or assignment.provider_income != legacy_income):
        raise SettlementError('原局单席位、工时及分账待核对')
    amount = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    income = compute_provider_income(amount, commission_rate=assignment.commission_rate)
    plan = getattr(order, 'precise_settlement', None)
    if (not plan or plan.coin_units_per_coin != COIN_HUNDREDTHS or plan.paid_amount != amount
            or plan.shop_income != amount - income or plan.vip_discount_terms is not None):
        raise SettlementError('原局单百分位分账待核对')
    shares = list(plan.shares.all()[:2])
    if (len(shares) != 1 or shares[0].version or shares[0].handoff_id or shares[0].transfer_event_id
            or shares[0].commission_type != 'PERCENT' or shares[0].commission_rate != assignment.commission_rate
            or shares[0].commission_fixed
            or shares[0].assignment_id != assignment.pk or shares[0].provider_id != assignment.provider_id
            or shares[0].provider_account_id != assignment.provider_account_id
            or shares[0].provider_business_cycle != assignment.provider_business_cycle
            or shares[0].settlement_base != amount or shares[0].provider_income != income):
        raise SettlementError('原局单百分位席位收益待核对')
    payment = plan.payment
    if (not _valid_credit(payment, order_id=order.pk, amount=-amount, kind=Transaction.TxType.PAY, units=COIN_HUNDREDTHS)
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or payment.created_at > order.in_service_at
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()):
        raise SettlementError('局单原付款、时点或原钱包待核对')
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        sources = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise SettlementError('局单原本金来源待核对') from exc
    if snapshot.coin_units_per_coin != COIN_HUNDREDTHS:
        raise SettlementError('局单原本金单位待核对')
    outstanding = returned
    for row in sources:
        expected = min(outstanding, row.amount)
        if row.kind != 'PREPAID' or row.refunded_amount != expected:
            raise SettlementError('局单原本金退款批次待核对')
        outstanding -= expected
    if outstanding:
        raise SettlementError('局单所退原本金不足')
    return Basis(assignment, payment, plan.pk, shares[0].pk, stints[0].pk)


def _agreed_terms(order, original):
    try:
        state = _state(order, original.assignment)
    except EarlyCompletionConflict as exc:
        raise SettlementError('局单原确认凭证待核对') from exc
    completed = state['agreed_rounds']
    if state['state'] != 'AGREED' or not isinstance(completed, int) or not 0 <= completed < order.game_rounds:
        raise SettlementError('提前完成须核对双方确认的已完成局数')
    confirmations = {row.pk: row for row in order.early_rounds_confirmations.filter(pk__in=[
        state['boss_confirmation']['id'], state['provider_confirmation']['id'],
    ])}
    if (len(confirmations) != 2 or not order.completed_at or any(
            not order.in_service_at <= row.confirmed_at <= order.completed_at for row in confirmations.values())):
        raise SettlementError('提前完成的局数及确认时间待核对')
    returned = convert_coin_units(order.unit_price_snapshot * (order.game_rounds - completed),
                                  LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    terms = {'version': 1, 'payment_id': original.payment.pk, 'assignment_id': original.assignment.pk,
        'work_stint_id': original.stint_id, 'plan_id': original.plan_id, 'share_id': original.share_id,
        'purchased_rounds': order.game_rounds, 'completed_rounds': completed,
        'boss_confirmation_id': state['boss_confirmation']['id'], 'provider_confirmation_id': state['provider_confirmation']['id']}
    rate = original.assignment.commission_rate
    if rate:
        retained = -original.payment.amount - returned
        provider = compute_provider_income(retained, commission_rate=rate)
        terms.update(version=2, commission_rate=rate, retained_coin_hundredths=retained,
                     provider_coin_hundredths=provider, shop_coin_hundredths=retained - provider)
    return state, returned, terms


def verify_refund(order, refund):
    tx = refund.customer_transaction
    returned = tx.amount if tx else 0
    original = basis(order, returned=returned)
    state, expected, terms = _agreed_terms(order, original)
    payment_status = (Order.PaymentStatus.REFUNDED if expected == -original.payment.amount
                      else Order.PaymentStatus.PARTIALLY_REFUNDED)
    if (returned <= 0 or returned != expected or refund.amount != convert_coin_units(expected, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
            or refund.benefit_effects != {RECEIPT: terms, 'wallet_coin_units_per_coin': COIN_HUNDREDTHS}
            or refund.order_id != order.pk or refund.recovered_amount or refund.negotiated_allocation
            or order.status != Order.Status.COMPLETED or order.payment_status != payment_status
            or refund.created_at != order.completed_at or order.refunded_at != order.completed_at
            or order.refund_records.exclude(pk=refund.pk).exists()
            or not _valid_credit(tx, order_id=order.pk, amount=returned, kind=Transaction.TxType.REFUND, units=COIN_HUNDREDTHS)
            or tx.wallet_id != original.payment.wallet_id or tx.pk <= original.payment.pk or tx.created_at < refund.created_at
            or (refund.operator_id, refund.operator_account_id) != (original.assignment.provider_id, original.assignment.provider_account_id)
            or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)
            or order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
                Q(tx_type=Transaction.TxType.REFUND) | Q(reversal_of__isnull=False)).exclude(pk=tx.pk).exists()):
        raise SettlementError('原局单提前完成及实际退差流水待核对')
    return original, {**state, 'state': 'APPLIED', 'refund_id': refund.pk, 'refund_amount': returned,
                      'refund_coins': returned // COIN_HUNDREDTHS, 'coin_units_per_coin': COIN_HUNDREDTHS}


def posted_return(order):
    refund = order.refund_records.filter(benefit_effects__has_key=RECEIPT).select_related('customer_transaction').first()
    return verify_refund(order, refund) if refund else None


def agreed_precise_rounds(order):
    if not order.early_rounds_confirmations.exists():
        return False
    if not (getattr(order, 'precise_settlement', None) or order.transactions.filter(
            tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS).exists()):
        return False
    return _state(order, _assignment(order))['state'] == 'AGREED'


def apply_locked(order, *, operator, actor):
    if not agreed_precise_rounds(order):
        return
    if not settings.EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED:
        raise SettlementError('局单提前完成当前暂停，请核对原确认')
    original = basis(order)
    _, returned, terms = _agreed_terms(order, original)
    from .early_completion_hours import require_cash_deposit
    require_cash_deposit(original.assignment, lock=True)
    current = {row.pk: (row.account_type, row.business_cycle) for row in ClubAccount.objects.select_for_update()
        .filter(pk__in=[order.customer_account_id, actor.pk], is_active=True, can_login=True,
                license_membership_active=True).order_by('pk')}
    if (order.payment_status != Order.PaymentStatus.PAID or order.refund_records.exists()
            or order.aftersales.filter(status='OPEN').exists()
            or order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
                Q(tx_type__in=(Transaction.TxType.REFUND, Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME))
                | Q(reversal_of__isnull=False)).exists()
            or actor.pk != original.assignment.provider_account_id
            or current.get(actor.pk) != ('PROVIDER', original.assignment.provider_business_cycle)
            or current.get(order.customer_account_id) != ('BOSS', order.business_cycle)):
        raise SettlementError('局单双方原周期或结单退款状态待核对')
    from common.logging_utils import new_trace_id
    from engagement.default_funding_refunds import refund_default_sources
    from wallet.notifier import notify_wallet_update
    from .refunds import schedule_refund_notices
    from .services import _credit_wallet

    reason = '局单提前完成退差额'
    refund = OrderRefund.objects.create(order=order, amount=convert_coin_units(returned, COIN_HUNDREDTHS, LEGACY_COIN_UNITS),
        reason=reason, operator=operator, operator_account=actor, created_at=order.completed_at,
        benefit_effects={RECEIPT: terms, 'wallet_coin_units_per_coin': COIN_HUNDREDTHS})
    refund_default_sources(order, refund.amount, wallet_units=COIN_HUNDREDTHS)
    credit = _credit_wallet(order=order, amount=returned, tx_type=Transaction.TxType.REFUND,
        remark=f'{reason}：{order.order_no}', event='order.refund.round_completion', trace_id=new_trace_id(),
        user_id=order.customer_id, account_id=order.customer_account_id, coin_units_per_coin=COIN_HUNDREDTHS,
        log_after_commit=True, operator=operator, operator_account=actor)
    refund.customer_transaction = credit
    refund.save(update_fields=['customer_transaction'])
    partial = returned < -original.payment.amount
    order.payment_status = Order.PaymentStatus.PARTIALLY_REFUNDED if partial else Order.PaymentStatus.REFUNDED
    order.refunded_at = order.completed_at
    order.save(update_fields=['payment_status', 'refunded_at'])
    verify_refund(order, refund)
    transaction.on_commit(lambda: notify_wallet_update(credit.wallet), robust=True)
    schedule_refund_notices(order, refund.amount, partial=partial)
