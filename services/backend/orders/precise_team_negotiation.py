"""Payment-time seats for a scoped refund on a native two-person order."""
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import OrderPlatformSubsidy, OrderPrestartHandoff, OrderStatusLog, OrderWorkStint
from .precise_settlement import _ordinary_service, verify_plan
from .settlement import SettlementError, compute_provider_income


def basis_for(order, plan, assignments, scope, *, refund, requested, lock):
    if (not _ordinary_service(order) or order.funding_terms is not None or not order.requires_boss_selection
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or not order.in_service_at or not order.business_cycle or len(scope) != 1 or len(assignments) != 2
            or not 0 < requested < order.amount or not plan or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or plan.discount_terms or plan.vip_discount_terms or plan.finalized_handoff_id
            or plan.finalized_at or plan.shop_transaction_id
            or hasattr(order, 'reservation') or order.room_required_snapshot
            or order.source_order_id or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or not order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN,
                operator_account_id=order.customer_account_id, from_status=order.Status.PENDING,
                to_status=order.Status.GRABBED, reason='老板指定陪玩').exists()):
        raise ValidationError('当前双陪百分位订单的原指定席位或资金待核对')
    if not refund:
        if (order.status != order.Status.IN_SERVICE or order.settled_at or order.consumption_confirmed_at
                or any(row.settled_at for row in assignments)):
            raise ValidationError('双陪首次部分退款须核对未结算的原席位')
        try:
            verify_plan(order, plan, assignments)
        except SettlementError as exc:
            raise ValidationError('双陪原百分位分账待核对') from exc
    payment = plan.payment
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if (plan.paid_amount != paid or payment.pk is None or payment.created_at > order.in_service_at
            or (payment.wallet.account_id, payment.wallet.user_id, payment.wallet.coin_units_per_coin)
                != (order.customer_account_id, order.customer_id, COIN_HUNDREDTHS)):
        raise ValidationError('双陪原付款及钱包待核对')
    snapshot = verify_default_principal_posting(order, payment.wallet)
    sources = verified_sources(order, snapshot, lock=lock)
    returned = convert_coin_units(requested, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    remaining = returned if refund else 0
    if snapshot.coin_units_per_coin != COIN_HUNDREDTHS or not sources:
        raise ValidationError('双陪原本金来源待核对')
    for source in sources:
        expected = min(source.amount, remaining)
        if source.kind != 'PREPAID' or source.refunded_amount != expected:
            raise ValidationError('双陪退款原本金回款待核对')
        remaining -= expected
    if remaining:
        raise ValidationError('双陪退款超过原本金')

    shares = list(plan.shares.order_by('assignment_id'))
    work = list(OrderWorkStint.objects.filter(order=order).order_by('account_id'))
    if (len(shares) != 2 or len(work) != 2 or {w.account_id for w in work} != {r.provider_account_id for r in assignments}
            or any(not w.started_at or w.started_at < payment.created_at or w.incoming_id for w in work)
            or max(w.started_at for w in work) > order.in_service_at
            or not refund and any(w.completed_at or w.released_at for w in work)):
        raise ValidationError('双陪原履约或分账席位待核对')
    started = {w.account_id: w.started_at.isoformat() for w in work}
    seats = []
    for assignment, share in zip(assignments, shares, strict=True):
        base = convert_coin_units(assignment.settlement_base, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        if (share.assignment_id != assignment.pk or share.posted_at or share.income_transaction_id
                or share.version != 0 or share.handoff_id or share.transfer_event_id
                or assignment.commission_type != 'PERCENT' or share.commission_type != 'PERCENT'
                or assignment.commission_fixed or share.commission_fixed or share.fixed_rule
                or not 0 <= share.commission_rate < 100 or share.commission_rate != assignment.commission_rate
                or not assignment.provider_business_cycle or not assignment.provider_account_id or not assignment.provider_id
                or (share.provider_account_id, share.provider_id, share.provider_business_cycle)
                   != (assignment.provider_account_id, assignment.provider_id, assignment.provider_business_cycle)
                or share.settlement_base != base or base * 2 != paid
                or assignment.provider_income != compute_provider_income(assignment.settlement_base, 'PERCENT',
                                                                        share.commission_rate, 0)
                or share.provider_income != compute_provider_income(base, 'PERCENT', share.commission_rate, 0)):
            raise ValidationError('双陪原陪玩及比例抽成凭证待核对')
        seats.append({'assignment_id': assignment.pk, 'share_id': share.pk, 'account_id': share.provider_account_id,
                      'user_id': share.provider_id, 'cycle': share.provider_business_cycle, 'base': base,
                      'income': share.provider_income, 'rate': share.commission_rate,
                      'started_at': started[share.provider_account_id]})
    affected = next((seat for seat in seats if seat['account_id'] == scope[0]), None)
    if (not affected or returned > affected['income'] or len({seat['account_id'] for seat in seats}) != 2
            or len({seat['user_id'] for seat in seats}) != 2
            or paid != plan.shop_income + sum(seat['income'] for seat in seats)
            or not refund and (order.provider_account_id, order.provider_id) not in {
                (seat['account_id'], seat['user_id']) for seat in seats}):
        raise ValidationError('双陪退款须由所选席位的原待结收益全额承担')
    return {'coin_units_per_coin': COIN_HUNDREDTHS, 'plan_id': plan.pk, 'share_id': affected['share_id'],
            'scope': scope[0], 'payment_id': payment.pk, 'wallet_id': payment.wallet_id,
            'started_at': order.in_service_at.isoformat(), 'snapshot_id': snapshot.pk,
            'sources': [[s.pk, s.allocation_id, s.allocation.lot_id, s.amount] for s in sources],
            'team': {'version': 1, 'seats': seats, 'customer_business_cycle': order.business_cycle,
                     'provider_business_cycle': affected['cycle']},
            'partial_refund': {'commission_rate': affected['rate'], 'provider_income': affected['income'],
                'shop_income': plan.shop_income, 'retained_income': affected['income'] - returned,
                'refund_hundredths': returned}}


def original_income(basis, assignment):
    team = (basis or {}).get('team')
    if not team:
        return assignment.provider_income
    for seat in team['seats']:
        if seat['assignment_id'] == assignment.pk:
            return seat['income']
    raise SettlementError('百分位双陪缺少原收益席位')


def verify_termination(order, execution, basis):
    assignments = {row.pk: row for row in order.providers.all()}
    stints = {row.account_id: row for row in OrderWorkStint.objects.filter(order=order)}
    seats = basis['team']['seats']
    affected, remaining = sorted(seats, key=lambda seat: seat['account_id'] != basis['scope'])
    first = stints.get(affected['account_id'])
    second = stints.get(remaining['account_id'])
    if (execution.completed_by_negotiation or execution.refund.benefit_effects.get('preexisting_completion_at') is not None
            or set(assignments) != {seat['assignment_id'] for seat in seats} or len(stints) != 2 or not first or not second
            or order.provider_account_id != remaining['account_id'] or order.provider_id != remaining['user_id']
            or first.released_at != execution.accepted_at or first.completed_at or second.released_at
            or first.started_at.isoformat() != affected['started_at'] or second.started_at.isoformat() != remaining['started_at']
            or assignments[affected['assignment_id']].released_at != execution.accepted_at
            or assignments[remaining['assignment_id']].released_at):
        raise ValidationError('双陪协商的原终止席位或保留履约待核对')
    if order.status == order.Status.IN_SERVICE and not order.completed_at and not second.completed_at:
        return
    if (order.status != order.Status.COMPLETED or not order.completed_at or not second.completed_at
            or not execution.termination_processed_at <= second.completed_at <= order.completed_at
            or not order.status_logs.filter(action=OrderStatusLog.Action.COMPLETE, from_status=order.Status.IN_SERVICE,
                to_status=order.Status.COMPLETED, operator_account_id=remaining['account_id'],
                created_at__gte=second.completed_at).exists()):
        raise ValidationError('双陪协商后保留席位的自然完工待核对')


def verified_posted_ids(order, execution, share):
    from wallet.models import ProviderReport
    from .negotiation_settlement import _verify_settled_assignment

    evidence = execution.unaffected_report_evidence
    if not isinstance(evidence, dict):
        raise ValidationError('双陪未受影响席位的报单待核对')
    expected_evidence = set()
    ids = set()
    for row in order.providers.all():
        affected = row.pk == share.assignment_id
        if not row.settled_at:
            if execution.finalized_at or (affected and (share.settled_at or share.income_transaction_id or share.settled_report_id)):
                raise ValidationError('双陪受影响席位的到账状态待核对')
            continue
        if (not order.completed_at or not execution.termination_processed_at
                or row.settled_at < execution.termination_processed_at
                or execution.finalized_at and row.settled_at > execution.finalized_at):
            raise ValidationError('双陪收益的结算时点待核对')
        report = ProviderReport.objects.filter(order=order, provider_id=row.provider_id,
                                               provider_account_id=row.provider_account_id).first()
        try:
            _verify_settled_assignment(order, execution, row, share if affected else None, report)
        except (SettlementError, ValueError) as exc:
            raise ValidationError('双陪收益的入账或原报单待核对') from exc
        if affected:
            income_id = share.income_transaction_id
        else:
            expected_evidence.add(str(row.pk))
            income_id = evidence[str(row.pk)]['income_transaction_id']
        if income_id:
            ids.add(income_id)
    if set(evidence) != expected_evidence:
        raise ValidationError('双陪未受影响席位的报单范围待核对')
    return ids


def verify_person_credit(order, assignment, report, credit, amount, team):
    from wallet.models import RefundDepositIncomeApplication
    from wallet.settlement_clocks import require_clock, verify
    from .precise_negotiation import _exact_credit, verify_precise_refund_report

    seat = next((seat for seat in team['seats'] if seat['assignment_id'] == assignment.pk), None)
    if (not seat or bool(credit) != bool(amount) or credit and (
            not _exact_credit(credit, order, Transaction.TxType.INCOME, amount, assignment.settled_at)
            or (credit.wallet.account_id, credit.wallet.user_id) != (seat['account_id'], seat['user_id'])
            or RefundDepositIncomeApplication.objects.filter(source_transaction=credit).exists())):
        raise SettlementError('双陪原席位的实际收益流水待核对')
    clock = require_clock()
    verify_precise_refund_report(order, assignment, report, clock)
    verify(order, 'PRECISE_SHARE', seat['share_id'], 'PERSON', assignment.settled_at, clock)
