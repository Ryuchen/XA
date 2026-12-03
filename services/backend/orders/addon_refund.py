"""Store-local consent for refunds of an individual add-on payment."""
from collections.abc import Mapping
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from console.permissions import IsConsoleUser, get_account_permissions, is_console_account
from stores.context import current_database
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .aftersale_scope import applies_to, normalize_scope
from .points_business_access import scoped_addon_refund_action
from .addon_refund_lifecycle import protect_addon_refund
from .refunds import current_refund_staff
from .models import (AfterSale, Order, OrderAddonPayment, OrderAddonRefundDecision, OrderAddonRefundParticipant,
                     OrderAddonRefundProposal, OrderParticipationSegment)


class AddonRefundProposalConflict(APIException):
    status_code = 409


class AddonRefundClockBehind(APIException):
    status_code = 503
    default_detail = '退款记录时钟暂未同步，可按原请求编号重试'
    default_code = 'addon_refund_clock_behind'


def _responsibilities_locked(order, payment):
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order) and order.refund_records.count() >= 3:
        from .points_third_addon_responsibilities import current as current_responsibilities
        return current_responsibilities(payment, lock=True)[1]
    from .addon_handover import current_responsibilities
    return current_responsibilities(payment, lock=True, allow_precise_refund=True)[1]


def resolve_case_segments_locked(order, payment, accounts, requested):
    from .points_returned_addon_refund import returned_handover

    shares = _responsibilities_locked(order, payment)
    returned = returned_handover(order, payment_id=payment.pk)
    if returned:
        if requested != [returned.target_segment_id] or payment.refund_records.exists():
            raise ValidationError('本次加购售后只能选择尚未退款的转回段')
        shares = [share for share in shares if share['segment_id'] == returned.target_segment_id]
    assigned = {(share['segment_id'], share['provider_id']) for share in shares
                if share['basis'] > 0 and share['provider_id'] in accounts}
    segments = sorted({segment for segment, _ in assigned})
    if requested != segments or {account for _, account in assigned} != set(accounts):
        raise ValidationError('所选履约段与该笔加购付款的实际负责范围不一致')
    actual = set(OrderParticipationSegment.objects.filter(
        pk__in=segments, attribution__order=order, started_at__isnull=False
    ).values_list('pk', 'provider_account_id'))
    if actual != assigned:
        raise ValidationError('加购履约段归属待核对')
    return segments


def _locked(order_id, payment_id, *, case_id=None, expected_case_request_id=None):
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise ValidationError('订单不存在')
    cases = AfterSale.objects.select_for_update().filter(order=order, status='OPEN')
    if case_id is not None:
        case = cases.filter(pk=case_id).first()
    else:
        # A different add-on's open case must not capture this payment.
        # When the appropriate case is not unique, the staff member must
        # select it explicitly rather than confirming against the wrong one.
        matches = list(cases.filter(addon_payment_id=payment_id).order_by('pk')[:2])
        if not matches:
            matches = list(cases.filter(addon_payment_id__isnull=True).order_by('pk')[:2])
        if len(matches) > 1:
            raise ValidationError('该加购有多条适用售后，请明确选择售后记录')
        case = matches[0] if matches else None
    if expected_case_request_id is not None and (
            not case or case.client_request_id != expected_case_request_id or case.addon_payment_id != payment_id):
        raise AddonRefundProposalConflict('原售后轮次或指定加购付款已变化，请刷新核对')
    payment = (OrderAddonPayment.objects.select_for_update().select_related('intent')
               .filter(pk=payment_id, intent__order=order).first())
    if not payment or not case:
        raise ValidationError('加购或适用的售后记录不存在')
    if payment.coin_units_per_coin == COIN_HUNDREDTHS:
        from .precise_addon import timely_case_opening

        if not timely_case_opening(order, case.created_at):
            raise ValidationError('原加购售后开案时间不在适用期限内')
    from .addon_payment import requires_precise_refund_receipt, verify_receipt
    if requires_precise_refund_receipt(payment):
        verify_receipt(payment)
    if case.addon_payment_id is not None and case.addon_payment_id != payment.pk:
        raise ValidationError('售后记录不属于该加购付款')
    if order.refund_records.exists() and case.addon_payment_id != payment.pk:
        from .ordinary_addon_production import eligible as ordinary_addon_eligible
        from .models import NegotiationExecution
        affected = list(NegotiationExecution.objects.filter(refund__order=order)
                        .values_list('proposal__affected_accounts', flat=True))
        if (ordinary_addon_eligible(order, allow_open=True)
                and any(isinstance(accounts, list) and payment.intent.provider_id in accounts for accounts in affected)):
            raise ValidationError('已终止主单后的加购退款须使用指定加购售后')
    from .addon_handover import assert_no_pending_handover
    from .points_followup_handover_invalidation import may_refund_pending_target
    from .points_handover_refund_invalidation import permits_other_payment_locked
    from .points_business_access import permits as points_permits
    from .ordinary_pending_handover_refund import permits as ordinary_pending_permits
    pending = payment.handovers.filter(status='PENDING').first()
    team_pending = bool(pending and points_permits(order, phase='refund', kind='addon')
        and permits_other_payment_locked(order, payment.pk, allow_same_payment=True))
    from .points_third_handover_invalidation import permits_for_round_locked as permits_third_invalidation
    third_pending = bool(pending and points_permits(order, phase='refund', kind='transfer_addon')
                         and permits_third_invalidation(order, pending))
    if (not may_refund_pending_target(order, payment) and not ordinary_pending_permits(order, payment, pending)
            and not team_pending and not third_pending):
        assert_no_pending_handover(payment)
    _responsibilities_locked(order, payment)
    return order, case, payment


def _remaining(payment):
    total = sum(row.amount - row.refunded_amount for row in payment.allocations.all())
    return payment.business_amount(total)


def _source_plan(payment, amount, *, original_allocations=None, returned=None):
    from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
    allocations = list(payment.allocations.order_by('pk')) if original_allocations is None else original_allocations
    units = payment.coin_units_per_coin
    try:
        planned = plan_refund([RefundablePart(row.pk, row.kind, row.amount,
                                            row.refunded_amount if returned is None else returned.get(row.pk, 0))
                               for row in allocations], payment.funding_amount(amount), units=units)
    except FundingPlanError as exc:
        raise ValidationError(str(exc)) from exc
    return [{'allocation_id': row.pk, 'kind': row.kind, 'amount_raw': planned[row.pk],
             **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {})}
            for row in allocations if planned[row.pk]]


def _allocate_refund_basis(amount, weights):
    """Allocate exact smallest units without ever exceeding a remaining share."""
    total = sum(weight for _, weight in weights)
    allocated = {key: amount * weight // total for key, weight in weights}
    remainder = amount - sum(allocated.values())
    ranked = sorted(weights, key=lambda row: (-(amount * row[1] % total), row[0]))
    for key, weight in ranked:
        if not remainder:
            break
        if allocated[key] < weight:
            allocated[key] += 1
            remainder -= 1
    if remainder:
        raise ValidationError('退款份额无法准确分配')
    return allocated


def _allocate_segment_burden(entries, burden, latest_first):
    """Allocate the participant's rounded excess from newest segment backwards."""
    for entry in entries:
        entry['burden'] = min(entry['refund_basis'], entry['burden_capacity'])
    extra = burden - sum(entry['burden'] for entry in entries)
    if extra < 0:
        raise ValidationError('退款承担小于原始退款份额')
    by_segment = {entry['segment_id']: entry for entry in entries}
    for segment_id in latest_first:
        entry = by_segment[segment_id]
        take = min(extra, entry['burden_capacity'] - entry['burden'])
        entry['burden'] += take
        extra -= take
    return extra


def case_opening_records(case, payment_id, request_id, opened_at):
    if not isinstance(case.history, list) or any(not isinstance(entry, dict) for entry in case.history):
        raise ValidationError('加购售后原履约段记录待核对')
    opened_at_text = opened_at.isoformat()
    return [entry for entry in case.history if entry.get('status') == 'OPEN'
            and entry.get('client_request_id') == request_id and entry.get('addon_payment_id') == payment_id
            and entry.get('created_at') == opened_at_text]


def _participants(payment, case, amount, selected):
    """Split the actual refund by agreed unpaid work; round each burden up to one coin."""
    from .points_returned_addon_refund import require_opening, returned_handover

    order = payment.intent.order
    shares = _responsibilities_locked(order, payment)
    returned = returned_handover(order, payment_id=payment.pk)
    if returned:
        if case.addon_payment_id != payment.pk or payment.refund_records.exists():
            raise ValidationError('转回段加购退款须使用原付款的未处理售后')
        require_opening(case, returned, request_id=case.client_request_id, opened_at=case.created_at)
        shares = [share for share in shares if share['segment_id'] == returned.target_segment_id]
    people = {}
    for share in shares:
        if share['basis']:
            segments = people.setdefault(share['provider_id'], {})
            segment = segments.setdefault(share['segment_id'], {'basis': 0, 'income': 0})
            segment['basis'] += share['basis']
            segment['income'] += share['income']
    # Contractual unpaid basis and remaining displayable original value differ
    # when earlier refunds rounded a player's burden upward. Track that prior
    # difference per segment, including refunds preceding a later handover.
    historical_rounding = {}
    from .models import OrderAddonRefundParticipant
    previous = OrderAddonRefundParticipant.objects.filter(proposal__refund__payment=payment).order_by('proposal__refund__pk', 'pk')
    for person in previous:
        for entry in person.share_plan:
            key = (person.account_id, entry['segment_id'])
            historical_rounding[key] = historical_rounding.get(key, 0) + entry['burden'] - entry['refund_basis']
    if selected is None:
        if len(people) != 1:
            raise ValidationError('请选择所有承担本次退款的陪玩')
        selected = list(people)
    if (not isinstance(selected, list) or not selected or any(type(item) is not int for item in selected)
            or len(set(selected)) != len(selected) or any(item not in people for item in selected)):
        raise ValidationError('退款责任人不属于该加购的有效履约份额')
    if any(not applies_to(case, item) for item in selected):
        raise ValidationError('售后范围未覆盖全部受影响陪玩')
    if case.addon_payment_id == payment.pk:
        # A later low rating can change the case's current scope.
        openings = case_opening_records(case, payment.pk, case.client_request_id, case.created_at)
        if len(openings) > 1:
            raise ValidationError('加购售后原履约段记录待核对')
        opening = openings[0] if openings else None
        agreed = normalize_scope(opening.get('affected_segment_ids')) if opening is not None else None
        if agreed is None and case.affected_segment_ids is not None:
            raise ValidationError('加购售后原履约段记录待核对')
        if agreed is not None and any(people[account].keys() - agreed for account in selected):
            raise ValidationError('加购退款履约段超出原售后范围，请刷新核对')
    selected = sorted(selected)
    total = sum(sum(row['basis'] for row in people[account].values()) for account in selected)
    if amount > total:
        raise ValidationError('退款金额超过所选陪玩的剩余加购份额')
    person_basis = {account: sum(row['basis'] for row in people[account].values()) for account in selected}
    person_refunds = _allocate_refund_basis(amount, list(person_basis.items()))
    result = []
    for account in selected:
        segments = people[account]
        basis = person_basis[account]
        refund_basis = person_refunds[account]
        burden = ((amount * basis + total * 10 - 1) // (total * 10)) * 10
        segment_refunds = _allocate_refund_basis(refund_basis,
            [(segment_id, facts['basis']) for segment_id, facts in segments.items()])
        entries = []
        for segment_id, facts in sorted(segments.items()):
            capacity = max(0, min(facts['basis'], facts['basis'] - historical_rounding.get((account, segment_id), 0)))
            entries.append({'segment_id': segment_id, 'basis': facts['basis'],
                            'income': facts['income'], 'refund_basis': segment_refunds[segment_id],
                            'burden_capacity': capacity})
        segment_rows = OrderParticipationSegment.objects.filter(pk__in=segments).order_by('-started_at', '-accepted_at', '-pk')
        latest = [row.pk for row in segment_rows]
        excess = _allocate_segment_burden(entries, burden, latest)
        if returned and (excess or burden > sum(row['income'] for row in segments.values())):
            raise ValidationError('退款金额超过转回段待结加购收益')
        result.append({'account_id': account, 'basis': basis, 'burden': burden,
                       'excess_burden': excess, 'share_plan': entries})
    return result


def _execution_receipt(proposal, refund, *, verify_payment=True, mixed_refund_cutoff=None):
    from .points_service_payment import uses_native_payment

    if refund and uses_native_payment(refund.order):
        from .points_native_addon_refund import original_receipt

        return original_receipt(proposal, refund)
    return _wallet_execution_receipt(proposal, refund, verify_payment=verify_payment,
                                     mixed_refund_cutoff=mixed_refund_cutoff)


def _wallet_execution_receipt(proposal, refund, *, verify_payment=True, mixed_refund_cutoff=None):
    """Read back the wallet credit linked to this proposal's posted refund."""
    if refund is None:
        return None
    payment = proposal.payment
    intent, debit = payment.intent, payment.buyer_transaction
    credit = refund.buyer_transaction
    if (proposal.status != 'ACCEPTED' or refund.proposal_id != proposal.pk
            or refund.payment_id != payment.pk or refund.order_id != intent.order_id
            or proposal.case.order_id != intent.order_id or refund.amount != proposal.amount or refund.amount <= 0
            or intent.buyer_id != intent.order.customer_account_id or credit.wallet.account_id != intent.buyer_id
            or debit.order_id is not None or debit.wallet.account_id != intent.buyer_id
            or debit.tx_type != 'PAY' or debit.status != 'SUCCESS' or not payment.matches_buyer_debit_amount()
            or debit.balance_after != debit.balance_before + debit.amount
            or debit.reversal_of_id or debit.reversals.exists()
            or debit.operator_account_id != payment.operator_id
            or credit.wallet_id != debit.wallet_id or credit.order_id is not None
            or credit.tx_type != 'REFUND' or credit.status != 'SUCCESS' or not refund.matches_buyer_credit_amount()
            or credit.balance_after != credit.balance_before + credit.amount
            or credit.operator_account_id != refund.operator_id or credit.operator_id != refund.legacy_operator_id
            or not debit.created_at <= credit.created_at <= refund.created_at
            or credit.reversal_of_id or credit.reversals.exists()):
        return None
    units = payment.coin_units_per_coin
    if verify_payment:
        from .addon_payment import requires_precise_refund_receipt
        from .precise_discount_addon_funding import applies_to_run
        from .precise_addon_store_funding import funded_refund_payment
        from .precise_discount_funding import recorded

        funded = recorded(intent.order) or funded_refund_payment(payment)
        precise = requires_precise_refund_receipt(payment)
        if precise and not funded:
            run = getattr(refund, 'funding_release_run', None)
            funded = bool(run and applies_to_run(run))
        if (funded or precise) and (
                units != COIN_HUNDREDTHS or debit.coin_units_per_coin != COIN_HUNDREDTHS):
            return None
    if (units == COIN_HUNDREDTHS and (intent.gift or intent.compensation or proposal.precise_pending_plan)
            and credit.remark != f'订单 {intent.order.order_no} 加购退款'):
        return None
    if units == COIN_HUNDREDTHS and verify_payment:
        from .addon_payment import verify_receipt
        from .precise_addon import has_other_paid_addons, verify_multi_refund_links
        from .precise_discount_addon_funding import verify_refund_funding
        from .settlement import SettlementError

        try:
            if funded:
                verify_refund_funding(refund, cutoff=mixed_refund_cutoff)
            else:
                verify_receipt(payment, mixed_refund_cutoff=mixed_refund_cutoff)
                from .precise_team_retained_addon import staff_order

                if (intent.order.required_provider_count == 2
                        and staff_order(intent.order, getattr(intent.order, 'precise_settlement', None))):
                    from .precise_staff_addon_refund import verify

                    verify(refund)
            if not funded and has_other_paid_addons(payment):
                verify_multi_refund_links(intent.order, cutoff=refund.created_at)
                earlier = intent.order.addon_refunds.filter(
                    proposal__case_opened_at__lt=proposal.case_opened_at).exclude(payment=payment)
                for previous in earlier.select_related('payment__intent', 'payment__buyer_transaction__wallet'):
                    verify_receipt(previous.payment)
        except (SettlementError, ValidationError):
            return None
    return {'refund_id': refund.pk, 'buyer_transaction_id': credit.pk,
            'amount_raw': convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units), 'executed_at': refund.created_at,
            **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {}),
            **({'wallet_amount': credit.amount, 'wallet_coin_units_per_coin': credit.coin_units_per_coin}
               if credit.coin_units_per_coin != LEGACY_COIN_UNITS else {})}


def _data(proposal, *, account=None, execution_income=None, include_execution_receipt=False):
    payment = proposal.payment
    from .addon_payment import requires_precise_refund_receipt, verify_receipt
    from .addon_refund_execution import enabled
    from .precise_addon import PRECISE_PRINCIPAL_SPLIT, precise_principal_split, uses_cash_deposit, uses_raw_deductions
    principal_receipt = (proposal.precise_pending_plan is not None or precise_principal_split(payment.intent)
                         or (isinstance(payment.benefit_terms, dict) and PRECISE_PRINCIPAL_SPLIT in payment.benefit_terms))
    if principal_receipt and account is not None:
        parties = {'BOSS': payment.intent.buyer_id, 'PROVIDER': payment.intent.provider_id}
        if account.account_type in parties and account.pk != parties[account.account_type]:
            raise PermissionDenied('仅原退款参与方可查看此方案')
    refund = getattr(proposal, 'refund', None)
    executed = refund is not None
    units = payment.coin_units_per_coin
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    order = payment.intent.order
    from .ordinary_transfer_capability import enabled as transferred_enabled, permits as transferred_permits
    transferred = False
    if units == LEGACY_COIN_UNITS and transferred_enabled():
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            transferred = transferred_permits(locked_order, allow_addon_refund=True,
                                               allow_addon_handover=True) and not locked_order.settled_at
    from .negotiation_zero import marked_execution_id
    ordinary_paid_after_main = bool(order.refund_records.count() == 1 and proposal.case.addon_payment_id == payment.pk
        and order.providers.filter(settled_at__isnull=False).exists()
        and not order.providers.filter(settled_at__isnull=False,
            provider_account_id__in=proposal.participants.values('account_id')).exists()
        and hasattr(order, 'points_settlement')
        and hasattr(order.points_settlement, 'ordinary_refund_addon_evidence'))
    production = (ordinary_addon_eligible(order, allow_open=True)
                  and (not payment.refund_records.exists() or order.refund_records.count() == 1
                       or marked_execution_id(order))
                  and not order.settled_at
                  and (ordinary_paid_after_main or not order.providers.filter(settled_at__isnull=False).exists())
                  and 0 < proposal.amount <= _remaining(payment))
    production = production or (transferred and 0 < proposal.amount <= _remaining(payment))
    precise_plan = None
    unverified_precise_plan = False
    if requires_precise_refund_receipt(payment) or principal_receipt:
        from .precise_addon import (pending_refund_deductions, refundable, verify_pending_plan,
                                    verify_precise_refund_decisions, verify_refund_terms_decisions)
        earlier = (payment.refund_records.filter(buyer_transaction_id__lt=refund.buyer_transaction_id) if executed
                   else payment.refund_records.filter(created_at__lt=proposal.created_at))
        try:
            if units != COIN_HUNDREDTHS or payment.buyer_transaction.coin_units_per_coin != COIN_HUNDREDTHS:
                raise ValidationError('原加购付款单位待核对')
            if principal_receipt and not executed:
                verify_receipt(payment)
            precise_plan = verify_pending_plan(proposal, refunded_before=sum(earlier.values_list('amount', flat=True)))
            if executed and not _execution_receipt(proposal, refund):
                raise ValidationError('原加购退款流水待核对')
            if precise_plan:
                if not executed and proposal.status == 'ACCEPTED':
                    decisions = list(proposal.decisions.values_list('account_id', 'role', 'accepted', 'decided_at'))
                    verify_precise_refund_decisions(proposal, decisions, before=timezone.now())
                elif not executed:
                    verify_refund_terms_decisions(proposal, precise_plan)
        except ValidationError:
            precise_plan = None
            unverified_precise_plan = True
            if account is not None and account.account_type in ('BOSS', 'PROVIDER'):
                raise AddonRefundProposalConflict('加购退款凭证待核对')
        production = (not executed and (proposal.case_opened_at, proposal.case_request_id)
                      == (proposal.case.created_at, proposal.case.client_request_id)
                      and pending_refund_deductions(payment, proposal.amount) is not None
                      and not unverified_precise_plan and refundable(order, payment, case=proposal.case))
        if executed and not unverified_precise_plan and execution_income is None:
            used = sum(payment.refund_records.filter(pk__lte=refund.pk).values_list('addon_pending_deduction', flat=True))
            execution_income = payment.provider_income - used
    from .points_service_payment import needs_integrated_processing
    if (not executed and units == COIN_HUNDREDTHS
            and not (precise_plan and precise_plan['version'] in (3, 6))
            and payment.refund_earning_deductions.filter(coin_units_per_coin=COIN_HUNDREDTHS).exists()):
        # Keep the old agreement visible. Its original pending amount can no
        # longer be used after a different confirmed plan consumed earnings.
        unverified_precise_plan = True
    shares = []
    if execution_income is None and not unverified_precise_plan:
        if needs_integrated_processing(order) and order.refund_records.count() >= 3:
            from .points_third_addon_responsibilities import current as current_responsibilities
            shares = current_responsibilities(payment)[1]
        else:
            from .addon_handover import current_responsibilities
            shares = current_responsibilities(payment, allow_precise_refund=True)[1]
    people = list(proposal.participants.order_by('account_id'))
    is_provider = account is not None and account.account_type == 'PROVIDER'
    if is_provider:
        people = [row for row in people if row.account_id == account.pk]
        shares = [row for row in shares if row['provider_id'] == account.pk]
    incomes = sum(row['income'] for row in shares) if execution_income is None else execution_income
    burden = sum(row.burden for row in people)
    settled = set(payment.settlements.values_list('segment_id', flat=True)) | set(
        payment.segment_settlements.values_list('segment_id', flat=True))
    predicted_deduction = sum(min(person.burden, sum(row['income'] for row in shares
        if row['provider_id'] == person.account_id and row['segment_id'] not in settled)) for person in people)
    cross_plan = proposal.cross_pending_plan if isinstance(proposal.cross_pending_plan, dict) else None
    cross_items = cross_plan.get('items', []) if cross_plan else []
    if is_provider:
        cross_items = [item for item in cross_items if item.get('account_id') == account.pk]
    data = {'id': proposal.pk, 'payment_id': payment.pk, 'case_id': proposal.case_id,
            'addon_name': payment.intent.addon_name, 'amount_raw': proposal.amount,
            'provider_burden_raw': burden,
            'rounding_surplus_raw': None if is_provider else burden - proposal.amount,
            'provider_income_raw': incomes,
            'provider_income_retained_raw': incomes if executed else incomes - predicted_deduction,
            'refund_sources': proposal.source_plan,
            'cross_pending_deductions': cross_items,
            'participants': [{'account_id': row.account_id, 'basis_raw': row.basis, 'burden_raw': row.burden,
                              'excess_burden_raw': row.excess_burden,
                              'share_plan': row.share_plan,
                              'addon_pending_deduction_raw': row.addon_pending_deduction if executed else None,
                              'addon_deductions': [{'payment_id': item.payment_id,
                                                    'addon_name': item.payment.intent.addon_name,
                                                    'segment_id': item.segment_id,
                                                    'amount_raw': convert_coin_units(
                                                        item.amount, item.coin_units_per_coin, units)}
                                                   for item in row.earning_deductions.select_related('payment__intent')
                                                   .order_by('payment_id', 'segment_id')]
                                                  if executed and not unverified_precise_plan else None,
                              'main_pending_deduction_raw': row.main_pending_deduction if executed else None,
                              'wallet_deduction_raw': row.wallet_deduction if executed else None,
                              'deposit_deduction_raw': row.deposit_deduction if executed else None}
                             for row in people],
            'explanation': proposal.explanation, 'status': proposal.status,
            'decisions': [{'account_id': row.account_id, 'role': row.role, 'accepted': row.accepted,
                           'decided_at': row.decided_at} for row in proposal.decisions.order_by('pk')
                          if not is_provider or row.account_id == account.pk or row.role == 'BOSS'],
            'created_at': proposal.created_at, 'accepted_at': proposal.accepted_at,
            'refund_executed': executed,
            'execution_available': not unverified_precise_plan and (production or (units == LEGACY_COIN_UNITS and enabled()))
                and proposal.status == 'ACCEPTED' and not executed}
    if units != LEGACY_COIN_UNITS:
        data['coin_units_per_coin'] = units
        for item in [data, *data['participants']]:
            for key, amount in item.items():
                if key.endswith('_raw') and amount is not None:
                    item[key] = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
        for person in data['participants']:
            person['share_plan'] = [
                {key: value if key == 'segment_id' else convert_coin_units(value, LEGACY_COIN_UNITS, units)
                 for key, value in share.items()}
                for share in person['share_plan']
            ]
        if precise_plan:
            if uses_cash_deposit(precise_plan) and is_provider and not executed:
                from .precise_addon import refund_terms_digest

                data['cash_deposit_consent_token'] = refund_terms_digest(proposal, precise_plan)
            cross = uses_raw_deductions(precise_plan)
            own = precise_plan['addon_pending_deduction']
            if cross:
                own = sum(amount for payment_id, _, amount in precise_plan['addon_deductions']
                          if payment_id == payment.pk)
            retained = precise_plan['provider_income_before'] - own
            data['provider_income_raw'] = retained if executed else precise_plan['provider_income_before']
            data['provider_income_retained_raw'] = retained
            for person in data['participants']:
                person['addon_pending_deduction_raw'] = precise_plan['addon_pending_deduction']
                person['main_pending_deduction_raw'] = precise_plan['main_pending_deduction']
                if 'wallet_deduction' in precise_plan:
                    person['wallet_deduction_raw'] = precise_plan['wallet_deduction']
                if uses_cash_deposit(precise_plan):
                    person['wallet_or_deposit_deduction_raw'] = precise_plan['wallet_or_deposit_deduction']
                    if executed:
                        person['wallet_deduction_raw'] = -refund.provider_transaction.amount if refund.provider_transaction_id else 0
                        person['deposit_deduction_raw'] = (precise_plan['wallet_or_deposit_deduction']
                                                           - person['wallet_deduction_raw'])
                for share in person['share_plan']:
                    if share['segment_id'] == precise_plan['segment_id']:
                        share['income'] = precise_plan['provider_income_before']
                if executed and not cross:
                    for deduction in person['addon_deductions']:
                        deduction['amount_raw'] = precise_plan['addon_pending_deduction']
                if cross and not executed:
                    lines = precise_plan['addon_deductions']
                    names = dict(OrderAddonPayment.objects.filter(pk__in=[row[0] for row in lines])
                                 .values_list('pk', 'intent__addon_name'))
                    person['addon_deductions'] = [{'payment_id': payment_id, 'addon_name': names[payment_id],
                        'segment_id': segment_id, 'amount_raw': amount} for payment_id, segment_id, amount in lines]
    if unverified_precise_plan:
        data['provider_income_raw'] = data['provider_income_retained_raw'] = None
        for person in data['participants']:
            person['addon_pending_deduction_raw'] = person['main_pending_deduction_raw'] = None
            person['wallet_deduction_raw'] = None
            person['deposit_deduction_raw'] = None
            person['addon_deductions'] = None
            for share in person['share_plan']:
                share['income'] = None
    if account is not None and account.account_type == 'STAFF':
        data['case_request_id'] = proposal.case_request_id
        if proposal.created_by_id == account.pk:
            data['request_id'] = proposal.request_id
        if include_execution_receipt:
            data['execution_receipt'] = _execution_receipt(proposal, refund)
    return data


class StaffAddonRefundProposalView(APIView):
    permission_classes = [IsConsoleUser]

    @scoped_addon_refund_action
    def get(self, request, order_id, payment_id):
        if 'order:view' not in get_account_permissions(request.account) and 'order:refund' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无权查看售后方案'}, status=403)
        rows = OrderAddonRefundProposal.objects.select_related(
            'case', 'payment__intent__order', 'payment__buyer_transaction__wallet',
            'refund__buyer_transaction__wallet').filter(
            payment_id=payment_id, payment__intent__order_id=order_id).order_by('-pk')
        return Response({'code': 0, 'data': [
            _data(row, account=request.account, include_execution_receipt=True) for row in rows
        ]})

    @transaction.atomic
    @scoped_addon_refund_action
    def post(self, request, order_id, payment_id):
        if 'order:refund' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无权登记退款方案'}, status=403)
        body = request.data
        if not isinstance(body, Mapping):
            raise ValidationError('请填写退款方案')
        request_id, amount, explanation = body.get('request_id'), body.get('amount_raw'), body.get('explanation')
        units = body.get('coin_units_per_coin', LEGACY_COIN_UNITS)
        if (not {'request_id', 'amount_raw', 'explanation'} <= set(body)
                or set(body) - {'request_id', 'amount_raw', 'explanation', 'affected_provider_account_ids', 'case_id',
                                'create_only', 'case_request_id', 'coin_units_per_coin'}
                or not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= 64
                or type(units) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
                or type(amount) is not int or not 0 < amount <= coin_amount_limit(units) or amount % units
                or not isinstance(explanation, str) or not 2 <= len(explanation.strip()) <= 1000):
            raise ValidationError('请填写整数店币退款金额和协商说明')
        selected = body.get('affected_provider_account_ids')
        if selected is not None and (not isinstance(selected, list) or any(type(item) is not int for item in selected)):
            raise ValidationError('请选择有效的退款责任人')
        case_id = body.get('case_id')
        if case_id is not None and (type(case_id) is not int or case_id <= 0):
            raise ValidationError('请选择有效的售后记录')
        create_only, case_request_id = body.get('create_only', False), body.get('case_request_id')
        if type(create_only) is not bool or (not create_only and 'case_request_id' in body):
            raise ValidationError('售后轮次只用于首次登记退款方案')
        if create_only:
            if (case_id is None or not isinstance(case_request_id, str) or not 1 <= len(case_request_id) <= 64
                    or case_request_id != case_request_id.strip()):
                raise ValidationError('请指定原工单及其售后请求编号')
            if selected is not None and (not selected or len(set(selected)) != len(selected)
                                         or any(item <= 0 for item in selected)):
                raise ValidationError('请选择有效的退款责任人')
        request_id, explanation = request_id.strip(), explanation.strip()
        order, case, payment = _locked(order_id, payment_id, case_id=case_id,
                                       expected_case_request_id=case_request_id)
        if units != payment.coin_units_per_coin:
            raise AddonRefundProposalConflict('加购原付款单位已变化，请重新核对')
        amount = convert_coin_units(amount, units, LEGACY_COIN_UNITS)
        proposals = payment.refund_proposals.all()
        previous = proposals.filter(request_id=request_id).first()
        if previous:
            conflict = (previous.case_id != case.pk or previous.created_by_id != request.account.pk
                        or previous.amount != amount or previous.explanation != explanation
                        or (selected is not None
                            and set(selected) != set(previous.participants.values_list('account_id', flat=True))))
            if create_only and (conflict or previous.case_request_id != case.client_request_id
                                or previous.case_opened_at != case.created_at
                                or (selected is None and previous.participants.count() != 1)):
                raise AddonRefundProposalConflict('请求编号已用于其他退款方案或售后轮次')
            if conflict:
                raise ValidationError('请求编号已用于其他退款方案')
            return Response({'code': 0, 'data': _data(previous, account=request.account)})
        active = Q(status__in=['PENDING', 'ACCEPTED'], refund__isnull=True)
        # An aftersale keeps its ID when reopened. Compare the opening snapshot under the order lock.
        if create_only and proposals.filter(active | Q(
                case=case, case_request_id=case.client_request_id, case_opened_at=case.created_at)).exists():
            raise AddonRefundProposalConflict('该加购已有退款方案，请刷新核对原方案')
        if amount > _remaining(payment):
            raise ValidationError('退款金额超过加购未退款金额')
        precise_plan = None
        if units != LEGACY_COIN_UNITS:
            from .precise_addon import pending_refund_deductions, precise_pending_plan, refundable
            from .points_native_addon_refund import allows_cash_deposit
            if pending_refund_deductions(payment, amount) is None or not refundable(order, payment, case=case):
                raise ValidationError('须在当前售后轮次按原付款退款，并由原履约人的加购和主单待结收益覆盖')
            precise_plan = precise_pending_plan(payment, amount, allow_cash_deposit=allows_cash_deposit(payment))
        people = _participants(payment, case, amount, selected)
        from .points_service_payment import needs_integrated_processing
        from .ordinary_addon_production import eligible as ordinary_addon_eligible
        if (not (precise_plan and precise_plan['version'] in (4, 5, 6))
                and not needs_integrated_processing(order) and not order.refund_records.exists()
                and order.addon_intents.count() >= 1 and ordinary_addon_eligible(order, allow_open=True)):
            from .addon_handover import current_responsibilities
            from .addon_refund_execution import _main_pending_income
            from django.db.models import Sum
            from users.models import EscortProfile
            from wallet.services import get_wallet
            handover = payment.handovers.filter(status='ACCEPTED').first()
            if not handover and (len(people) != 1 or people[0]['account_id'] != payment.intent.provider_id):
                raise ValidationError('当前主单前退款责任范围待核对')
            addons = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent'))
            for person in people:
                account_id = person['account_id']
                own = sum(share['income'] for addon in addons for share in current_responsibilities(addon)[1]
                          if share['provider_id'] == account_id)
                used = OrderAddonRefundParticipant.objects.filter(proposal__payment__intent__order=order,
                    proposal__refund__isnull=False, account_id=account_id).aggregate(
                        total=Sum('main_pending_deduction'))['total'] or 0
                main = _main_pending_income(order, account_id) - used
                if main < 0:
                    raise ValidationError('本人主单剩余收益待核对')
                needed = max(person['burden'] - own - main, 0)
                if needed:
                    profile = EscortProfile.objects.select_for_update().filter(account_id=account_id).first()
                    if not profile:
                        raise ValidationError('陪玩资料不存在')
                    wallet = get_wallet(account_id=account_id, user_id=profile.user_id, for_update=True, create=False)
                    available = wallet.balance if wallet and wallet.is_active else 0
                    if needed > available + profile.deposit_paid:
                        raise ValidationError('陪玩待结算收益、钱包及押金不足，请先补足后退款')
                    if needed > available and not available and (not wallet or not wallet.is_active):
                        raise ValidationError('退款前须有可核验的本人有效钱包')
        if (not needs_integrated_processing(order) and order.refund_records.count() == 1
                and order.addon_intents.count() >= 1 and ordinary_addon_eligible(order, allow_open=True)):
            from .models import OrderAddonRefund, NegotiationExecution
            from .addon_refund_execution import _main_pending_income
            from .addon_handover import current_responsibilities
            from django.db.models import Sum
            from users.models import EscortProfile
            from wallet.services import get_wallet
            main_refund = order.refund_records.order_by('created_at', 'pk').first()
            if OrderAddonRefund.objects.filter(order=order, created_at=main_refund.created_at).exists():
                raise ValidationError('退款时序待核对')
            handover = payment.handovers.filter(status='ACCEPTED').first()
            if not handover and (len(people) != 1 or people[0]['account_id'] != payment.intent.provider_id):
                raise ValidationError('当前后续退款责任范围待核对')
            addons = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent'))
            for person in people:
                account_id = person['account_id']
                own = sum(share['income'] for addon in addons for share in current_responsibilities(addon)[1]
                          if share['provider_id'] == account_id)
                affected = NegotiationExecution.objects.filter(refund=main_refund,
                    shares__account_id=account_id).exists()
                usage = OrderAddonRefundParticipant.objects.filter(proposal__payment__intent__order=order,
                    proposal__refund__isnull=False, account_id=account_id)
                if affected:
                    usage = usage.filter(proposal__refund__created_at__gt=main_refund.created_at)
                main = _main_pending_income(order, account_id) - (usage.aggregate(
                    total=Sum('main_pending_deduction'))['total'] or 0)
                if main < 0:
                    raise ValidationError('已终止陪玩主单保留收益待核对')
                needed = max(person['burden'] - own - main, 0)
                if needed:
                    profile = EscortProfile.objects.select_for_update().filter(account_id=account_id).first()
                    if not profile:
                        raise ValidationError('陪玩资料不存在')
                    wallet = get_wallet(account_id=account_id, user_id=profile.user_id, for_update=True, create=False)
                    available = wallet.balance if wallet and wallet.is_active else 0
                    if needed > available + profile.deposit_paid:
                        raise ValidationError('陪玩待结算收益、钱包及押金不足，请先补足后退款')
                    if needed > available and not available and (not wallet or not wallet.is_active):
                        raise ValidationError('退款时零余额押金承担凭证尚未接通')
        from .points_transfer_zero_addon_settlement import guard_unpaid_participants_locked
        guard_unpaid_participants_locked(payment, people)
        if not create_only:
            current = proposals.filter(active).order_by('-pk').first()
            if current and current.status == 'ACCEPTED':
                raise ValidationError('已有双方确认的加购退款方案等待处理')
            if current:
                current.status = 'SUPERSEDED'
                current.save(update_fields=['status'])
                from site_messages.addon_refund_proposal_notice import refresh_delivered
                refresh_delivered(current)
        from .addon_refund_cross_plan import capture as capture_cross_plan
        cross_plan = capture_cross_plan(order, payment, people)
        if units == COIN_HUNDREDTHS and timezone.now() < case.created_at:
            raise AddonRefundClockBehind()
        proposal = OrderAddonRefundProposal.objects.create(payment=payment, case=case,
            case_opened_at=case.created_at, case_request_id=case.client_request_id,
            created_by=request.account, request_id=request_id, amount=amount,
            source_plan=_source_plan(payment, amount), cross_pending_plan=cross_plan,
            precise_pending_plan=precise_plan, explanation=explanation)
        if units == COIN_HUNDREDTHS and proposal.created_at < case.created_at:
            raise AddonRefundClockBehind()
        OrderAddonRefundParticipant.objects.bulk_create([OrderAddonRefundParticipant(proposal=proposal, **person)
                                                        for person in people])
        OrderAddonRefundDecision.objects.bulk_create(
            [OrderAddonRefundDecision(proposal=proposal, account_id=payment.intent.buyer_id, role='BOSS')] +
            [OrderAddonRefundDecision(proposal=proposal, account_id=person['account_id'], role='PROVIDER') for person in people])
        from console.models import AdminAuditLog
        AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=request.account,
            operator_name=(request.account.nickname or request.account.username)[:150], method='POST',
            path=request.path[:255], resource='addon-refund-proposal', object_id=str(proposal.pk),
            request_body={'order_id': order.pk, 'payment_id': payment.pk, 'amount': amount,
                          'explanation': explanation}, status_code=200)
        request._request._business_audit_recorded = True
        from site_messages.addon_refund_proposal_notice import record_all as record_proposal_notices
        record_proposal_notices(proposal)
        from .notifier import notify_order_update
        transaction.on_commit(lambda: notify_order_update(order))
        return Response({'code': 0, 'data': _data(proposal, account=request.account)})


def _matches_original_cycle(proposal, account):
    if account.business_cycle <= 1:
        return True
    intent = proposal.payment.intent
    if account.account_type == ClubAccount.AccountType.BOSS:
        order = intent.order
        return (intent.buyer_id == order.customer_account_id == account.pk
                and order.business_cycle == account.business_cycle)
    if account.account_type != ClubAccount.AccountType.PROVIDER:
        return False
    shares = proposal.participants.filter(account=account).values_list('share_plan', flat=True).first()
    if not isinstance(shares, list) or not shares:
        return False
    segment_ids = [share.get('segment_id') if isinstance(share, dict) else None for share in shares]
    if any(type(segment_id) is not int or not 0 < segment_id < 2 ** 63 for segment_id in segment_ids):
        return False
    return OrderParticipationSegment.objects.filter(pk__in=segment_ids, attribution__order_id=intent.order_id,
        provider_account=account, provider_business_cycle=account.business_cycle).count() == len(segment_ids)


def _proposal_read_response(account, data):
    # Check the request's original identity after releasing the read transaction.
    if account._state.db != current_database() or not ClubAccount.objects.filter(
            pk=account.pk, account_type=account.account_type, business_cycle=account.business_cycle,
            is_active=True, can_login=True, license_membership_active=True).exists():
        return Response({'code': 403, 'msg': '账号状态已变化，请重新登录'}, status=403)
    if data is None:
        return Response({'code': 404, 'msg': '方案不存在'}, status=404)
    return Response({'code': 0, 'data': data})


class UserOrderAddonRefundProposalListView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        account = request.account
        if not 0 < order_id <= 9223372036854775807:
            return _proposal_read_response(account, [])

        from .points_native_addon import requires_refund_history_scope, visible_refund_payments

        rows = OrderAddonRefundDecision.objects.filter(account=account, proposal__payment__intent__order_id=order_id)
        order = Order.objects.filter(pk=order_id).first()
        if order and requires_refund_history_scope(order):
            rows = rows.filter(proposal__payment_id__in=visible_refund_payments(order, account))
        decisions = rows.select_related('proposal__payment__intent__order').only(
            'accepted', 'proposal__status', 'proposal__payment__intent__buyer_id',
            'proposal__payment__intent__order__customer_account_id',
            'proposal__payment__intent__order__business_cycle',
        ).order_by('-proposal_id')
        data = [
            {'payment_id': row.proposal.payment_id, 'proposal_id': row.proposal_id,
             'status': row.proposal.status, 'my_accepted': row.accepted}
            for row in decisions if _matches_original_cycle(row.proposal, account)
        ]
        return _proposal_read_response(account, data)


class UserAddonRefundProposalListView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    @scoped_addon_refund_action
    def _read(self, request, order_id, payment_id):
        account = request.account
        rows = (OrderAddonRefundProposal.objects.select_related('payment__intent')
                .filter(payment_id=payment_id, payment__intent__order_id=order_id,
                        decisions__account=account).order_by('-pk'))
        return [_data(row, account=account) for row in rows if _matches_original_cycle(row, account)]

    def get(self, request, order_id, payment_id):
        return _proposal_read_response(request.account, self._read(request, order_id, payment_id))


class UserAddonRefundProposalView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def _visible(self, request, order_id, payment_id, proposal_id):
        return (OrderAddonRefundProposal.objects.select_related('payment__intent')
                .filter(pk=proposal_id, payment_id=payment_id, payment__intent__order_id=order_id,
                        decisions__account=request.account).first())

    @scoped_addon_refund_action
    def _read(self, request, order_id, payment_id, proposal_id):
        proposal = self._visible(request, order_id, payment_id, proposal_id)
        if not proposal or not _matches_original_cycle(proposal, request.account):
            return None
        return _data(proposal, account=request.account)

    def get(self, request, order_id, payment_id, proposal_id):
        return _proposal_read_response(request.account, self._read(request, order_id, payment_id, proposal_id))

    @transaction.atomic
    @scoped_addon_refund_action
    def post(self, request, order_id, payment_id, proposal_id):
        if (not isinstance(request.data, Mapping) or set(request.data) - {'accepted', 'cash_deposit_consent_token'}
                or type(request.data.get('accepted')) is not bool):
            raise ValidationError('请选择同意或拒绝')
        if not self._visible(request, order_id, payment_id, proposal_id):
            return Response({'code': 404, 'msg': '方案不存在'}, status=404)
        visible = self._visible(request, order_id, payment_id, proposal_id)
        order, case, payment = _locked(order_id, payment_id, case_id=visible.case_id)
        proposal = OrderAddonRefundProposal.objects.select_for_update().get(pk=proposal_id, payment=payment, case=case)
        decision = proposal.decisions.select_for_update().get(account=request.account)
        accepted = request.data['accepted']
        if decision.accepted is not None:
            if decision.accepted != accepted:
                raise ValidationError('确认已记录，请联系客服修改方案')
            return Response({'code': 0, 'data': _data(proposal, account=request.account)})
        if proposal.status != 'PENDING' or not request.account.is_active or not request.account.can_login:
            raise ValidationError('方案已结束或账号不可用')
        if (proposal.case_opened_at != case.created_at or proposal.case_request_id != case.client_request_id
                or proposal.amount > _remaining(payment)
                or proposal.source_plan != _source_plan(payment, proposal.amount)):
            raise ValidationError('加购退款金额已变化，请联系客服')
        if payment.coin_units_per_coin == COIN_HUNDREDTHS and proposal.created_at < case.created_at:
            raise ValidationError('原加购退款方案登记早于工单，待核对')
        from .precise_addon import (has_other_paid_addons, pending_refund_deductions, refundable,
                                    refund_terms_digest, uses_cash_deposit, verify_pending_plan)
        plan = verify_pending_plan(proposal)
        terms_digest = refund_terms_digest(proposal, plan)
        consent = terms_digest if uses_cash_deposit(plan) else ''
        if decision.role == 'PROVIDER' and request.data.get('cash_deposit_consent_token', '') != consent:
            raise AddonRefundProposalConflict('押金补足方案须按当前条款确认，请刷新原方案')
        from .points_service_payment import uses_native_payment
        if payment.coin_units_per_coin == COIN_HUNDREDTHS and (
                uses_native_payment(order) or payment.intent.gift or payment.intent.compensation
                or has_other_paid_addons(payment)):
            if pending_refund_deductions(payment, proposal.amount) is None or not refundable(order, payment, case=case):
                raise ValidationError('本次退款须由本人原加购待结收益覆盖')
        saved = list(proposal.participants.order_by('account_id').values('account_id', 'basis', 'burden', 'excess_burden', 'share_plan'))
        if saved != _participants(payment, case, proposal.amount, [row['account_id'] for row in saved]):
            raise ValidationError('加购履约份额已变化，请联系客服重新确认')
        from .addon_refund_cross_plan import require_current
        require_current(proposal, saved)
        from .points_transfer_zero_addon_settlement import guard_unpaid_participants_locked
        guard_unpaid_participants_locked(payment, saved)
        decided_at = timezone.now()
        if payment.coin_units_per_coin == COIN_HUNDREDTHS and (decided_at < proposal.created_at
                or proposal.decisions.filter(decided_at__gt=decided_at).exists()):
            raise AddonRefundClockBehind()
        decision.accepted, decision.decided_at, decision.cash_terms_digest = accepted, decided_at, terms_digest
        decision.save(update_fields=['accepted', 'decided_at', 'cash_terms_digest'])
        if not accepted:
            proposal.status = 'REJECTED'
        elif not proposal.decisions.filter(accepted__isnull=True).exists():
            proposal.status, proposal.accepted_at = 'ACCEPTED', decision.decided_at
        proposal.save(update_fields=['status', 'accepted_at'])
        from site_messages.addon_refund_proposal_notice import refresh_delivered
        refresh_delivered(proposal)
        from .notifier import notify_order_update
        transaction.on_commit(lambda: notify_order_update(order))
        return Response({'code': 0, 'data': _data(proposal, account=request.account), 'msg': '确认已记录，退款尚未执行'})


class StaffAddonRefundExecutionReceiptView(APIView):
    """Read a stored refund without entering the scope for a new refund."""

    permission_classes = [IsConsoleUser]

    def get(self, request, order_id, payment_id, proposal_id):
        read_permissions = {'order:view', 'order:refund'}
        denied = {'code': 403, 'msg': '无权查看加购退款凭证'}
        if read_permissions.isdisjoint(get_account_permissions(request.account)):
            return Response(denied, status=403)
        proposal = None
        if all(0 < value <= 9223372036854775807 for value in (order_id, payment_id, proposal_id)):
            proposal = OrderAddonRefundProposal.objects.select_related(
                'case', 'payment__intent__order', 'payment__buyer_transaction__wallet',
                'refund__buyer_transaction__wallet',
            ).filter(pk=proposal_id, payment_id=payment_id, payment__intent__order_id=order_id).first()
        data = None
        if proposal is not None:
            refund = getattr(proposal, 'refund', None)
            data = {
                'order_id': order_id,
                'payment_id': payment_id,
                'proposal_id': proposal.pk,
                'case_id': proposal.case_id,
                'case_request_id': proposal.case_request_id,
                'refund_executed': refund is not None,
                'execution_receipt': _execution_receipt(proposal, refund),
            }

        # The request account may still cache its membership from the entry check.
        account = ClubAccount.objects.select_related('admin_membership').filter(pk=request.account.pk).first()
        if not is_console_account(account) or read_permissions.isdisjoint(get_account_permissions(account)):
            return Response(denied, status=403)
        if data is None:
            return Response({'code': 404, 'msg': '加购退款方案不存在'}, status=404)
        return Response({'code': 0, 'data': data})


class StaffAddonRefundExecuteView(APIView):
    permission_classes = [IsConsoleUser]

    @protect_addon_refund
    @transaction.atomic
    def post(self, request, order_id, payment_id, proposal_id):
        if 'order:refund' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无权执行退款'}, status=403)
        actor = current_refund_staff(request.account) if settings.WALLET_BOOK_WRITE_GATE_ENABLED else request.account
        from .addon_refund_execution import execute
        refund, execution_income = execute(order_id, payment_id, proposal_id, operator=actor,
                                           legacy_operator=request.legacy_user)
        from console.models import AdminAuditLog
        if not AdminAuditLog.objects.filter(resource='addon-refund', object_id=str(refund.pk)).exists():
            AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=actor,
                operator_name=(actor.nickname or actor.username)[:150], method='POST',
                path=request.path[:255], resource='addon-refund', object_id=str(refund.pk),
                request_body={'order_id': order_id, 'payment_id': payment_id, 'proposal_id': proposal_id,
                              'amount': refund.amount}, status_code=200)
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': _data(refund.proposal, account=actor,
            execution_income=execution_income, include_execution_receipt=True)})
