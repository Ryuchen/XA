"""Exact, single-provider add-on receipts linked to the original service split."""
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderAddonPayment, OrderAddonRefund, OrderAddonSettlement, OrderOriginalShareTransfer, OrderPointsFundingAllocation
from .precise_settlement_models import OrderPreciseSettlement
from .settlement import SettlementError


def _hundredths(amount):
    return convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


PRECISE_PRINCIPAL_SPLIT = 'precise_principal_split'


def precise_principal_split(intent):
    rate = intent.commission_snapshot.get('rate') if isinstance(intent.commission_snapshot, dict) else None
    if (intent.confirmation_coin_units_per_coin != COIN_HUNDREDTHS
            or not isinstance(intent.commission_snapshot, dict) or intent.commission_snapshot.get('type') != 'PERCENT'
            or type(rate) is not int or not 0 < rate < 100 or not intent.amount * rate % 100):
        return None
    amount = _hundredths(intent.amount)
    shop = amount * rate // 100
    return {'version': 1, 'coin_units_per_coin': COIN_HUNDREDTHS, 'provider_account_id': intent.provider_id,
            'segment_id': intent.segment_id, 'amount': amount, 'commission_rate': rate,
            'provider_income': amount - shop, 'shop_income': shop}


def original_principal_split(payment):
    order = payment.intent.order
    from .points_service_payment import uses_native_payment
    native = uses_native_payment(order) and payment.intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS
    if native:
        from .points_native_addon import original_split
        expected = original_split(order, payment.intent)
    else:
        expected = precise_principal_split(payment.intent)
    if not isinstance(payment.benefit_terms, dict):
        raise ValidationError('加购原百分位比例分账待核对')
    recorded = payment.benefit_terms.get(PRECISE_PRINCIPAL_SPLIT)
    if (recorded != expected or (expected and (any(type(value) is not int for value in recorded.values())
            or payment.inviter_id or payment.funding_required or payment.intent.gift or payment.intent.compensation
            or payment.principal != payment.intent.amount))):
        raise ValidationError('加购原百分位比例分账待核对')
    if expected and not native:
        plan = OrderPreciseSettlement.objects.filter(order=order, coin_units_per_coin=COIN_HUNDREDTHS).first()
        if not plan:
            raise ValidationError('加购缺少原百分位主单分账')
        try:
            _original_provider(order, payment.intent, plan)
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc
    return expected


def _cross_pending_lines(payment, amount, *, before):
    from .addon_payment import verify_original_payment

    order = payment.intent.order
    refunds = order.addon_refunds
    if before is not None:
        refunds = refunds.filter(Q(created_at__lt=before) | Q(buyer_transaction__created_at__lt=before))
    if refunds.exists():
        return []
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related(
        'intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk'))
    payments.sort(key=lambda row: (row.pk != payment.pk, row.pk))
    if len(payments) < 2 or any(
            not _principal_intent(row.intent) or row.coin_units_per_coin != COIN_HUNDREDTHS
            or row.intent.segment_id != payment.intent.segment_id or row.intent.provider_id != payment.intent.provider_id
            or row.handovers.exists() or (before is not None and max(row.paid_at, row.buyer_transaction.created_at) >= before)
            for row in payments):
        return []
    lines, outstanding = [], amount
    for row in payments:
        verify_original_payment(row)
        split = original_principal_split(row)
        income = split['provider_income'] if split else _hundredths(row.provider_income)
        deduction = min(outstanding, income)
        if deduction:
            lines.append([row.pk, row.intent.segment_id, deduction])
            outstanding -= deduction
        if not outstanding:
            return lines
    return []


def prior_cross_contribution(payment, *, before=None):
    """Find what this payment actually contributed to a previous raw refund."""
    from .addon_payment import verify_receipt

    refunds = payment.intent.order.addon_refunds.filter(proposal__precise_pending_plan__version=2)
    if before is not None:
        refunds = refunds.filter(Q(created_at__lt=before) | Q(buyer_transaction__created_at__lt=before))
    prior = list(refunds.select_related('payment', 'proposal', 'buyer_transaction')[:2])
    if not prior:
        return None
    if len(prior) != 1:
        raise ValidationError('原跨加购退款记录重复')
    refund = prior[0]
    if refund.payment_id == payment.pk:
        return None
    if before is not None and max(refund.created_at, refund.buyer_transaction.created_at) >= before:
        raise ValidationError('原跨加购退款时间待核对')
    verify_receipt(refund.payment)
    contribution = list(refund.earning_deductions.filter(payment=payment)[:2])
    if not contribution:
        return None
    if (len(contribution) != 1 or contribution[0].coin_units_per_coin != COIN_HUNDREDTHS
            or contribution[0].segment_id != payment.intent.segment_id):
        raise ValidationError('原跨加购待结承担待核对')
    return contribution[0]


def uses_raw_deductions(plan):
    return isinstance(plan, dict) and plan.get('version') in (2, 3)


def refund_share_income_projection(payment, deductions):
    """Project the exact balance for the refund form's legacy share fields."""
    if not _principal_intent(payment.intent):
        raise ValidationError('百分位跨加购须沿原本金和履约段核对')
    split = original_principal_split(payment)
    original = split['provider_income'] if split else _hundredths(payment.provider_income)
    used = 0
    for row in deductions.select_related('refund__proposal'):
        if (row.segment_id != payment.intent.segment_id or row.refund.order_id != payment.intent.order_id
                or row.coin_units_per_coin != COIN_HUNDREDTHS or not uses_raw_deductions(row.refund.proposal.precise_pending_plan)):
            raise ValidationError('百分位跨加购原扣减待核对')
        used += row.amount
    if used > original:
        raise ValidationError('百分位加购原待结收益不足')
    return (original - used) // (COIN_HUNDREDTHS // LEGACY_COIN_UNITS)


def precise_pending_plan(payment, amount, *, refunded_before=None, before=None, allow_cash_deposit=False):
    split = original_principal_split(payment)
    multiple = _principal_intent(payment.intent) and has_other_paid_addons(payment)
    if split is None:
        if not multiple:
            return None
        split = {'amount': _hundredths(payment.intent.amount), 'provider_income': _hundredths(payment.provider_income),
                 'provider_account_id': payment.intent.provider_id, 'segment_id': payment.intent.segment_id}
    if refunded_before is None:
        refunded_before = sum(payment.refund_records.values_list('amount', flat=True))
    raw, previously_refunded = _hundredths(amount), _hundredths(refunded_before)
    if previously_refunded < 0 or not 0 < raw <= split['amount'] - previously_refunded:
        raise ValidationError('加购待结承担金额待核对')
    contribution = prior_cross_contribution(payment, before=before) if multiple else None
    used = contribution.amount if contribution else 0
    available = max(split['provider_income'] - previously_refunded - used, 0)
    addon = min(raw, available)
    plan = {'version': 1, 'coin_units_per_coin': COIN_HUNDREDTHS, 'payment_id': payment.pk,
            'provider_account_id': split['provider_account_id'], 'segment_id': split['segment_id'],
            'amount': raw, 'refunded_before': previously_refunded, 'provider_income_before': available,
            'addon_pending_deduction': addon, 'main_pending_deduction': raw - addon}
    from .points_service_payment import uses_native_payment
    if raw > addon and uses_native_payment(payment.intent.order):
        from .points_native_addon import original_main_income

        main_before = max(original_main_income(payment.intent.order)
                          - max(previously_refunded - split['provider_income'], 0), 0)
        main = min(raw - addon, main_before)
        if raw > addon + main:
            plan.update(main_pending_deduction=main, main_income_before=main_before)
            if allow_cash_deposit:
                plan.update(version=5, wallet_or_deposit_deduction=raw - addon - main)
            else:
                plan.update(version=4, wallet_deduction=raw - addon - main)
    if contribution and addon == raw:
        plan.update(version=3, prior_cross_deduction_id=contribution.pk,
                    addon_deductions=[[payment.pk, payment.intent.segment_id, raw]])
    elif multiple and not contribution and addon < raw and not previously_refunded:
        lines = _cross_pending_lines(payment, raw, before=before)
        if lines:
            plan.update(version=2, addon_pending_deduction=raw, main_pending_deduction=0, addon_deductions=lines)
    return plan


def verify_pending_plan(proposal, *, refunded_before=None):
    recorded = proposal.precise_pending_plan
    expected = precise_pending_plan(proposal.payment, proposal.amount, refunded_before=refunded_before,
                                    before=proposal.created_at,
                                    allow_cash_deposit=isinstance(recorded, dict) and recorded.get('version') == 5)
    if recorded != expected or (expected and (
            any(type(value) is not int for key, value in recorded.items() if key != 'addon_deductions')
            or any(type(value) is not int for line in recorded.get('addon_deductions', []) for value in line))):
        raise ValidationError('原加购退款的百分位待结承担待核对')
    return expected


def _original_provider(order, intent, plan):
    shares = list(plan.shares.all()[:2])
    if (order.required_provider_count != 1 or order.service_clock_version is None or plan.vip_discount_terms is not None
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
            or ((intent.gift or intent.compensation) and intent.amount * shares[0].commission_rate % 100)):
        raise SettlementError('加购原付款、陪玩或比例抽成待核对')
    return shares[0]


def _principal_intent(intent):
    return (intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS and intent.principal == intent.amount
            and not intent.gift and not intent.compensation)


def has_other_paid_addons(payment):
    return OrderAddonPayment.objects.filter(intent__order_id=payment.intent.order_id).exclude(pk=payment.pk).exists()


def verify_multi_refund_links(order, *, cutoff=None):
    credits = Transaction.objects.filter(wallet__account_id=order.customer_account_id, wallet__user_id=order.customer_id,
        tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS, order__isnull=True,
        remark=f'订单 {order.order_no} 加购退款')
    refunds = order.addon_refunds
    if cutoff is not None:
        credits = credits.filter(created_at__lte=cutoff)
        refunds = refunds.filter(Q(created_at__lte=cutoff) | Q(buyer_transaction__created_at__lte=cutoff))
    if set(credits.values_list('pk', flat=True)) != set(refunds.values_list('buyer_transaction_id', flat=True)):
        raise ValidationError('加购实际返款与原退款凭证待核对')


def unlinked_mixed_refund_orders(start, end, *, cutoff=None):
    """Find actual credits even in periods with no linked payment or refund."""
    prefix, suffix = '订单 ', ' 加购退款'
    credits = Transaction.objects.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS,
        order__isnull=True, amount__gt=0, created_at__gte=start, created_at__lt=end,
        remark__startswith=prefix, remark__endswith=suffix).exclude(
            pk__in=OrderAddonRefund.objects.values('buyer_transaction_id'))
    if cutoff is not None:
        credits = credits.filter(created_at__lte=cutoff)
    sources = {(wallet_id, remark.removeprefix(prefix).removesuffix(suffix))
               for wallet_id, remark in credits.values_list('wallet_id', 'remark')}
    if not sources:
        return set()
    payments = OrderAddonPayment.objects.filter(
        (Q(intent__confirmation_coin_units_per_coin=COIN_HUNDREDTHS)
         & (Q(intent__gift__gt=0) | Q(intent__compensation__gt=0)))
        | Q(benefit_terms__has_key='mixed_precise_sources'),
        intent__order__order_no__in={number for _, number in sources},
        buyer_transaction__wallet_id__in={wallet_id for wallet_id, _ in sources},
        intent__order__direct_payment__isnull=True)
    return {order_id for order_id, wallet_id, number in payments.values_list(
        'intent__order_id', 'buyer_transaction__wallet_id', 'intent__order__order_no')
            if (wallet_id, number) in sources}


def verify_purchase(order, intent, wallet, *, lock):
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from users.models import EscortProfile
    from .addon_payment import _commission_plan
    from .precise_settlement import verify_plan

    if (not getattr(settings, 'ORDINARY_SERVICE_FUNDING_ENABLED', False)
            or order.status != order.Status.IN_SERVICE or order.settled_at
            or not wallet or wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or wallet.account_id != intent.buyer_id or wallet.user_id != order.customer_id
            or order.aftersales.filter(status='OPEN').exists()):
        raise ValidationError('当前订单尚不能按百分位支付加购')
    existing = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent'))
    if existing and (not _principal_intent(intent) or order.addon_refunds.exists()
            or any(not _principal_intent(row.intent) or row.intent.segment_id != intent.segment_id for row in existing)):
        raise ValidationError('继续加购须核对同一履约段的原本金付款')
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
    fee, funding = _commission_plan(intent, 0)
    if funding.additional_store_funding_units:
        raise ValidationError('加购原本金不足以覆盖陪玩收益，须先核对补资')
    split = precise_principal_split(intent)
    shop = split['shop_income'] if split else _hundredths(fee)
    if not (intent.gift or intent.compensation) and shop and shop >= share.provider_income:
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


@dataclass(frozen=True)
class AddonTotals:
    lines: tuple[AddonAmounts, ...]

    @property
    def provider(self):
        return sum(line.provider for line in self.lines)

    @property
    def shop(self):
        return sum(line.shop for line in self.lines)

    @property
    def main_deduction(self):
        return sum(line.main_deduction for line in self.lines)


def pending_refund_deductions(payment, amount, *, refunded_before=None, before=None):
    """Allocate a refund against the original provider's remaining pending income."""
    if refunded_before is None:
        refunded_before = sum(payment.refund_records.values_list('amount', flat=True))
    if not 0 < amount <= payment.intent.amount - refunded_before or amount % LEGACY_COIN_UNITS:
        return None
    from .points_service_payment import uses_native_payment
    if uses_native_payment(payment.intent.order):
        from .points_native_addon import legacy_income_projection, original_main_income

        split = original_principal_split(payment)
        if not split or refunded_before < 0:
            return None
        addon_pending = min(amount, max(payment.provider_income - refunded_before, 0))
        main_available = max(legacy_income_projection(original_main_income(payment.intent.order))
                             - max(refunded_before - payment.provider_income, 0), 0)
        return addon_pending, min(amount - addon_pending, main_available)
    if has_other_paid_addons(payment):
        if not _principal_intent(payment.intent):
            return None
        plan = precise_pending_plan(payment, amount, refunded_before=refunded_before, before=before)
        return (amount, 0) if not plan['main_pending_deduction'] else None
    if payment.intent.gift or payment.intent.compensation:
        if refunded_before < 0 or payment.funding_required:
            return None
        addon_pending = min(amount, max(payment.provider_income - refunded_before, 0))
        main_pending = amount - addon_pending
        if main_pending:
            intent = payment.intent
            plan = OrderPreciseSettlement.objects.filter(
                order_id=intent.order_id, coin_units_per_coin=COIN_HUNDREDTHS).first()
            if not plan:
                return None
            try:
                share = _original_provider(intent.order, intent, plan)
            except SettlementError:
                return None
            cumulative = _hundredths(refunded_before + amount - payment.provider_income)
            if cumulative >= share.current_income:
                return None
        return addon_pending, main_pending
    addon_pending = min(amount, max(payment.provider_income - refunded_before, 0))
    return addon_pending, amount - addon_pending


def cash_refund_terms_digest(proposal, plan):
    if not isinstance(plan, dict) or plan.get('version') != 5:
        return ''
    from stores.context import current_store
    from .points_addon_receipt_usage import digest

    return digest({'store': current_store().slug, 'proposal': proposal.pk, 'case': proposal.case_id,
                   'case_opened_at': proposal.case_opened_at.isoformat(), 'case_request_id': proposal.case_request_id,
                   'plan': plan, 'sources': proposal.source_plan, 'explanation': proposal.explanation})


def verify_cash_refund_decisions(proposal, plan):
    expected = cash_refund_terms_digest(proposal, plan)
    if any(recorded != (expected if accepted is not None else '')
           for accepted, recorded in proposal.decisions.values_list('accepted', 'cash_terms_digest')):
        raise ValidationError('百分位加购原押金承担确认凭证待核对')


def verify_precise_refund_decisions(proposal, decisions, *, before):
    intent = proposal.payment.intent
    decision_times = [row[3] for row in decisions]
    if ({row[:3] for row in decisions} != {(intent.buyer_id, 'BOSS', True),
                                          (intent.provider_id, 'PROVIDER', True)}
            or len(decision_times) != 2 or any(not at or timezone.is_naive(at)
            or not proposal.created_at <= at <= before for at in decision_times)
            or max(decision_times) != proposal.accepted_at):
        raise ValidationError('百分位加购原双方确认及时间待核对')
    verify_cash_refund_decisions(proposal, proposal.precise_pending_plan)


def verify_refund_episode(payment, refund, *, next_opened_at=None):
    from .addon_refund import case_opening_records
    from .points_service_payment import uses_native_payment

    proposal = refund.proposal
    case, opened = proposal.case, proposal.case_opened_at
    if (case.order_id != payment.intent.order_id or not opened or not proposal.case_request_id
            or not proposal.accepted_at or not opened <= proposal.created_at <= proposal.accepted_at
                <= refund.buyer_transaction.created_at <= refund.created_at):
        raise ValidationError('百分位加购退款时点或原售后待核对')
    precise_plan = proposal.precise_pending_plan
    multiple = has_other_paid_addons(payment)
    if multiple:
        order = payment.intent.order
        payments = OrderAddonPayment.objects.filter(intent__order=order)
        previous = order.addon_refunds.exclude(pk=refund.pk).filter(
            Q(proposal__case_opened_at__lt=opened) | Q(created_at__lte=refund.created_at)
            | Q(buyer_transaction__created_at__lte=refund.created_at))
        if (not precise_plan or not _principal_intent(payment.intent)
                or not order.addon_refunds.filter(pk=refund.pk, payment=payment).exists()
                or previous.filter(Q(created_at__gte=opened) | Q(buyer_transaction__created_at__gte=opened)
                                   | Q(proposal__case_opened_at__gte=opened)
                                   | ~Q(proposal__case_id=case.pk)).exists()
                or payments.filter(Q(paid_at__gt=opened) | Q(buyer_transaction__created_at__gt=opened)).exists()
                or refund.amount != refund.addon_pending_deduction or refund.main_pending_deduction
                or refund.wallet_deduction or refund.deposit_deduction or refund.rounding_surplus
                or (precise_plan.get('version') == 2 and previous.exists())
                or (order.settled_at and refund.created_at > order.settled_at)):
            raise ValidationError('各笔加购退款的原付款、售后顺序或待结承担待核对')
    if payment.intent.gift or payment.intent.compensation or precise_plan:
        from console.models import AdminAuditLog
        from .addon_refund import _wallet_execution_receipt
        decisions = list(proposal.decisions.values_list('account_id', 'role', 'accepted', 'decided_at'))
        verify_precise_refund_decisions(proposal, decisions, before=refund.buyer_transaction.created_at)
        path = f'/api/admin/orders/{refund.order_id}/addons/payments/{payment.pk}/refund-proposals/{proposal.pk}/execute/'
        audit = list(AdminAuditLog.objects.filter(resource='addon-refund', object_id=str(refund.pk),
            method='POST', path=path, status_code=200).values_list('operator_account_id', 'request_body')[:2])
        expected = {'order_id': refund.order_id, 'payment_id': payment.pk, 'proposal_id': proposal.pk,
                    'amount': refund.amount, 'buyer_transaction_id': refund.buyer_transaction_id,
                    'coin_units_per_coin': COIN_HUNDREDTHS,
                    **({'precise_pending_plan': precise_plan} if precise_plan else {})}
        if audit != [(refund.operator_id, expected)] or not _wallet_execution_receipt(proposal, refund, verify_payment=False):
            raise ValidationError('百分位加购原退款流水及操作凭证待核对')
    entries = case_opening_records(case, payment.pk, proposal.case_request_id, opened)
    if (len(entries) != 1 or entries[0].get('affected_segment_ids') != [payment.intent.segment_id]
            or entries[0].get('affected_provider_account_ids') != [payment.intent.provider_id]):
        raise ValidationError('百分位加购退款的原付款售后待核对')
    opening_index = case.history.index(entries[0])
    if multiple or uses_native_payment(payment.intent.order):
        following = next((entry for entry in case.history[opening_index + 1:] if entry.get('status') == 'OPEN'), None)
        if following:
            stamp = following.get('created_at')
            try:
                next_opened_at = parse_datetime(stamp) if isinstance(stamp, str) else None
            except ValueError:
                next_opened_at = None
            if not next_opened_at or timezone.is_naive(next_opened_at) or next_opened_at <= opened:
                raise ValidationError('各笔加购的原售后轮次顺序待核对')
            if next_opened_at <= refund.created_at:
                raise ValidationError('加购返款晚于下轮开案')
    if next_opened_at is None and case.created_at != opened:
        next_opened_at = case.created_at
    if next_opened_at is None and case.status == 'OPEN':
        return
    end_index = len(case.history)
    if next_opened_at is not None:
        following_openings = [index for index, entry in enumerate(case.history) if entry.get('status') == 'OPEN'
                              and entry.get('created_at') == next_opened_at.isoformat()]
        if len(following_openings) != 1 or following_openings[0] <= opening_index:
            raise ValidationError('百分位加购缺少下轮开案凭证')
        end_index = following_openings[0]
    closures = [entry for entry in case.history[opening_index + 1:end_index]
                if entry.get('status') == 'RESOLVED'
                and entry.get('client_request_id') == proposal.case_request_id
                and entry.get('created_at') == opened.isoformat() and entry.get('addon_payment_id') == payment.pk]
    if len(closures) != 1:
        raise ValidationError('百分位加购原售后结案待核对')
    closure = closures[0]
    try:
        resolved = parse_datetime(closure.get('resolved_at', ''))
    except (TypeError, ValueError) as exc:
        raise ValidationError('百分位加购上轮结案时间待核对') from exc
    if (not resolved or timezone.is_naive(resolved) or resolved < refund.created_at
            or not closure.get('operator_id')
            or closure.get('affected_segment_ids') != entries[0].get('affected_segment_ids')
            or closure.get('affected_provider_account_ids') != entries[0].get('affected_provider_account_ids')
            or (next_opened_at is not None and resolved >= next_opened_at)
            or (next_opened_at is None and (case.status != 'RESOLVED' or resolved != case.resolved_at
                                          or closure.get('operator_id') != case.operator_id))):
        raise ValidationError('百分位加购须核对原结案以及再次开案的顺序')


def amounts_for_order(order, plan, *, mixed_refund_cutoff=None):
    """Verify each independent payment and keep the original main share."""
    from .addon_payment import verify_order_debit_links

    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related(
        'intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk'))
    try:
        verify_order_debit_links(order, table_exists=True)
    except ValidationError as exc:
        raise SettlementError(str(exc)) from exc
    if not payments:
        if plan.addon_settlements.exists():
            raise SettlementError('缺少已结算加购的原付款')
        return None
    if len(payments) > 1:
        if (len({payment.intent.segment_id for payment in payments}) != 1
                or any(not _principal_intent(payment.intent) for payment in payments)
                or order.addon_refunds.exclude(payment_id__in={payment.pk for payment in payments}).exists()):
            raise SettlementError('多笔百分位加购须核对同一履约段的原本金付款')
        try:
            verify_multi_refund_links(order)
        except ValidationError as exc:
            raise SettlementError(str(exc)) from exc
    return AddonTotals(tuple(_payment_amounts(order, plan, payment, mixed_refund_cutoff=mixed_refund_cutoff)
                             for payment in payments))


def _payment_amounts(order, plan, payment, *, mixed_refund_cutoff=None):
    share = _original_provider(order, payment.intent, plan)
    from .addon_payment import _verify_intent, verify_receipt
    try:
        _verify_intent(payment.intent, order)
        verify_receipt(payment, mixed_refund_cutoff=mixed_refund_cutoff)
        split = original_principal_split(payment)
    except ValidationError as exc:
        raise SettlementError(str(exc)) from exc
    if (payment.buyer_transaction.wallet_id != plan.payment.wallet_id
            or payment.buyer_transaction.created_at < plan.payment.created_at
            or payment.inviter_id or payment.funding_required or payment.handovers.exists()):
        raise SettlementError('百分位加购原资金或履约归属待核对')
    original_provider = split['provider_income'] if split else _hundredths(payment.provider_income)
    original_shop = split['shop_income'] if split else _hundredths(payment.store_income)
    refunds = list(payment.refund_records.select_related('proposal', 'buyer_transaction'))
    exact = list(payment.refund_earning_deductions.filter(coin_units_per_coin=COIN_HUNDREDTHS)
                 .select_related('refund__proposal', 'refund__payment'))
    if exact:
        deduction = sum(row.amount for row in exact)
        if (deduction > original_provider or payment.refund_earning_deductions.exclude(
                     coin_units_per_coin=COIN_HUNDREDTHS).exists()
                or any(row.refund.order_id != order.pk or row.segment_id != payment.intent.segment_id
                       or not uses_raw_deductions(row.refund.proposal.precise_pending_plan) for row in exact)):
            raise SettlementError('百分位跨加购原扣减待核对')
        try:
            for row in exact:
                if row.refund.payment_id != payment.pk:
                    verify_receipt(row.refund.payment)
        except ValidationError as exc:
            raise SettlementError(str(exc)) from exc
        return AddonAmounts(payment, original_provider - deduction, original_shop, 0)
    if not refunds:
        return AddonAmounts(payment, original_provider, original_shop, 0)
    from .addon_refund import _execution_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations
    main_deduction = sum(refund.proposal.precise_pending_plan['main_pending_deduction'] if split
                         else _hundredths(refund.main_pending_deduction) for refund in refunds)
    if main_deduction >= share.provider_income > 0:
        raise SettlementError('百分位加购退款的主单待结余额待核对')
    for refund in refunds:
        if not _execution_receipt(refund.proposal, refund, verify_payment=False):
            raise SettlementError('百分位加购退款原凭证待核对')
        try:
            verify_share_allocations(refund)
        except DjangoValidationError as exc:
            raise SettlementError('百分位加购退款的原份额待核对') from exc
    addon_deduction = sum(refund.proposal.precise_pending_plan['addon_pending_deduction'] if split
                          else _hundredths(refund.addon_pending_deduction) for refund in refunds)
    provider = original_provider - addon_deduction
    shop = original_shop - main_deduction
    if payment.intent.gift or payment.intent.compensation:
        # Only principal was cash backing. Refunding gift or compensation
        # restores that liability and must not subtract cash a second time.
        sources = payment.allocations.filter(kind='PREPAID').values_list('amount', 'refunded_amount')
        shop = sum(paid - returned for paid, returned in sources) - provider
    if min(provider, shop) < 0:
        raise SettlementError('百分位加购退款后的本金分账待核对')
    return AddonAmounts(payment, provider, shop, main_deduction)


def refundable(order, payment, *, case=None):
    if (payment.coin_units_per_coin != COIN_HUNDREDTHS or order.settled_at
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or sum(payment.refund_records.values_list('amount', flat=True)) >= payment.intent.amount
            or (case and (case.addon_payment_id != payment.pk or case.status != 'OPEN'
                          or case.affected_provider_account_ids != [payment.intent.provider_id]
                          or case.affected_segment_ids != [payment.intent.segment_id]
                          or payment.refund_records.filter(proposal__case=case,
                              proposal__case_opened_at=case.created_at).exists()))):
        return False
    from .points_service_payment import uses_native_payment
    if uses_native_payment(order):
        from .points_native_addon import refundable as native_refundable
        return native_refundable(order, payment, case=case)
    if has_other_paid_addons(payment):
        cutoff = case.created_at if case else timezone.now()
        if (order.addon_refunds.filter(
                Q(created_at__gte=cutoff) | Q(buyer_transaction__created_at__gte=cutoff)).exists()
                or OrderAddonPayment.objects.filter(intent__order=order).filter(
                Q(paid_at__gt=cutoff) | Q(buyer_transaction__created_at__gt=cutoff)).exists()):
            return False
        if order.addon_refunds.filter(proposal__precise_pending_plan__version=2).exists():
            try:
                if not prior_cross_contribution(payment, before=cutoff):
                    return False
            except ValidationError:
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


def verified_credits(order, plan, addons, shares):
    rows = list(plan.addon_settlements.select_related(
        'report', 'income_transaction__wallet', 'shop_income_transaction__wallet__user'))
    if not addons or not plan.finalized_at:
        if rows:
            raise SettlementError('存在与主单结算时点不一致的加购收益')
        return set()
    share = next(iter(shares.values()))
    receipts = {row.payment_id: row for row in rows}
    if len(rows) != len(addons.lines) or set(receipts) != {line.payment.pk for line in addons.lines}:
        raise SettlementError('百分位加购结算缺少原收益凭证')
    credits = set()
    multiple = len(addons.lines) > 1
    for addon in addons.lines:
        credits.update(_verified_receipt_credits(order, plan, addon, receipts[addon.payment.pk], share,
                                                 multiple=multiple))
    return credits


def _income_remark(order, payment, kind, *, multiple):
    name = '加购收益' if kind == Transaction.TxType.INCOME else '加购门店收益'
    suffix = f'（付款 {payment.pk}）' if multiple else ''
    return f'订单 {order.order_no} {name}{suffix}'


def _verified_receipt_credits(order, plan, addon, row, share, *, multiple):
    from .precise_settlement import _valid_credit

    if (row.segment_id != addon.payment.intent.segment_id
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
                or tx.created_at < addon.payment.buyer_transaction.created_at
                or (multiple and tx.remark != _income_remark(order, addon.payment, kind, multiple=True))):
            raise SettlementError('百分位加购实际收益流水待核对')
        if (kind == Transaction.TxType.INCOME
                and (tx.wallet.account_id != share.provider_account_id or tx.wallet.user_id != share.provider_id)
                or kind == Transaction.TxType.SHOP_INCOME
                and (tx.wallet.account_id or not tx.wallet.user_id or tx.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME)):
            raise SettlementError('百分位加购入账钱包归属待核对')
        credits.add(tx.pk)
    return credits


def post_addon(order, plan, addon, report, trace_id, *, multiple):
    from stores.db import transaction
    from wallet.notifier import notify_wallet_update
    from .services import _credit_wallet

    share = plan.shares.get()
    income = _credit_wallet(order=order, amount=addon.provider, tx_type=Transaction.TxType.INCOME,
        remark=_income_remark(order, addon.payment, Transaction.TxType.INCOME, multiple=multiple),
        event='order.settle.addon.provider', trace_id=trace_id,
        user_id=share.provider_id, account_id=share.provider_account_id, coin_units_per_coin=COIN_HUNDREDTHS,
        log_after_commit=True)
    shop = _credit_wallet(order=order, amount=addon.shop, tx_type=Transaction.TxType.SHOP_INCOME,
        remark=_income_remark(order, addon.payment, Transaction.TxType.SHOP_INCOME, multiple=multiple),
        event='order.settle.addon.shop', trace_id=trace_id,
        platform=True, coin_units_per_coin=COIN_HUNDREDTHS, log_after_commit=True)
    row = OrderAddonSettlement.objects.create(payment=addon.payment, segment_id=addon.payment.intent.segment_id,
        precise_settlement=plan, report=report, amount=addon.provider, income_transaction=income,
        shop_income_transaction=shop, settled_at=plan.finalized_at)
    for credit in (income, shop):
        if credit:
            transaction.on_commit(lambda wallet=credit.wallet: notify_wallet_update(wallet))
    return row
