"""Recover precise gift payments while the original income is frozen."""
from dataclasses import replace
from datetime import timedelta
import hashlib
import json

from django.core import signing
from django.db.models import Sum
from stores.context import current_store
from wallet.deposit_amounts import deposit_pool_balance
from wallet.income import _require_freeze_clock, valid_freeze_transaction, valid_release_transaction
from wallet.models import IncomeHold, Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.settlement_clocks import SettlementClockError, receipt, sample, valid_evidence

from .gift_wallet_evidence import (GIFT_REFUND_CUTOVER, GiftRecovery, gift_source_evidence, gift_wallet_units, precise_gift_history,
                                   precise_gift_posting)
from .refunds import PLAN_SALT, RefundError, parse_refund_amount, proportional_targets


def _original_amount(order):
    return convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def original_order_amount(order, requested):
    """The refund intent is in hundredths and the order header retains tenths."""
    if requested is None:
        return None
    try:
        return convert_coin_units(parse_refund_amount(requested, _original_amount(order)),
                                  COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
    except ValueError as exc:
        raise RefundError('礼物退款金额无法按原成交单位核对', code='REFUND_INVALID_AMOUNT') from exc


def _credit_deltas(credits, prior, amount):
    weights = {entry.pk: entry.amount for entry in credits}
    before, after = proportional_targets(weights, prior), proportional_targets(weights, prior + amount)
    return {key: after[key] - before[key] for key in weights}


def _freeze_receipt(order, proof, hold):
    row = receipt(order, 'HOLD', hold.pk, 'FREEZE')
    if (not row or not valid_evidence(row.clock_evidence, row.observed_at) or row.deadline_at != hold.release_at
            or not order.completed_at <= order.created_at <= proof.payment.created_at <= proof.income.created_at
                   <= hold.created_at <= hold.freeze_transaction.created_at <= row.created_at):
        return None
    return row


def _case_episode(case):
    if not isinstance(case.history, list) or any(not isinstance(row, dict) for row in case.history):
        return []
    return [row for row in case.history if row.get('created_at') == case.created_at.isoformat()
            and row.get('client_request_id') == case.client_request_id and row.get('reason') == case.reason
            and not any(row.get(key) for key in ('addon_payment_id', 'affected_provider_account_ids', 'affected_segment_ids'))]


def build_plan(order, requested, *, lock=False, draft_refund_id=None, gift_case_id=None):
    from club_accounts.models import ClubAccount
    from engagement.confirmation import refund_within_aftersale_window
    from users.models import EscortProfile
    from .models import Order

    # A transition may already have set CANCELLED on its in-memory instance.
    original = Order.objects.get(pk=order.pk) if draft_refund_id else order
    legacy = gift_wallet_units(original) == LEGACY_COIN_UNITS
    if legacy:
        proof = precise_gift_posting(original, draft_refund_id=draft_refund_id, allow_legacy=True)
        if proof and requested is not None:
            requested = convert_coin_units(parse_refund_amount(requested, original.amount), LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    else:
        proof = precise_gift_history(original, draft_refund_id=draft_refund_id)
    if (not proof or not current_store() or proof.income.amount <= 0
            or original.transactions.filter(status=Transaction.Status.SUCCESS,
                tx_type__in=[Transaction.TxType.EARNINGS_RELEASE, Transaction.TxType.DEPOSIT,
                            Transaction.TxType.DEPOSIT_INCOME]).exists()):
        raise RefundError('原礼物分账或收益冻结待核对', code='REFUND_LEDGER_INCOMPLETE')
    paid = _original_amount(original)
    prior = sum(row.provider_amount + row.shop_amount for row in proof.recoveries)
    remaining = paid - prior
    amount = parse_refund_amount(requested, remaining)
    if legacy and amount != paid:
        raise RefundError('跨单位旧礼物目前须按原凭证全退', code='REFUND_INVALID_AMOUNT')
    if not amount or (amount < remaining and amount % COIN_HUNDREDTHS):
        raise RefundError('礼物部分退款须按整数店币，最后全退补齐原付款', code='REFUND_INVALID_AMOUNT')
    # Keep the existing refund lock order: owner wallet, profile, provider
    # wallet, store wallet and then the original income hold.
    credits = [proof.income] + ([proof.shop] if proof.shop else [])
    deltas = ({entry.pk: convert_coin_units(entry.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) for entry in credits}
              if legacy else _credit_deltas(credits, prior, amount))
    wallet_ids = [proof.payment.wallet_id, *[entry.wallet_id for entry in credits]]
    if len(set(wallet_ids)) != len(wallet_ids):
        raise RefundError('原礼物收付款钱包归属待核对', code='REFUND_LEDGER_INCOMPLETE')
    wallets = {}
    for key in wallet_ids:
        if lock and key == proof.income.wallet_id and not EscortProfile.objects.select_for_update().filter(
                account_id=original.provider_account_id, user_id=original.provider_id).exists():
            raise RefundError('收礼陪玩资料归属待核对', code='REFUND_LEDGER_INCOMPLETE')
        queryset = Wallet.objects.select_for_update() if lock else Wallet.objects.all()
        wallets[key] = queryset.get(pk=key)
    if any(row.coin_units_per_coin != COIN_HUNDREDTHS for row in wallets.values()):
        raise RefundError('原礼物收付款钱包单位待核对', code='REFUND_LEDGER_INCOMPLETE')
    cutover = None
    if legacy:
        from engagement.models import PointFundingLot
        from engagement.confirmation import aftersale_deadline

        buyer = wallets[proof.payment.wallet_id]
        accounts = ClubAccount.objects.select_for_update() if lock else ClubAccount.objects.all()
        if (not buyer.is_active or not accounts.filter(pk=original.customer_account_id,
                account_type=ClubAccount.AccountType.BOSS, business_cycle=original.business_cycle,
                is_active=True, license_membership_active=True).exists()):
            raise RefundError('原送礼老板的业务周期待核对', code='REFUND_LEDGER_INCOMPLETE')
        sources = (list(original.point_allocations.order_by('lot_id').select_for_update().select_related('lot'))
                   if lock else proof.sources)
        source_evidence = gift_source_evidence(sources)
        lots = PointFundingLot.objects.filter(account_id=original.customer_account_id, remaining__gt=0)
        if (source_evidence != gift_source_evidence(proof.sources)
                or any(row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in sources)
                or lots.exclude(coin_units_per_coin=COIN_HUNDREDTHS).exists()
                or (lots.aggregate(total=Sum('remaining'))['total'] or 0) != buyer.balance):
            raise RefundError('原礼物本金分配或当前批次余额待核对', code='REFUND_LEDGER_INCOMPLETE')
        cases = original.aftersales.filter(status='OPEN', created_at__lt=aftersale_deadline(original))
        case = (cases.select_for_update() if lock else cases).first()
        if case:
            episode = _case_episode(case)
            if (case.account_id != original.customer_account_id or case.addon_payment_id or case.resolved_at
                    or case.affected_provider_account_ids or case.affected_segment_ids
                    or not proof.payment.created_at <= case.created_at
                    or len(episode) != 1 or episode[0] != case.history[-1]
                    or episode[0].get('status') != 'OPEN' or episode[0].get('resolved_at')):
                raise RefundError('原礼物售后开启凭证待核对', code='REFUND_LEDGER_INCOMPLETE')
        if lock and gift_case_id != (case.pk if case else None):
            raise RefundError('请从该礼物的原售后工单办理退款', code='REFUND_CASE_REQUIRED')
        cutover = {'original_coin_units_per_coin': LEGACY_COIN_UNITS, 'sources': source_evidence,
                   'case': [case.pk, case.created_at.isoformat(), case.client_request_id] if case else None}
    if not ClubAccount.objects.filter(pk=original.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
            license_membership_active=True, business_cycle=original.gift_provider_business_cycle).exists():
        raise RefundError('收礼陪玩业务周期待核对', code='REFUND_INCOME_CYCLE_REVIEW')
    holds = IncomeHold.objects.filter(income_transaction=proof.income).select_related('freeze_transaction', 'income_transaction')
    hold = (holds.select_for_update() if lock else holds).first()
    hours = max(original.gift_aftersale_hours, original.gift_freeze_hours)
    provider_wallet = wallets[proof.income.wallet_id]
    if (not hold or not hours or hold.wallet_id != provider_wallet.pk or hold.amount != proof.income.amount
            or (legacy and (hold.deposit_amount or hold.initial_deposit_debit_id or hold.initial_deposit_credit_id))
            or hold.account_business_cycle != original.gift_provider_business_cycle
            or hold.recovered_amount != proof.income.amount - proof.provider_net
            or (hold.cancelled_at and proof.provider_net) or hold.released_at or hold.release_transaction_id
            or hold.release_at != original.completed_at + timedelta(hours=hours)
            or provider_wallet.frozen_amount < convert_coin_units(hold.amount - hold.recovered_amount,
                                                                  proof.income.coin_units_per_coin, COIN_HUNDREDTHS)
            or not valid_freeze_transaction(hold)
            or not _freeze_receipt(original, proof, hold)):
        raise RefundError('须核对本笔礼物剩余冻结的原凭证', code='REFUND_LEDGER_INCOMPLETE')
    try:
        clock = sample(fresh=lock)
        _require_freeze_clock(hold, clock)
    except SettlementClockError as exc:
        raise RefundError(str(exc), code='REFUND_LEDGER_INCOMPLETE') from exc

    deposit_pool = max(0, deposit_pool_balance(wallets[proof.shop.wallet_id])) if proof.shop else 0
    recoveries = []
    shortfalls = []
    for credit in credits:
        due = deltas[credit.pk]
        if not due:
            continue
        wallet = wallets[credit.wallet_id]
        provider_credit = credit.pk == proof.income.pk
        held = due if provider_credit else 0
        protected = deposit_pool if credit.pk != proof.income.pk else 0
        required = due - held
        available = max(0, wallet.balance - protected)
        item = {'wallet_id': wallet.pk, 'account_id': wallet.account_id, 'role': 'PROVIDER' if provider_credit else 'PLATFORM',
                'income_amount': due, 'held_amount': held, 'deposit_amount': 0,
                'available_required': required, 'available_balance': available, 'protected_deposit_amount': protected,
                'shortfall': max(0, required - available), 'original_transaction_ids': [credit.pk],
                'source_safe': True, 'explanation': ''}
        recoveries.append(item)
        if item['shortfall']:
            shortfalls.append({'wallet_id': wallet.pk, 'account_id': wallet.account_id, 'required': required,
                               'available': available, 'shortfall': item['shortfall']})
    if wallets[proof.payment.wallet_id].balance + amount > coin_amount_limit(COIN_HUNDREDTHS):
        raise RefundError('退款后老板钱包超过余额范围', code='REFUND_LEDGER_INCOMPLETE')
    eligible = refund_within_aftersale_window(original, now=clock.at) and not shortfalls
    facts = {'store': current_store().slug, 'order': original.pk, 'amount': amount, 'units': COIN_HUNDREDTHS,
             'buyer': (original.customer_account_id, original.business_cycle),
             'recipient': (original.provider_account_id, original.gift_provider_business_cycle),
             'terms': (original.unit_price_snapshot, original.game_rounds, original.commission_rate,
                       original.completed_at, original.gift_aftersale_hours, original.gift_freeze_hours),
             'payment': proof.payment.pk, 'credits': [(entry.pk, entry.amount) for entry in credits],
             'wallets': [(item.pk, item.balance, item.frozen_amount) for item in wallets.values()],
             'hold': (hold.pk, hold.freeze_transaction_id, hold.amount, hold.release_at),
             'recoveries': recoveries}
    if prior or amount != paid:
        facts['prior'] = [(item.refund.pk, item.refund.customer_transaction_id, item.provider_amount, item.shop_amount)
                          for item in proof.recoveries]
    if cutover:
        facts[GIFT_REFUND_CUTOVER] = cutover
    fingerprint = hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()
    signed = {'order_id': order.pk, 'store': current_store().slug, 'coin_units_per_coin': COIN_HUNDREDTHS,
              'refund_amount': amount, 'fingerprint': fingerprint}
    public = {'order_id': order.pk, 'coin_units_per_coin': COIN_HUNDREDTHS, 'is_settled': True, 'eligible': eligible,
              'original_amount': paid, 'refunded_amount': prior, 'remaining_amount': remaining, 'refund_amount': amount,
              'remaining_after_refund': remaining - amount, 'full_refund': amount == remaining,
              'recovery_total': amount, 'referral_store_funding': 0,
              'recoveries': recoveries, 'shortfalls': shortfalls,
              'plan_token': signing.dumps(signed, salt=PLAN_SALT, compress=True)}
    held = deltas[proof.income.pk]
    return public, {'wallets': wallets, 'credits': credits, 'deltas': deltas,
                    'hold_freezes': [(hold, hold.freeze_transaction, held)] if held else [], 'deposit_pairs': [],
                    'referral_funding': None, 'fingerprint': fingerprint, 'signed': signed, 'gift_cutover': cutover}


def verify_refunds(order, refunds):
    legacy = gift_wallet_units(order) == LEGACY_COIN_UNITS
    if legacy:
        if len(refunds) != 1 or refunds[0].amount != order.amount or not isinstance(refunds[0].benefit_effects, dict):
            return None
        cutover = refunds[0].benefit_effects.get(GIFT_REFUND_CUTOVER)
        if not isinstance(cutover, dict) or cutover.get('original_coin_units_per_coin') != LEGACY_COIN_UNITS:
            return None
        from engagement.confirmation import aftersale_deadline
        from .case_wallet_refund import MARKER

        case = refunds[0].benefit_effects.get(MARKER)
        case_identity = ([case.get('case_id'), case.get('case_opened_at'), case.get('case_request_id')]
                         if isinstance(case, dict) else None)
        deadline = aftersale_deadline(order)
        if ('case' not in cutover or cutover['case'] != case_identity
                or not deadline or (case_identity is None and refunds[0].created_at >= deadline)):
            return None
        if case_identity:
            if type(case_identity[0]) is not int or case_identity[0] <= 0:
                return None
            original_case = order.aftersales.filter(pk=case_identity[0], status='REFUNDED',
                account_id=order.customer_account_id, created_at__lt=deadline).first()
            if (not original_case or original_case.addon_payment_id or original_case.affected_provider_account_ids
                    or original_case.affected_segment_ids or not original_case.resolved_at
                    or [original_case.created_at.isoformat(), original_case.client_request_id] != case_identity[1:]
                    or not order.completed_at <= original_case.created_at <= refunds[0].created_at <= original_case.resolved_at
                    or [row.get('status') for row in _case_episode(original_case)] != ['OPEN', 'REFUNDED']):
                return None
    proof = precise_gift_posting(order, posted_refunds=refunds, allow_legacy=legacy)
    if not proof or (legacy and cutover.get('sources') != gift_source_evidence(proof.sources)):
        return None
    hold = IncomeHold.objects.filter(income_transaction=proof.income).select_related(
        'freeze_transaction', 'income_transaction', 'release_transaction').first()
    hours = max(order.gift_aftersale_hours, order.gift_freeze_hours)
    if (not hold or hold.wallet_id != proof.income.wallet_id or hold.amount != proof.income.amount
            or (legacy and (hold.deposit_amount or hold.initial_deposit_debit_id or hold.initial_deposit_credit_id))
            or hold.account_business_cycle != order.gift_provider_business_cycle or not hours
            or hold.release_at != order.completed_at + timedelta(hours=hours) or not valid_freeze_transaction(hold)):
        return None
    if list(order.transactions.filter(tx_type=Transaction.TxType.EARNINGS_FREEZE, reversal_of__isnull=True,
                                      status=Transaction.Status.SUCCESS).values_list('pk', flat=True)) != [hold.freeze_transaction_id]:
        return None
    freeze_receipt = _freeze_receipt(order, proof, hold)
    if not freeze_receipt:
        return None

    credits = [proof.income] + ([proof.shop] if proof.shop else [])
    original_ids = [entry.pk for entry in credits] + [hold.freeze_transaction_id]
    accounted_reversals = set()
    prior = provider_total = 0
    reports = []
    exhausted = None
    previous = max(proof.payment.created_at, hold.freeze_transaction.created_at)
    for refund in refunds:
        effects, payment = refund.benefit_effects, refund.customer_transaction
        amount = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        if (refund.order_id != order.pk or not refund.plan_fingerprint or refund.recovered_amount != refund.amount
                or refund.recovered_coin_units_per_coin != LEGACY_COIN_UNITS
                or not 0 < amount <= _original_amount(order) - prior
                or (amount < _original_amount(order) - prior and amount % COIN_HUNDREDTHS)
                or not isinstance(effects, dict) or effects.get('wallet_coin_units_per_coin') != COIN_HUNDREDTHS
                or not payment or payment.order_id != order.pk or payment.wallet_id != proof.payment.wallet_id
                or payment.tx_type != Transaction.TxType.REFUND or payment.status != Transaction.Status.SUCCESS
                or payment.amount != amount or payment.coin_units_per_coin != COIN_HUNDREDTHS
                or payment.balance_before + payment.amount != payment.balance_after
                or payment.reversal_of_id or payment.reversals.exists()
                or not previous <= refund.created_at <= payment.created_at
                or (payment.operator_account_id, payment.operator_id) != (refund.operator_account_id, refund.operator_id)):
            return None
        deltas = ({entry.pk: convert_coin_units(entry.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) for entry in credits}
                  if legacy else _credit_deltas(credits, prior, amount))
        provider, shop = deltas[proof.income.pk], deltas[proof.shop.pk] if proof.shop else 0
        expected = {}
        if provider:
            expected[proof.income.pk] = (proof.income, -provider, 'INCOME')
            expected[hold.freeze_transaction_id] = (hold.freeze_transaction, provider, 'HOLD')
        if shop:
            expected[proof.shop.pk] = (proof.shop, -shop, 'COMMISSION')
        lines = list(refund.recovery_lines.select_related('reversal_transaction'))
        if len(lines) != len(expected) or set(expected) != {line.original_transaction_id for line in lines}:
            return None
        for line in lines:
            original, delta, source = expected[line.original_transaction_id]
            tx = line.reversal_transaction
            if (line.amount != delta or line.source != source or line.wallet_id != original.wallet_id
                    or tx.order_id != order.pk or tx.wallet_id != original.wallet_id
                    or tx.reversal_of_id != original.pk or tx.tx_type != original.tx_type
                    or tx.status != Transaction.Status.SUCCESS or tx.coin_units_per_coin != COIN_HUNDREDTHS
                    or tx.amount != delta or tx.balance_before + tx.amount != tx.balance_after
                    or not refund.created_at <= tx.created_at <= payment.created_at
                    or (tx.operator_account_id, tx.operator_id) != (refund.operator_account_id, refund.operator_id)
                    or tx.reversals.exists() or tx.pk in accounted_reversals):
                return None
            accounted_reversals.add(tx.pk)
        prior += amount
        provider_total += convert_coin_units(provider, COIN_HUNDREDTHS, proof.income.coin_units_per_coin)
        if provider and provider_total == hold.amount:
            exhausted = refund
        reports.append(GiftRecovery(refund, convert_coin_units(provider, COIN_HUNDREDTHS, proof.income.coin_units_per_coin),
                                    convert_coin_units(shop, COIN_HUNDREDTHS, proof.income.coin_units_per_coin)))
        previous = payment.created_at
    if set(Transaction.objects.filter(reversal_of_id__in=original_ids).values_list('pk', flat=True)) != accounted_reversals:
        return None
    if (provider_total != hold.recovered_amount
            or (hold.cancelled_by_refund_id, bool(hold.cancelled_at)) != (exhausted.pk if exhausted else None, bool(exhausted))
            or (exhausted and not exhausted.created_at <= hold.cancelled_at <= exhausted.customer_transaction.created_at)):
        return None
    releases = list(order.transactions.filter(tx_type=Transaction.TxType.EARNINGS_RELEASE,
                                               status=Transaction.Status.SUCCESS).values_list('pk', flat=True))
    deposits = set(order.transactions.filter(status=Transaction.Status.SUCCESS, tx_type__in=(
        Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME)).values_list('pk', flat=True))
    release_receipt = receipt(order, 'HOLD', hold.pk, 'RELEASE')
    if hold.released_at:
        if (exhausted or releases != [hold.release_transaction_id] or not valid_release_transaction(hold)
                or not release_receipt or not valid_evidence(release_receipt.clock_evidence, release_receipt.observed_at)
                or release_receipt.clock_evidence['database_identity'] != freeze_receipt.clock_evidence['database_identity']
                or release_receipt.deadline_at != hold.release_at or release_receipt.observed_at != hold.released_at
                or hold.release_transaction.coin_units_per_coin != COIN_HUNDREDTHS
                or hold.released_at < hold.release_at or hold.release_transaction.created_at != hold.released_at
                or hold.release_transaction.created_at < previous):
            return None
        from wallet.refund_deposit import verify_gift_release_repayment

        try:
            if deposits != verify_gift_release_repayment(hold):
                return None
        except ValueError:
            return None
    elif hold.release_transaction_id or releases or release_receipt or deposits:
        return None
    return replace(proof, recoveries=tuple(reports))


def posted_gift_refund(order, refund):
    proof = precise_gift_history(order)
    if proof and any(row.refund.pk == refund.pk for row in proof.recoveries):
        return proof
    return None
