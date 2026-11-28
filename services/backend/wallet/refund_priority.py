"""Transaction isolation needed for a safe non-locking priority read."""
from datetime import timedelta

from django.db import DatabaseError
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction


class PendingHoldObservation(ValidationError):
    """The locked worker may be able to complete the commit evidence."""


def case_snapshot(case):
    import hashlib
    import json
    body = json.dumps(case.history, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return {'id': case.pk, 'status': case.status, 'created_at': case.created_at.isoformat(),
        'resolved_at': case.resolved_at.isoformat() if case.resolved_at else None,
        'operator_id': case.operator_id, 'scope': case.affected_provider_account_ids,
        'history_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest()}


def episode_snapshot(case, entry):
    """Keep the observed closed episode stable when the case is reopened."""
    import hashlib
    import json
    body = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return {'id': case.pk, 'episode': entry.get('created_at'),
            'entry_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest()}


def _episode_applies(entry, account_id):
    ids = entry.get('affected_provider_account_ids')
    if (not isinstance(ids, list) or not ids
            or any(type(item) is not int or item <= 0 for item in ids)):
        return True
    return not account_id or account_id in ids


def require_current_priority_read():
    connection = transaction.get_connection()
    if not connection.in_atomic_block:
        raise ValidationError('收益释放顺序须在门店事务内核对')
    if connection.vendor == 'sqlite':
        return  # Isolated functional tests; this does not prove row-lock concurrency.
    if connection.vendor != 'mysql':
        raise ValidationError('当前数据库暂无法核对收益释放顺序')
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT ISOLATION_LEVEL FROM performance_schema.events_transactions_current "
                           "WHERE THREAD_ID = (SELECT THREAD_ID FROM performance_schema.threads "
                           "WHERE PROCESSLIST_ID = CONNECTION_ID()) AND STATE = 'ACTIVE'")
            row = cursor.fetchone()
    except DatabaseError as exc:
        raise ValidationError('收益释放顺序暂无法核对，请稍后重试') from exc
    if not row or str(row[0]).upper().replace('_', '-').replace(' ', '-') != 'READ-COMMITTED':
        raise ValidationError('收益释放顺序暂无法核对，请稍后重试')


def cash_gap_service_is_first(order, share, gaps, permit_order_id, clock):
    """Rank ordinary exact service income before any one order pays the cash gap."""
    require_current_priority_read()
    first = _first_ready_cash_gap_service(share.provider_account_id, share.provider_id, share.provider_business_cycle,
                                          gaps, permit_order_id, clock, current_order=order)
    return first is None or first[2] == order.pk


def cash_gap_service_precedes(profile, available_at, clock, *, latest_available_at=None, recover=False):
    """Compare a gift's actual availability to the earliest waiting service."""
    from django.db.models import Q
    from .models import RefundDepositDeficit, RefundDepositRecoveryPermit

    owner = Q(profile=profile) | Q(account_id=profile.account_id)
    gaps = list(RefundDepositDeficit.objects.filter(owner, remaining__gt=0))
    if not gaps:
        return False
    permits = list(RefundDepositRecoveryPermit.objects.filter(owner, closed_at__isnull=True)[:2])
    if (any((gap.profile_id, gap.account_id, gap.account_business_cycle, gap.source_kind)
            != (profile.pk, profile.account_id, profile.deposit_business_cycle, 'DIRECT') for gap in gaps)
            or len(permits) > 1 or permits and
            (permits[0].profile_id, permits[0].account_id) != (profile.pk, profile.account_id)):
        raise ValidationError('退款押金缺口账号和补差许可待核对')
    first = _first_ready_cash_gap_service(profile.account_id, profile.user_id, profile.deposit_business_cycle,
                                          gaps, permits[0].order_id if permits else None, clock, recover=recover)
    return bool(first and _service_precedes_gift(first[0], first[1], available_at,
                                               latest_available_at or available_at))


def _first_ready_cash_gap_service(account_id, user_id, cycle, gaps, permit_order_id, clock, *, current_order=None,
                                  recover=False):
    from orders.aftersale_scope import applies_to
    from orders.models import Order
    from orders.precise_settlement import assignment_precedes_deposit_gap
    from orders.precise_settlement_models import OrderPreciseSettlementShare
    from orders.service_settlement import _verify_legacy_report_review
    from .models import ProviderReport

    competing_shares = OrderPreciseSettlementShare.objects.filter(
        provider_account_id=account_id, provider_id=user_id,
        provider_business_cycle=cycle, posted_at__isnull=True, version=0,
        commission_type='PERCENT', provider_income__gt=0, settlement__order__status=Order.Status.COMPLETED,
        settlement__order__payment_status=Order.PaymentStatus.PAID, settlement__order__funding_terms__isnull=True,
        settlement__order__required_provider_count=1, settlement__order__reservation__isnull=True,
    ).exclude(settlement__order_id=current_order.pk if current_order else None).exclude(
        settlement__order__addon_intents__payment__isnull=False,
    ).select_related('assignment', 'settlement__order', 'settlement__payment')
    latest_debit_id = max(gap.source_store_transaction_id for gap in gaps)
    candidates = {}
    for row in competing_shares:
        if row.settlement.order_id == permit_order_id:
            candidates[row.settlement.order_id] = True
        elif row.settlement.payment_id < latest_debit_id:
            candidates[row.settlement.order_id] = all(
                assignment_precedes_deposit_gap(row.settlement, row, gap) for gap in gaps)
    if not candidates:
        return None
    if current_order:
        candidates[current_order.pk] = True
    reports = list(ProviderReport.objects.filter(
        order_id__in=candidates, provider_account_id=account_id, provider_id=user_id,
        status=ProviderReport.Status.APPROVED,
    ).select_related('order').prefetch_related('order__aftersales'))
    if current_order and not any(report.order_id != current_order.pk for report in reports):
        return None
    ready = []
    for report in reports:
        source_order = report.order
        cases = [case for case in source_order.aftersales.all() if applies_to(case, account_id)]
        if any(case.status == 'OPEN' for case in cases):
            continue
        if (not source_order.completed_at or source_order.service_clock_version is None
                or source_order.service_aftersale_hours is None or source_order.service_freeze_hours is None
                or not report.submitted_at or not report.audited_at):
            raise ValidationError('陪玩主单收益的成熟时间待核对')
        eligible_at = _service_eligible_at(source_order, report)
        if eligible_at > clock.at:
            continue
        if not candidates[source_order.pk]:
            raise ValidationError('同一陪玩的到期主单缺少可核对的原派单凭证')
        _verify_legacy_report_review(source_order, report, clock)
        lower, upper = _service_maturity_bounds(source_order, account_id, cases, eligible_at, clock,
                                                recover=recover or current_order is not None)
        ready.append((lower, upper, source_order.pk))
    if not ready:
        return None
    first = min(ready)
    if any((first[1], first[2]) > (other[0], other[2]) for other in ready if other is not first):
        raise ValidationError('同一陪玩的主单成熟时间区间重叠，先后待核对')
    return first


def _service_eligible_at(order, report):
    return max(order.completed_at + timedelta(hours=order.service_aftersale_hours),
               report.submitted_at + timedelta(hours=order.service_freeze_hours), report.audited_at)


def _service_maturity_bounds(order, account_id, cases, eligible_at, clock, *, recover):
    if not cases:
        return eligible_at, eligible_at
    from django.utils.dateparse import parse_datetime
    from orders.grab_clock_contract import database_id
    from .income_priority_evidence import recover_pending, valid_priority_bounds
    from .models import IncomeAfterSaleClosureEvidence
    from .settlement_clocks import sample

    if transaction.get_connection().vendor != 'mysql':
        raise ValidationError('售后结案提交时间待核对')
    try:
        identity = database_id()
    except (DatabaseError, ValueError) as exc:
        raise ValidationError('售后结案时钟所属店库待核对') from exc
    lower, upper = eligible_at, eligible_at
    checked_at = clock.at
    for case in cases:
        history = case.history
        if (not isinstance(history, list) or not history or any(not isinstance(entry, dict) for entry in history)
                or not case.resolved_at or history[-1].get('status') != case.status
                or history[-1].get('created_at') != case.created_at.isoformat()
                or history[-1].get('resolved_at') != case.resolved_at.isoformat()
                or history[-1].get('operator_id') != case.operator_id
                or history[-1].get('client_request_id') != case.client_request_id
                or history[-1].get('affected_provider_account_ids') != case.affected_provider_account_ids
                or history[-1].get('affected_segment_ids') != case.affected_segment_ids
                or history[-1].get('addon_payment_id') != case.addon_payment_id):
            raise ValidationError('主单售后历史与原结案状态待核对')
        for entry in history:
            if (entry.get('status') not in ('RESOLVED', 'REFUNDED', 'PARTIALLY_REFUNDED')
                    or not _episode_applies(entry, account_id)):
                continue
            try:
                opened = parse_datetime(entry.get('created_at', ''))
                resolved = parse_datetime(entry.get('resolved_at', ''))
            except (TypeError, ValueError) as exc:
                raise ValidationError('主单售后结案时间待核对') from exc
            evidence_id = entry.get('income_priority_closure_id')
            if (not opened or not resolved or timezone.is_naive(opened) or timezone.is_naive(resolved)
                    or resolved < opened or not entry.get('operator_id') or type(evidence_id) is not int):
                raise ValidationError('主单售后缺少可核对的结案时钟')
            evidence = IncomeAfterSaleClosureEvidence.objects.filter(pk=evidence_id, case=case, case_opened_at=opened).first()
            if evidence and evidence.upper_at is None and recover:
                recover_pending([], [order.pk])
                evidence.refresh_from_db()
                checked_at = sample(fresh=True).at
            if (not evidence or not evidence.upper_at or evidence.upper_at > checked_at
                    or not valid_priority_bounds(evidence, identity=identity)):
                raise ValidationError('主单售后结案提交时间待核对')
            lower = max(lower, evidence.lower_at)
            upper = max(upper, evidence.upper_at)
    return lower, upper


def _service_precedes_gift(lower, upper, gift_lower, gift_upper):
    if upper <= gift_lower:
        return True
    if gift_upper < lower:
        return False
    raise ValidationError('主单与礼物收益的成熟先后待核对')


def gift_waiting_behind_service(order, source, first_hold_id, clock):
    from orders.aftersale_scope import applies_to
    from .models import IncomeHold, ProviderReport

    hold = IncomeHold.objects.select_related('income_transaction__order', 'wallet').get(pk=first_hold_id)
    gift_bounds = _gift_priority_bounds(hold, clock, recover=True)
    if not gift_bounds:
        return False
    report = ProviderReport.objects.filter(order=order, provider_account_id=source.wallet.account_id,
        provider_id=source.wallet.user_id, status=ProviderReport.Status.APPROVED).first()
    if not report:
        return False
    cases = [case for case in order.aftersales.all() if applies_to(case, source.wallet.account_id)]
    lower, upper = _service_maturity_bounds(order, source.wallet.account_id, cases,
                                            _service_eligible_at(order, report), clock, recover=True)
    return _service_precedes_gift(lower, upper, *gift_bounds)


def cash_gap_service_precedes_gift_hold(hold, profile, clock, *, recover=False):
    from django.db.models import Q
    from .models import RefundDepositDeficit

    owner = Q(profile=profile) | Q(account_id=profile.account_id)
    if not RefundDepositDeficit.objects.filter(owner, remaining__gt=0).exists():
        gift_hold_has_priority_evidence(hold, clock)
        return False
    try:
        bounds = _gift_priority_bounds(hold, clock, recover=recover)
    except PendingHoldObservation:
        if recover:
            raise
        return False  # Let the locked path recover the commit observation.
    return bool(bounds and cash_gap_service_precedes(profile, bounds[0], clock,
                latest_available_at=bounds[1], recover=recover))


def _gift_priority_bounds(hold, clock, *, recover):
    order = hold.income_transaction.order
    if not order or not order.is_gift_snapshot:
        return None
    if not gift_hold_has_priority_evidence(hold, clock) and not _uncontested_gift_hold(
            hold, now=clock.at, allow_resolved=True):
        raise ValidationError('待补差礼物原付款或冻结凭证待核对')
    if order.payment_status != order.PaymentStatus.PARTIALLY_REFUNDED and not order.aftersales.exists():
        return hold.release_at, hold.release_at

    from .income_priority_evidence import recover_pending
    from .settlement_clocks import sample

    identity = clock.evidence['database_identity']
    try:
        lower, upper, _ = _hold_maturity_bounds(hold, hold.release_at, clock.at, identity)
    except PendingHoldObservation:
        if not recover:
            raise
        recover_pending([hold.pk], [order.pk])
        lower, upper, _ = _hold_maturity_bounds(hold, hold.release_at, sample(fresh=True).at, identity)
    return lower, upper


def gift_hold_has_priority_evidence(hold, clock):
    from orders.gift_wallet_evidence import gift_uses_precise_wallet, precise_gift_history
    from .income import PRIORITY_GIFT_FREEZE_REMARK, _require_freeze_clock
    from .money import COIN_HUNDREDTHS

    source, freeze = hold.income_transaction, hold.freeze_transaction
    order = source.order
    precise = order and order.is_gift_snapshot and (
        source.coin_units_per_coin == COIN_HUNDREDTHS or gift_uses_precise_wallet(order))
    if precise and source.coin_units_per_coin != COIN_HUNDREDTHS:
        raise ValidationError('待补差礼物收益与订单原记账单位不符')
    if precise and order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED:
        proof = precise_gift_history(order)
        if (not proof or proof.income.pk != source.pk or hold.wallet_id != source.wallet_id
                or proof.provider_net != hold.amount - hold.recovered_amount or proof.provider_net <= 0
                or hold.released_at or hold.cancelled_at or hold.deposit_amount
                or hold.initial_deposit_debit_id or hold.initial_deposit_credit_id or hold.created_at > clock.at):
            raise ValidationError('部分退款礼物的剩余冻结凭证待核对')
        _require_freeze_clock(hold, clock)
        return True
    valid = _uncontested_gift_hold(hold, now=clock.at)
    if (not valid and precise
            and ((order.gift_aftersale_hours, order.gift_freeze_hours) == (0, 0)
                 or freeze and freeze.remark == PRIORITY_GIFT_FREEZE_REMARK or not order.aftersales.exists())):
        raise ValidationError('待补差礼物原付款或冻结凭证待核对')
    return valid


def _uncontested_gift_hold(hold, *, now, allow_resolved=False):
    """Recognize only a real, unrefunded gift with no after-sale episode.

    Gift creation holds the store money mutex before taking its payment time,
    and holds it through commit. Thus two such committed gifts can safely be
    ordered by their snapshotted deadlines, including a deferred zero clock.
    """
    from orders.models import Order
    from .income import PRIORITY_GIFT_FREEZE_REMARK
    from .models import Transaction
    from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
    from .settlement_clocks import MAX_HOURS
    source, wallet = hold.income_transaction, hold.wallet
    order = source.order
    if not order:
        return False
    if any(value is None or timezone.is_naive(value) for value in
            (now, order.completed_at, order.created_at, order.settled_at,
             hold.release_at, hold.created_at, source.created_at)):
        return False
    clocks = (order.gift_aftersale_hours, order.gift_freeze_hours)
    if (not order.is_gift_snapshot or order.status != Order.Status.COMPLETED
            or order.payment_status != Order.PaymentStatus.PAID or not order.customer_account_id
            or order.provider_id != wallet.user_id or order.provider_account_id != wallet.account_id
            or not order.completed_at or not order.created_at or order.settled_at != order.completed_at
            or order.completed_at > order.created_at or order.created_at > now
            or any(type(value) is not int or not 0 <= value <= MAX_HOURS for value in clocks)
            or hold.release_at != order.completed_at + timedelta(hours=max(clocks))
            or hold.deposit_amount or hold.recovered_amount
            or hold.created_at > now or source.wallet_id != wallet.pk or source.order_id != order.pk
            or source.tx_type != Transaction.TxType.GIFT or source.status != Transaction.Status.SUCCESS
            or source.amount != hold.amount or source.amount <= 0 or source.created_at < order.created_at
            or source.created_at > hold.created_at or source.reversal_of_id or source.reversals.exists()
            or source.balance_after != source.balance_before + source.amount
            or (not allow_resolved and order.aftersales.exists()) or order.refund_records.exists()):
        return False
    payments = list(Transaction.objects.filter(order=order, tx_type=Transaction.TxType.GIFT,
        amount__lt=0, status=Transaction.Status.SUCCESS).select_related('wallet')[:2])
    freezes = list(Transaction.objects.filter(order=order, wallet=wallet,
        tx_type=Transaction.TxType.EARNINGS_FREEZE, status=Transaction.Status.SUCCESS)[:2])
    if len(payments) != 1 or len(freezes) != 1 or hold.freeze_transaction_id != freezes[0].pk:
        return False
    payment, freeze = payments[0], freezes[0]
    if source.coin_units_per_coin == COIN_HUNDREDTHS:
        from orders.gift_wallet_evidence import precise_gift_posting
        proof = precise_gift_posting(order)
        if not proof or (proof.payment.pk, proof.income.pk) != (payment.pk, source.pk):
            return False
    elif (source.coin_units_per_coin != LEGACY_COIN_UNITS or hold.amount != order.provider_income
          or payment.amount != -order.amount):
        return False
    if any(value is None or timezone.is_naive(value) for value in (payment.created_at, freeze.created_at)):
        return False
    return bool(payment.wallet.account_id == order.customer_account_id and payment.wallet.user_id == order.customer_id
        and payment.coin_units_per_coin == source.coin_units_per_coin == freeze.coin_units_per_coin
        and payment.balance_after == payment.balance_before + payment.amount
        and not payment.reversal_of_id and not payment.reversals.exists()
        and order.created_at <= payment.created_at <= source.created_at <= hold.created_at <= freeze.created_at <= now
        and freeze.amount == -hold.amount and freeze.balance_after == freeze.balance_before + freeze.amount
        and not freeze.reversal_of_id and not freeze.reversals.exists()
        and (max(clocks) != 0 or freeze.remark == PRIORITY_GIFT_FREEZE_REMARK))


def _hold_maturity_bounds(hold, ready_at, now, identity):
    from django.utils.dateparse import parse_datetime
    from .income_priority_evidence import valid_priority_bounds
    from .models import IncomeAfterSaleClosureEvidence
    from .settlement_clocks import valid_evidence

    def can_observe(evidence):
        raw = evidence.clock_evidence
        lower = raw.get('lower') if isinstance(raw, dict) else None
        return (evidence.upper_at is None and valid_evidence(lower, evidence.lower_at)
                and lower['database_identity'] == identity and evidence.lower_at <= now)

    opening = IncomeAfterSaleClosureEvidence.objects.filter(hold=hold).first()
    if opening and can_observe(opening):
        raise PendingHoldObservation('收益入账提交时间待核对')
    if (not opening or not opening.upper_at or opening.upper_at > now or not identity
            or not valid_priority_bounds(opening, identity=identity)):
        raise ValidationError('收益入账提交时间待核对')

    events = [opening]
    order = hold.income_transaction.order
    for case in order.aftersales.all():
        history = case.history
        if (not isinstance(history, list) or not history or any(not isinstance(entry, dict) for entry in history)
                or history[-1].get('status') != case.status
                or history[-1].get('created_at') != case.created_at.isoformat()
                or history[-1].get('resolved_at') != (case.resolved_at.isoformat() if case.resolved_at else None)
                or history[-1].get('operator_id') != case.operator_id
                or history[-1].get('client_request_id') != case.client_request_id
                or history[-1].get('affected_provider_account_ids') != case.affected_provider_account_ids
                or history[-1].get('affected_segment_ids') != case.affected_segment_ids
                or history[-1].get('addon_payment_id') != case.addon_payment_id):
            raise ValidationError('多笔可释放收益的售后历史待核对')
        for entry in history:
            if (entry.get('status') not in ('RESOLVED', 'REFUNDED', 'PARTIALLY_REFUNDED')
                    or not order.is_gift_snapshot and not _episode_applies(entry, hold.wallet.account_id)):
                continue
            try:
                opened = parse_datetime(entry.get('created_at', ''))
                resolved = parse_datetime(entry.get('resolved_at', ''))
            except (TypeError, ValueError) as exc:
                raise ValidationError('售后结案时间待核对') from exc
            if (not opened or not resolved or timezone.is_naive(opened) or timezone.is_naive(resolved)
                    or resolved < opened or not entry.get('operator_id')):
                raise ValidationError('售后结案时间待核对')
            evidence_id = entry.get('income_priority_closure_id')
            evidence = (IncomeAfterSaleClosureEvidence.objects.filter(
                pk=evidence_id, case=case, case_opened_at=opened).first() if type(evidence_id) is int else None)
            if not evidence or not evidence.upper_at or evidence.upper_at > now or not valid_priority_bounds(
                    evidence, identity=identity):
                observed = opening.observed_cases
                if (isinstance(observed, list) and (episode_snapshot(case, entry) in observed
                        or (entry is history[-1] and case.status != 'OPEN' and case_snapshot(case) in observed))):
                    evidence = opening
                elif evidence and can_observe(evidence):
                    raise PendingHoldObservation('售后结案提交时间待核对')
                else:
                    raise ValidationError('售后结案提交时间待核对')
            events.append(evidence)
    latest_lower = max(event.lower_at for event in events)
    latest_upper = max(event.upper_at for event in events)
    # Evidence writers hold the store money mutex, so event IDs provide
    # their commit order when the configured deadline has already passed.
    serial = max(event.pk for event in events) if ready_at <= latest_lower else None
    return max(ready_at, latest_lower), max(ready_at, latest_upper), serial


def earliest_safe_hold(now, wallet_id, *, recover=False):
    """Return a provable earliest due hold, or a reason to leave this wallet pending."""
    from .income import _due_income_candidates
    from .models import IncomeHold
    # Examine all eligible holds: an earlier raw deadline may have remained
    # in after-sale while a later deadline became eligible first.
    count = IncomeHold.objects.filter(wallet_id=wallet_id, released_at__isnull=True,
        cancelled_at__isnull=True, release_at__lte=now).count()
    candidates = _due_income_candidates(now, count, wallet_id=wallet_id)
    if len(candidates) < 2:
        return (candidates[0] if candidates else None), ''
    holds = {row.pk: row for row in IncomeHold.objects.filter(pk__in=[item[0] for item in candidates])
        .select_related('wallet', 'income_transaction__order')}
    if len(holds) != len(candidates):
        return None, '多笔可释放收益的先后依据待核对'
    # Their payment times are serialized by the store money mutex through commit.
    simple_gifts = {hold.pk for hold in holds.values() if _uncontested_gift_hold(hold, now=now)}
    if len(simple_gifts) == len(candidates):
        return min(candidates, key=lambda item: (holds[item[0]].release_at, item[0])), ''
    from .settlement_clocks import require_clock, sample

    observed_at = now
    if recover:
        from .income_priority_evidence import recover_pending
        recover_pending(list(holds), [hold.income_transaction.order_id for hold in holds.values()
                                      if hold.income_transaction.order_id])
        observed_at = sample(fresh=True).at
    from orders.grab_clock_contract import database_id
    from .income_priority_evidence import initial_deposit_verified
    from .models import Transaction
    try:
        identity = database_id() if transaction.get_connection().vendor == 'mysql' else None
    except (DatabaseError, ValueError) as exc:
        raise ValidationError('收益资格时钟暂无法核对') from exc
    candidates_with_bounds = []
    for item in candidates:
        hold = holds[item[0]]
        if hold.pk in simple_gifts:
            candidates_with_bounds.append((hold.release_at, hold.release_at, None, item))
            continue
        source, order = hold.income_transaction, hold.income_transaction.order
        if (not order or not hold.wallet.account_id or source.wallet_id != wallet_id
                or source.status != Transaction.Status.SUCCESS or source.amount <= 0
                or source.tx_type not in (Transaction.TxType.GIFT, Transaction.TxType.INCOME)
                or source.reversal_of_id
                or not initial_deposit_verified(hold) or hold.recovered_amount > hold.amount
                or source.order_id != order.pk
                or timezone.is_naive(hold.release_at) or timezone.is_naive(hold.created_at)):
            return None, '多笔可释放收益的先后依据待核对'
        if order.is_gift_snapshot and order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED:
            if not gift_hold_has_priority_evidence(hold, require_clock(now, scoped_datetime=True)):
                return None, '部分退款礼物的剩余冻结凭证待核对'
        elif source.reversals.exists():
            return None, '多笔可释放收益的先后依据待核对'
        elif order.is_gift_snapshot and not _uncontested_gift_hold(hold, now=now, allow_resolved=True):
            return None, '待补差礼物原付款或冻结凭证待核对'
        ready_at = hold.release_at
        if not order.is_gift_snapshot and order.service_clock_version is None:
            from engagement.confirmation import aftersale_deadline
            deadline = aftersale_deadline(order)
            if deadline is None or timezone.is_naive(deadline):
                return None, '服务售后截止时间待核对'
            ready_at = max(ready_at, deadline)
        try:
            lower, upper, serial = _hold_maturity_bounds(hold, ready_at, observed_at, identity)
        except PendingHoldObservation:
            raise
        except ValidationError as exc:
            return None, str(exc.detail[0])
        candidates_with_bounds.append((lower, upper, serial, item))
    possible = []
    for current in candidates_with_bounds:
        if not any(other is not current and (
                other[1] < current[0] or (other[2] is not None and current[2] is not None
                                           and other[2] < current[2])
                or (other[0] == other[1] == current[0] == current[1] and other[3][0] < current[3][0]))
                   for other in candidates_with_bounds):
            possible.append(current)
    if len(possible) != 1:
        return None, '收益到期与售后结案提交时间交叉，待核对'
    return possible[0][3], ''
