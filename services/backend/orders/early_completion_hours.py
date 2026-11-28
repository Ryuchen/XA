"""Verify a booked hourly service and record both participants' actual seconds."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json

from django.conf import settings
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils.timezone import now
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from engagement.db_conflict import api_lock_conflict
from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from stores.db import transaction
from wallet.models import IdempotencyKey, SystemConfig, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .early_completion_models import EarlyCompletionHours, EarlyCompletionHoursConfirmation
from .early_completion_rounds import EarlyCompletionConflict, _assignment, _body, _participant_cycle, _visible_orders
from .models import Order, OrderOriginalShareTransfer, OrderRefund, OrderStatusLog, Reservation
from .precise_settlement import _valid_credit
from .reservation_pricing import DEFAULT_EARLY_COMPLETION_THRESHOLD_SECONDS, HOURLY_UNITS, HOUR_SECONDS, early_completion_seconds
from .settlement import SettlementError, compute_provider_income


SCOPE = 'order.early-completion.hours'
CONFIG_KEY = 'order_hourly_completion_threshold'


def threshold_rules(value=None):
    if value is None:
        return {'threshold_seconds': DEFAULT_EARLY_COMPLETION_THRESHOLD_SECONDS, 'version': 0}
    try:
        rules = json.loads(value)
    except (ValueError, TypeError):
        rules = None
    if (not isinstance(rules, dict) or set(rules) != {'threshold_seconds', 'version'}
            or type(rules['threshold_seconds']) is not int or not 0 < rules['threshold_seconds'] < HOUR_SECONDS
            or type(rules['version']) is not int or rules['version'] <= 0):
        raise SettlementError('本店小时单取整门槛待核对')
    return rules


def current_rules():
    row = SystemConfig.objects.filter(key=CONFIG_KEY).first()
    return threshold_rules(row.value if row else None)


def lock_payroll_events_for_completion(order_id):
    if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False) and (
            settings.EARLY_COMPLETION_HOURS_ENABLED or EarlyCompletionHours.objects.filter(order_id=order_id).exists()):
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()


@dataclass(frozen=True)
class Basis:
    reservation: Reservation
    assignment: object
    stint: object
    payment: Transaction
    purchased_seconds: int
    plan_id: int
    share_id: int


def _basis(order, *, agreement=None, returned=0):
    if (order.status not in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            or not order.in_service_at or order.required_provider_count != 1 or order.escort_mode != Order.EscortMode.SINGLE
            or order.price_unit_snapshot not in HOURLY_UNITS or order.is_gift_snapshot or order.source_order_id
            or order.room_required_snapshot or order.experience_kind or order.funding_terms is not None
            or order.boss_discount or order.promo_discount or order.coupon_discount
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.commission_allocation_pending or order.commission_type != 'PERCENT'
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL or order.service_clock_version is None
            or order.addon_intents.filter(payment__isnull=False).exists()
            or Order.objects.filter(source_order=order, is_gift_snapshot=False).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        raise SettlementError('当前小时单缺少可核对的原协议，或超出提前完成范围')
    reservation = Reservation.objects.filter(order=order, status=Reservation.Status.CONVERTED).first()
    if (not reservation or reservation.required_provider_count != 1 or reservation.service_id != order.service_id
            or (reservation.customer_id, reservation.customer_account_id, reservation.customer_business_cycle)
               != (order.customer_id, order.customer_account_id, order.business_cycle)
            or reservation.duration_minutes <= 0 or reservation.duration_minutes % 60
            or reservation.end_time - reservation.start_time != timedelta(minutes=reservation.duration_minutes)
            or order.unit_price_snapshot % 2
            or not 0 < order.amount == order.original_amount == order.unit_price_snapshot * (reservation.duration_minutes // 60)):
        raise SettlementError('原预约、时长或购入金额待核对')
    try:
        assignment = _assignment(order)
    except EarlyCompletionConflict as exc:
        raise SettlementError('原陪玩席位待核对') from exc
    legacy_income = compute_provider_income(order.amount, commission_rate=assignment.commission_rate)
    stints = list(order.work_stints.all()[:2])
    if (len(stints) != 1 or stints[0].account_id != assignment.provider_account_id or stints[0].incoming_id
            or stints[0].released_at or stints[0].started_at != order.in_service_at
            or (reservation.provider_id, reservation.provider_account_id, reservation.provider_business_cycle)
               != (assignment.provider_id, assignment.provider_account_id, assignment.provider_business_cycle)
            or assignment.provider_id != order.provider_id or assignment.commission_type != 'PERCENT'
            or assignment.commission_rate != order.commission_rate or assignment.provider_income != legacy_income
            or assignment.settlement_base != order.amount or order.provider_income != legacy_income
            or order.shop_income != order.amount - legacy_income):
        raise SettlementError('原陪玩席位、入队时点或分成凭证待核对')
    paid_amount = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    provider_income = compute_provider_income(paid_amount, commission_rate=assignment.commission_rate)
    plan = getattr(order, 'precise_settlement', None)
    if (not plan or plan.order_id != order.pk or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or plan.paid_amount != paid_amount or plan.shop_income != paid_amount - provider_income):
        raise SettlementError('缺少原百分位分账快照')
    original = list(plan.shares.all()[:2])
    if (len(original) != 1 or original[0].version or original[0].handoff_id or original[0].transfer_event_id
            or original[0].commission_type != 'PERCENT'
            or (original[0].assignment_id, original[0].provider_id, original[0].provider_account_id,
                original[0].provider_business_cycle, original[0].settlement_base, original[0].commission_rate,
                original[0].provider_income) != (assignment.pk, assignment.provider_id, assignment.provider_account_id,
                    assignment.provider_business_cycle, paid_amount, assignment.commission_rate, provider_income)):
        raise SettlementError('预约小时单原席位百分位分账待核对')
    payment = plan.payment
    if (not _valid_credit(payment, order_id=order.pk, amount=-paid_amount, kind=Transaction.TxType.PAY, units=COIN_HUNDREDTHS)
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or payment.created_at > order.in_service_at
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()):
        raise SettlementError('原付款金额、钱包或时间待核对')
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        if snapshot.coin_units_per_coin != COIN_HUNDREDTHS:
            raise SettlementError('原预约付款凭证单位待核对')
        sources = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise SettlementError('原预约付款来源待核对') from exc
    prefix = 0
    for row in sources:
        if row.kind != 'PREPAID' or row.refunded_amount != min(row.amount, max(0, returned - prefix)):
            raise SettlementError('原预约本金及已退来源待核对')
        prefix += row.amount
    baseline = Basis(reservation, assignment, stints[0], payment, reservation.duration_minutes * 60, plan.pk, original[0].pk)
    if agreement and (agreement.reservation_id, agreement.assignment_id, agreement.work_stint_id,
                      agreement.payment_id, agreement.purchased_seconds) != (
            reservation.pk, assignment.pk, stints[0].pk, payment.pk, baseline.purchased_seconds):
        raise SettlementError('原预约提前完成凭证待核对')
    return baseline


def _confirmation_data(row):
    if row is None:
        return None
    return {'id': row.pk, 'account_id': row.actor_id, 'business_cycle': row.business_cycle,
            'actual_seconds': row.actual_seconds, 'confirmed_at': row.confirmed_at.isoformat()}


def _latest_confirmations(agreement):
    return {party: agreement.confirmations.filter(party=party).order_by('-pk').first()
            for party in ('BOSS', 'PROVIDER')}


def _agreed_confirmations(agreement):
    confirmations = _latest_confirmations(agreement)
    boss, provider = confirmations['BOSS'], confirmations['PROVIDER']
    return confirmations if boss and provider and boss.actual_seconds == provider.actual_seconds else None


def _state(order, baseline, agreement, *, rules=None, confirmations=None):
    if agreement:
        rules = {'threshold_seconds': agreement.threshold_seconds, 'version': agreement.threshold_version}
    data = {'order_id': order.pk, 'state': 'AWAITING_CONFIRMATIONS', 'purchased_seconds': baseline.purchased_seconds,
            'threshold_seconds': rules['threshold_seconds'], 'threshold_version': rules['version'],
            'boss_confirmation': None, 'provider_confirmation': None, 'agreed_seconds': None, 'billable_seconds': None,
            'refund_amount': None, 'refund_coins': None, 'coin_units_per_coin': COIN_HUNDREDTHS}
    if not agreement:
        return data
    confirmations = confirmations if confirmations is not None else _latest_confirmations(agreement)
    durations = []
    for party, actor, cycle in (('BOSS', order.customer_account_id, order.business_cycle),
                               ('PROVIDER', baseline.assignment.provider_account_id, baseline.assignment.provider_business_cycle)):
        row = confirmations[party]
        if row and (row.actor_id != actor or row.business_cycle != cycle
                    or row.confirmed_at < baseline.stint.started_at + timedelta(seconds=row.actual_seconds)
                    or (agreement.applied_at and row.confirmed_at > agreement.applied_at)):
            raise SettlementError('实际服务时长的确认人、周期或时间待核对')
        data[f'{party.lower()}_confirmation'] = _confirmation_data(row)
        if row:
            durations.append(row.actual_seconds)
    if not durations:
        raise SettlementError('小时单确认凭证缺失')
    if len(durations) == 1:
        data['state'] = 'AWAITING_OTHER_PARTY'
    elif durations[0] != durations[1]:
        data['state'] = 'DISAGREEMENT'
    else:
        actual = durations[0]
        try:
            billable = early_completion_seconds(
                baseline.purchased_seconds, actual, threshold_seconds=agreement.threshold_seconds)
        except ValidationError as exc:
            raise SettlementError('预约小时单购买时长或取整门槛待核对') from exc
        refund_amount = -baseline.payment.amount * (baseline.purchased_seconds - billable) // baseline.purchased_seconds
        data.update(state='APPLIED' if agreement.applied_at else 'AGREED', billable_seconds=billable,
                    agreed_seconds=actual, refund_amount=refund_amount, refund_coins=refund_amount // COIN_HUNDREDTHS)
    return data


def _open_basis(order, agreement=None, *, completing=False):
    if order.settled_at or (not completing and (order.status != Order.Status.IN_SERVICE or order.completed_at)):
        raise SettlementError('仅正在履约的预约小时单可确认提前完成')
    if (order.payment_status != Order.PaymentStatus.PAID or order.refund_records.exists()
            or order.aftersales.filter(status='OPEN').exists()
            or order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
                Q(tx_type__in=[Transaction.TxType.REFUND, Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME])
                | Q(reversal_of__isnull=False)).exists()):
        raise SettlementError('本单已有资金变动或售后，须先核对')
    baseline = _basis(order, agreement=agreement)
    from .precise_settlement import verify_plan
    verify_plan(order, order.precise_settlement, [baseline.assignment])
    require_cash_deposit(baseline.assignment, lock=completing)
    return baseline


def require_cash_deposit(assignment, *, lock=False):
    from users.models import EscortProfile
    from wallet.deposit_amounts import precise_cash_deposit_ready
    profiles = EscortProfile.objects.filter(user_id=assignment.provider_id, account_id=assignment.provider_account_id)
    if lock:
        profiles = profiles.select_for_update()
    if not precise_cash_deposit_ready(profiles.first()):
        raise SettlementError('预约小时单陪玩的现金押金待核对')


def _refund_effects(baseline, data):
    rate = baseline.assignment.commission_rate
    effects = {'wallet_coin_units_per_coin': COIN_HUNDREDTHS, 'hourly_completion_version': 2 if rate else 1}
    if rate:
        retained = -baseline.payment.amount - data['refund_amount']
        provider_income = compute_provider_income(retained, commission_rate=rate)
        effects['hourly_retained_split'] = {
            'plan_id': baseline.plan_id, 'share_id': baseline.share_id, 'commission_rate': rate,
            'boss_confirmation_id': data['boss_confirmation']['id'],
            'provider_confirmation_id': data['provider_confirmation']['id'],
            'retained_amount': retained, 'provider_income': provider_income, 'shop_income': retained - provider_income,
        }
    return effects


def verify_applied(order, agreement):
    refund = agreement.refund
    returned = refund.customer_transaction.amount if refund and refund.customer_transaction_id else 0
    baseline = _basis(order, agreement=agreement, returned=returned)
    data = _state(order, baseline, agreement)
    if (data['state'] != 'APPLIED' or returned != data['refund_amount'] or not order.completed_at
            or agreement.applied_at != order.completed_at or order.status != Order.Status.COMPLETED):
        raise SettlementError('预约小时单提前完成的时长或退款凭证待核对')
    if returned:
        tx = refund.customer_transaction
        effects = _refund_effects(baseline, data)
        if (order.payment_status != Order.PaymentStatus.PARTIALLY_REFUNDED or order.refunded_at != agreement.applied_at
                or refund.order_id != order.pk or refund.recovered_amount or refund.negotiated_allocation
                or not isinstance(refund.benefit_effects, dict)
                or any(refund.benefit_effects.get(key) != value for key, value in effects.items())
                or refund.amount != convert_coin_units(returned, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                or refund.created_at != agreement.applied_at
                or (refund.operator_id, refund.operator_account_id) != (
                    baseline.assignment.provider_id, baseline.assignment.provider_account_id)
                or order.refund_records.exclude(pk=refund.pk).exists()
                or not _valid_credit(tx, order_id=order.pk, amount=returned, kind=Transaction.TxType.REFUND, units=COIN_HUNDREDTHS)
                or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)
                or tx.wallet_id != baseline.payment.wallet_id or tx.pk <= baseline.payment.pk
                or tx.created_at < refund.created_at):
            raise SettlementError('预约小时单原路退差额流水待核对')
    elif refund or order.refunded_at or order.payment_status != Order.PaymentStatus.PAID or order.refund_records.exists():
        raise SettlementError('预约小时单应无退款')
    refund_ids = [refund.customer_transaction_id] if refund else []
    if order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
            Q(tx_type=Transaction.TxType.REFUND) | Q(reversal_of__isnull=False)).exclude(pk__in=refund_ids).exists():
        raise SettlementError('预约小时单存在未核对的退款或冲正流水')
    return baseline, data


def posted_return(order):
    """Use only the applied receipt, with its original principal and cash event."""
    agreement = EarlyCompletionHours.objects.filter(order=order, applied_at__isnull=False).select_related(
        'refund__customer_transaction').first()
    return verify_applied(order, agreement) if agreement else None


def has_posted_return(order):
    return EarlyCompletionHours.objects.filter(order=order, refund__isnull=False, applied_at__isnull=False).exists()


def is_hourly_refund(refund):
    return (isinstance(refund.benefit_effects, dict) and 'hourly_completion_version' in refund.benefit_effects
            or hasattr(refund, 'hourly_completion'))


def verify_completion_receipt(order):
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if agreement and agreement.applied_at:
        verify_applied(order, agreement)
        return True
    if ((agreement and _agreed_confirmations(agreement))
            or order.refund_records.filter(benefit_effects__has_key='hourly_completion_version').exists()):
        raise SettlementError('原预约结单缺少提前完成的执行凭证')
    return False


def require_provider_completion(order):
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if agreement and _agreed_confirmations(agreement):
        from .state_machine import IllegalTransitionError
        raise IllegalTransitionError('双方已确认提前完成时长，请由本单陪玩提交结单凭证')


def verify_refund(order, refund):
    agreement = EarlyCompletionHours.objects.filter(order=order, refund=refund).first()
    if not agreement:
        raise SettlementError('原预约小时单退款缺少执行凭证')
    verify_applied(order, agreement)
    return agreement.refund.customer_transaction


def _summary(order, agreement):
    if agreement and agreement.applied_at:
        return verify_applied(order, agreement)[1]
    if agreement and order.status == Order.Status.COMPLETED:
        state = _state(order, _basis(order, agreement=agreement), agreement)
        if state['state'] == 'AGREED':
            raise SettlementError('已完成的小时单缺少双方协议的入账凭证')
        return {**state, 'state': 'CLOSED_WITHOUT_AGREEMENT'}
    baseline = _open_basis(order, agreement)
    return _state(order, baseline, agreement, rules=current_rules() if not agreement else None)


def detail_summary(order, account=None):
    if order.price_unit_snapshot not in HOURLY_UNITS:
        return None
    if account and (account.account_type, account.pk) not in (
            ('BOSS', order.customer_account_id), ('PROVIDER', order.provider_account_id)):
        return None
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if not agreement and (not settings.EARLY_COMPLETION_HOURS_ENABLED or order.status != Order.Status.IN_SERVICE):
        return None
    try:
        if account:
            _participant_cycle(order, _assignment(order), account)
        return _summary(order, agreement)
    except PermissionDenied:
        return None
    except (SettlementError, EarlyCompletionConflict, ValidationError):
        return {'state': 'REVIEW'} if agreement else None


def apply_locked(order, *, operator, actor):
    """Complete an agreed return under the transition's order and money locks."""
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if not agreement:
        return
    confirmations = _agreed_confirmations(agreement)
    if not confirmations:
        return
    baseline = _open_basis(order, agreement, completing=True)
    if agreement.applied_at or baseline.assignment.provider_account_id != actor.pk:
        raise SettlementError('提前完成只能由本单陪玩本人提交结单凭证')
    accounts = {row.pk: (row.account_type, row.business_cycle) for row in ClubAccount.objects.select_for_update()
        .filter(pk__in=[order.customer_account_id, actor.pk], is_active=True, can_login=True,
                license_membership_active=True).order_by('pk')}
    if (accounts.get(order.customer_account_id) != ('BOSS', order.business_cycle)
            or accounts.get(actor.pk) != ('PROVIDER', baseline.assignment.provider_business_cycle)
            or actor.business_cycle != baseline.assignment.provider_business_cycle):
        raise SettlementError('本单双方门店账号周期已变化，提前完成凭证待核对')
    data = _state(order, baseline, agreement, confirmations=confirmations)
    if data['state'] != 'AGREED':
        raise SettlementError('提前完成须由老板和陪玩确认同一实际时长')
    for field in ('boss_confirmation', 'provider_confirmation'):
        if datetime.fromisoformat(data[field]['confirmed_at']) > order.completed_at:
            raise SettlementError('提前完成时间早于双方确认，须先核对')
    agreement.applied_at = order.completed_at
    returned = data['refund_amount']
    if returned:
        from common.logging_utils import new_trace_id
        from engagement.default_funding_refunds import refund_default_sources
        from wallet.notifier import notify_wallet_update
        from .services import _credit_wallet
        reason = '预约小时单提前完成退差额'
        refund = OrderRefund.objects.create(order=order,
            amount=convert_coin_units(returned, COIN_HUNDREDTHS, LEGACY_COIN_UNITS),
            reason=reason, operator=operator, operator_account=actor, created_at=order.completed_at,
            benefit_effects=_refund_effects(baseline, data))
        refund_default_sources(order, refund.amount, wallet_units=COIN_HUNDREDTHS)
        credit = _credit_wallet(order=order, amount=returned, tx_type=Transaction.TxType.REFUND,
            remark=f'{reason}：{order.order_no}', event='order.refund.hourly_completion', trace_id=new_trace_id(),
            user_id=order.customer_id, account_id=order.customer_account_id,
            coin_units_per_coin=COIN_HUNDREDTHS, log_after_commit=True,
            operator=operator, operator_account=actor)
        refund.customer_transaction = credit
        refund.save(update_fields=['customer_transaction'])
        agreement.refund = refund
        order.payment_status = Order.PaymentStatus.PARTIALLY_REFUNDED
        order.refunded_at = order.completed_at
        order.save(update_fields=['payment_status', 'refunded_at'])
        transaction.on_commit(lambda: notify_wallet_update(credit.wallet), robust=True)
    agreement.save(update_fields=['applied_at', 'refund'])
    verify_applied(order, agreement)
    if returned:
        from .refunds import schedule_refund_notices
        schedule_refund_notices(order, refund.amount, partial=True)


def _replay_confirmation(order, actor, cycle, actual, receipt, fingerprint):
    body = receipt.response
    if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint or not isinstance(body, dict)
            or not isinstance(body.get('result'), dict) or body['result'].get('order_id') != order.pk
            or type(body.get('confirmation_id')) is not int):
        raise EarlyCompletionConflict('请求编号已用于其他时长确认或业务')
    result = body['result']
    row = EarlyCompletionHoursConfirmation.objects.filter(pk=body['confirmation_id'], agreement__order=order,
        actor=actor, party=actor.account_type, business_cycle=cycle, actual_seconds=actual).first()
    if not row or result.get(f'{actor.account_type.lower()}_confirmation') != _confirmation_data(row):
        raise EarlyCompletionConflict('本次提前完成的原确认凭证待核对')
    for party in ('BOSS', 'PROVIDER'):
        saved = result.get(f'{party.lower()}_confirmation')
        if saved is not None and party != actor.account_type:
            other = row.agreement.confirmations.filter(pk=saved.get('id'), party=party).first() if isinstance(saved, dict) else None
            if not other or _confirmation_data(other) != saved:
                raise EarlyCompletionConflict('对方当时的提前完成凭证待核对')
    return _body(result, status=201)


class HoursConfirmationInput(serializers.Serializer):
    actual_seconds = serializers.IntegerField(min_value=1, max_value=2147483647)
    client_request_id = serializers.CharField(max_length=64)


class EarlyCompletionHoursView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        with transaction.atomic():
            order = get_object_or_404(_visible_orders(request).select_for_update(), pk=order_id)
            assignment = _assignment(order)
            _participant_cycle(order, assignment, request.account)
            agreement = EarlyCompletionHours.objects.filter(order=order).first()
            try:
                if not agreement:
                    self._require_enabled()
                data = _summary(order, agreement)
            except SettlementError as exc:
                raise EarlyCompletionConflict(str(exc)) from exc
            return _body(data)

    @api_lock_conflict
    @transaction.atomic
    def post(self, request, order_id):
        order = get_object_or_404(_visible_orders(request).select_for_update(), pk=order_id)
        actor = request.account
        serializer = HoursConfirmationInput(data=request.data)
        if (not isinstance(request.data, dict) or set(request.data) != set(serializer.fields)
                or type(request.data['actual_seconds']) is not int):
            raise ValidationError('请提交实际服务的整数秒数及请求编号')
        serializer.is_valid(raise_exception=True)
        actual = serializer.validated_data['actual_seconds']
        key = normalize_request_id(serializer.validated_data['client_request_id'])
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        assignment = _assignment(order)
        cycle = _participant_cycle(order, assignment, actor, lock=True)
        fingerprint = sha256(f'{order.pk}:{assignment.pk}:{cycle}:{actor.account_type}:{actual}'.encode()).hexdigest()
        receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
        if receipt:
            return _replay_confirmation(order, actor, cycle, actual, receipt, fingerprint)
        agreement = EarlyCompletionHours.objects.filter(order=order).first()
        if agreement is None:
            self._require_enabled()
        try:
            baseline = _open_basis(order, agreement)
            if agreement and _state(order, baseline, agreement)['state'] == 'AGREED':
                raise SettlementError('双方已经确认同一服务时长，请查看原凭证')
            confirmed_at = now()
            if confirmed_at - baseline.stint.started_at < timedelta(seconds=actual):
                raise ValidationError('实际时长不能超过从本人入队起已过的秒数')
            if not claim_idempotency_key(account=actor, request_id=key, scope=SCOPE):
                raise SettlementError('请求编号已用于其他业务')
            if agreement is None:
                rules = current_rules()
                agreement = EarlyCompletionHours.objects.create(order=order, reservation=baseline.reservation,
                    assignment=assignment, work_stint=baseline.stint, payment=baseline.payment,
                    purchased_seconds=baseline.purchased_seconds, threshold_seconds=rules['threshold_seconds'],
                    threshold_version=rules['version'])
            confirmation = EarlyCompletionHoursConfirmation.objects.create(agreement=agreement, actor=actor, party=actor.account_type,
                business_cycle=cycle, actual_seconds=actual, confirmed_at=confirmed_at)
            data = _state(order, baseline, agreement)
        except SettlementError as exc:
            raise EarlyCompletionConflict(str(exc)) from exc
        IdempotencyKey.objects.filter(account=actor, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response={'result': data, 'confirmation_id': confirmation.pk})
        return _body(data, status=201)

    @staticmethod
    def _require_enabled():
        if not settings.EARLY_COMPLETION_HOURS_ENABLED:
            raise NotFound('预约小时单提前完成尚未开放')
