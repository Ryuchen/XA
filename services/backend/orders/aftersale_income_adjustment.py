"""Store evidence and platform decision for an offline-verified income adjustment."""
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from console.permissions import get_account_permissions, is_console_account
from engagement.confirmation import aftersale_deadline
from stores.db import transaction
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import WalletAddressingError, get_wallet

from .models import AfterSale, AfterSaleIncomeAdjustment, Order
from .refunds import request_fingerprint


STORE_PERMISSION = 'aftersale:income_adjustment'
PLATFORM_PERMISSION = 'aftersale_income_adjustment:review'


class AdjustmentConflict(APIException):
    status_code = 409
    default_code = 'AFTERSALE_INCOME_ADJUSTMENT_CONFLICT'


class ApprovalRefused(AdjustmentConflict):
    default_code = 'AFTERSALE_ADJUSTMENT_APPROVAL_REFUSED'


class AlreadyReviewed(AdjustmentConflict):
    default_code = 'AFTERSALE_ADJUSTMENT_ALREADY_REVIEWED'


def _scope(case, key, provider_id):
    history = case.history
    if not isinstance(history, list):
        raise AdjustmentConflict('原售后记录待核对')
    openings = [row for row in history if isinstance(row, dict) and row.get('status') == 'OPEN'
                and not row.get('event') and row.get('client_request_id') == key and not row.get('resolved_at')]
    opened_at = None
    if len(openings) == 1 and isinstance(openings[0].get('created_at'), str):
        try:
            opened_at = parse_datetime(openings[0]['created_at'])
        except ValueError:
            pass
    order = case.order
    cutoff = aftersale_deadline(order)
    if (not opened_at or timezone.is_naive(opened_at) or not cutoff or not order.in_service_at
            or not order.in_service_at <= opened_at < cutoff or case.account_id != order.customer_account_id):
        raise AdjustmentConflict('原售后须有截止前的开案记录')
    if (openings[0].get('addon_payment_id') is not None
            or (case.client_request_id == key and case.addon_payment_id is not None)):
        raise AdjustmentConflict('原售后轮次仅关联加购，不能调整主单收益')
    latest = [row for row in history if isinstance(row, dict) and row.get('client_request_id') == key
              and row.get('created_at') == openings[0]['created_at'] and 'affected_provider_account_ids' in row]
    if not latest:
        raise AdjustmentConflict('原售后的陪玩范围待核对')
    scope = latest[-1]['affected_provider_account_ids']
    if scope is not None and (not isinstance(scope, list) or provider_id not in scope):
        raise ValidationError('只能针对原工单涉及的陪玩申请调账')
    return opened_at


def _original_credit(order, provider_id, income_id):
    from wallet.settlement_display import SETTLED, order_settlement_status, precise_provider_income
    from .addon_funding_models import OrderAddonSettlement
    from .precise_settlement_models import OrderPreciseSettlementShare

    if order.is_gift_snapshot:
        raise ValidationError('本入口用于原服务收益调账')
    cycles = set(order.providers.filter(provider_account_id=provider_id).values_list('provider_business_cycle', flat=True))
    cycle = next(iter(cycles)) if len(cycles) == 1 else None
    credit = Transaction.objects.select_related('wallet').filter(pk=income_id, order=order,
        wallet__account_id=provider_id, tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
        reversal_of__isnull=True, amount__gt=0, remark=f'订单收入：{order.order_no}').first()
    if (not cycle or not credit or not credit.wallet.user_id or credit.balance_before + credit.amount != credit.balance_after
            or credit.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or credit.reversals.exists() or not LegacyAccountMap.objects.filter(account_id=provider_id,
                                                                               legacy_user_id=credit.wallet.user_id).exists()):
        raise AdjustmentConflict('原陪玩实际到账凭证待核对')
    service_credits = OrderPreciseSettlementShare.objects.filter(settlement__order=order, provider_account_id=provider_id,
        provider_id=credit.wallet.user_id, provider_business_cycle=cycle, income_transaction__isnull=False)
    if (OrderAddonSettlement.objects.filter(income_transaction_id=income_id).exists()
            or (service_credits.exists() and not service_credits.filter(income_transaction_id=income_id).exists())):
        raise AdjustmentConflict('原流水不属于该陪玩在主单的服务收益')
    original = convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)
    precise = precise_provider_income(order, provider_id, credit.wallet.user_id, include_addons=False)
    if precise is None:
        valid = bool(credit.coin_units_per_coin == LEGACY_COIN_UNITS and order_settlement_status(order) == SETTLED
            and order.providers.filter(provider_account_id=provider_id,
            provider_id=credit.wallet.user_id, provider_business_cycle=cycle, settled_at__isnull=False,
            provider_income=credit.amount).exists())
    else:
        posted = precise['posted_income']
        valid = bool(precise['posted_at'] and posted is not None and
                     convert_coin_units(posted, precise['coin_units_per_coin'], COIN_HUNDREDTHS) == original)
    if not valid:
        raise AdjustmentConflict('原陪玩已入账收益无法确认')
    return credit, cycle, original


def _intent(case_id, case_key, provider_id, income_id, amount, reason, reference):
    return request_fingerprint(amount, reason, [case_id, case_key, provider_id, income_id, reference])


def verify_adjustment_transaction(row):
    if row.status != AfterSaleIncomeAdjustment.Status.APPROVED:
        return
    posted = row.adjustment
    if (not posted or posted.wallet_id != row.original_income.wallet_id or posted.order_id is not None
            or posted.tx_type != Transaction.TxType.ADJUST or posted.status != Transaction.Status.SUCCESS
            or posted.reversal_of_id or posted.reversals.exists() or posted.operator_account_id or posted.operator_id
            or not row.decided_at or not row.created_at <= posted.created_at <= row.decided_at
            or posted.remark != f'售后收益调账 #{row.pk}'
            or posted.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or posted.balance_before + posted.amount != posted.balance_after
            or convert_coin_units(posted.amount, posted.coin_units_per_coin, COIN_HUNDREDTHS) != -row.amount_hundredths):
        raise AdjustmentConflict('已审批调账的实扣流水待核对')


def serialize(row):
    verify_adjustment_transaction(row)
    return {'id': row.pk, 'case_id': row.case_id, 'order_id': row.case.order_id,
            'provider_account_id': row.provider_account_id, 'income_transaction_id': row.original_income_id,
            'amount': row.amount_hundredths, 'coin_units_per_coin': COIN_HUNDREDTHS,
            'status': row.status, 'offline_reference': row.offline_reference, 'reason': row.reason,
            'case_opened_at': row.case_opened_at, 'created_at': row.created_at,
            'decision_reason': row.decision_reason, 'decided_at': row.decided_at, 'adjustment_transaction_id': row.adjustment_id}


def _confirmed_amount(credit):
    rows = AfterSaleIncomeAdjustment.objects.filter(original_income=credit, status=AfterSaleIncomeAdjustment.Status.APPROVED)
    total = 0
    for row in rows.select_related('adjustment', 'original_income'):
        verify_adjustment_transaction(row)
        total += row.amount_hundredths
    return total


def original_service_sources(case, case_key):
    order = case.order
    names = dict(order.providers.exclude(provider_account_id=None).values_list(
        'provider_account_id', 'provider_name_snapshot'))
    candidates = order.transactions.filter(wallet__account_id__in=names, tx_type=Transaction.TxType.INCOME,
        status=Transaction.Status.SUCCESS, amount__gt=0, remark=f'订单收入：{order.order_no}').order_by('pk')
    sources = []
    for income_id, provider_id in candidates.values_list('pk', 'wallet__account_id'):
        try:
            _scope(case, case_key, provider_id)
            credit, _, original = _original_credit(order, provider_id, income_id)
            remaining = original - _confirmed_amount(credit)
        except (AdjustmentConflict, ValidationError):
            continue
        if remaining > 0:
            sources.append({'provider_account_id': provider_id, 'provider_name': names[provider_id],
                'income_transaction_id': income_id, 'amount': original, 'recoverable_amount': remaining,
                'coin_units_per_coin': COIN_HUNDREDTHS, 'posted_at': credit.created_at})
    return sources


@transaction.atomic
def submit(case, *, actor, provider_id, income_id, amount, reference, reason, key, case_key=None):
    order = Order.objects.select_for_update().get(pk=case.order_id)
    case = AfterSale.objects.select_for_update().get(pk=case.pk, order=order)
    current = ClubAccount.objects.filter(pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
        business_cycle=actor.business_cycle, is_active=True, can_login=True, license_membership_active=True).first()
    if not is_console_account(current) or STORE_PERMISSION not in get_account_permissions(current):
        raise PermissionDenied('当前账号无权从售后发起收益调账')
    saved = case.income_adjustments.filter(client_request_id=key).first()
    if case_key is None:
        case_key = saved.case_request_id if saved else case.client_request_id
    fingerprint = _intent(case.pk, case_key, provider_id, income_id, amount, reason, reference)
    if saved:
        if (saved.request_fingerprint, saved.requested_by_id, saved.requester_business_cycle) != (
                fingerprint, current.pk, current.business_cycle):
            raise AdjustmentConflict('操作编号已用于其他调账申请')
        return saved
    opened_at = _scope(case, case_key, provider_id)
    credit, cycle, original = _original_credit(order, provider_id, income_id)
    if amount > original - _confirmed_amount(credit):
        raise AdjustmentConflict('申请金额超过此笔原到账可追回金额')
    if case.income_adjustments.filter(original_income=credit, offline_reference=reference).exclude(status='REJECTED').exists():
        raise AdjustmentConflict('该线下核对凭证已有调账申请')
    return AfterSaleIncomeAdjustment.objects.create(case=case, case_opened_at=opened_at, case_request_id=case_key,
        provider_account_id=provider_id, provider_business_cycle=cycle, original_income=credit, amount_hundredths=amount,
        request_fingerprint=fingerprint, offline_reference=reference, reason=reason, requested_by=current,
        requester_business_cycle=current.business_cycle, client_request_id=key)


@transaction.atomic
def review(candidate, *, current_reviewer, decision, reason, key):
    if candidate.status == AfterSaleIncomeAdjustment.Status.PENDING:
        try:
            admit_wallet_write()
        except WalletBookWritePaused:
            candidate.refresh_from_db(fields=['status'])
            if candidate.status == AfterSaleIncomeAdjustment.Status.PENDING:
                raise
    order = Order.objects.select_for_update().get(pk=candidate.case.order_id)
    row = AfterSaleIncomeAdjustment.objects.select_for_update().get(pk=candidate.pk, case__order=order)
    actor = current_reviewer()
    target = AfterSaleIncomeAdjustment.Status.APPROVED if decision == 'APPROVE' else AfterSaleIncomeAdjustment.Status.REJECTED
    if row.status != AfterSaleIncomeAdjustment.Status.PENDING:
        verify_adjustment_transaction(row)
        if (row.platform_reviewer_id, row.decision_request_id) != (actor.pk, key):
            raise AlreadyReviewed('该申请已由另一审核操作处理，请查看审核记录')
        if (row.status, row.decision_reason) != (target, reason):
            raise AdjustmentConflict('该调账已审核，请按原内容核对')
        return row
    if AfterSaleIncomeAdjustment.objects.filter(platform_reviewer_id=actor.pk, decision_request_id=key).exists():
        raise AdjustmentConflict('操作编号已用于其他调账审批')
    if target == AfterSaleIncomeAdjustment.Status.APPROVED:
        case = AfterSale.objects.select_for_update().get(pk=row.case_id, order=order)
        fingerprint = _intent(case.pk, row.case_request_id, row.provider_account_id, row.original_income_id,
                              row.amount_hundredths, row.reason, row.offline_reference)
        if (row.request_fingerprint != fingerprint or row.case_opened_at != _scope(case, row.case_request_id, row.provider_account_id)):
            raise AdjustmentConflict('原调账申请或售后轮次待核对')
        credit, cycle, original = _original_credit(order, row.provider_account_id, row.original_income_id)
        if cycle != row.provider_business_cycle or row.amount_hundredths > original - _confirmed_amount(credit):
            raise AdjustmentConflict('原业务周期或可追回金额已变化')
        try:
            wallet = get_wallet(account_id=row.provider_account_id, user_id=credit.wallet.user_id,
                                for_update=True, create=False, bind_missing=False)
        except WalletAddressingError as exc:
            raise AdjustmentConflict('原陪玩钱包归属待核对') from exc
        if (not wallet or wallet.pk != credit.wallet_id or not wallet.is_active
                or not ClubAccount.objects.filter(pk=row.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
                                                   business_cycle=cycle).exists()):
            raise AdjustmentConflict('原陪玩钱包归属或业务周期已变化')
        try:
            amount = convert_coin_units(row.amount_hundredths, COIN_HUNDREDTHS, wallet.coin_units_per_coin)
        except ValueError as exc:
            raise AdjustmentConflict('原陪玩钱包尚不能精确登记该笔调账') from exc
        if wallet.balance < amount:
            raise ApprovalRefused('陪玩可用余额不足，调账仍待审核')
        actor = current_reviewer()
        before = wallet.balance
        wallet.balance -= amount
        wallet.save(update_fields=['balance'])
        # The linked approval carries the original order and platform UUID. The original order's ledger remains intact.
        row.adjustment = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.ADJUST,
            amount=-amount, coin_units_per_coin=wallet.coin_units_per_coin, balance_before=before,
            balance_after=wallet.balance, remark=f'售后收益调账 #{row.pk}')
        from wallet.notifier import notify_wallet_update
        transaction.on_commit(lambda: notify_wallet_update(wallet))
    row.status, row.platform_reviewer_id, row.decision_request_id = target, actor.pk, key
    row.decision_reason, row.decided_at = reason, timezone.now()
    row.save(update_fields=['status', 'platform_reviewer_id', 'decision_request_id', 'decision_reason', 'decided_at', 'adjustment'])
    verify_adjustment_transaction(row)
    return row
