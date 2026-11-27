"""Full recovery of a first precise gift while its original income is frozen."""
from datetime import timedelta
import hashlib
import json

from django.core import signing
from django.db.models import Sum

from stores.context import current_store
from wallet.income import _require_freeze_clock, valid_freeze_transaction
from wallet.models import IncomeHold, Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.settlement_clocks import SettlementClockError, sample

from .gift_wallet_evidence import precise_gift_posting
from .refunds import PLAN_SALT, RefundError, parse_refund_amount


def _original_amount(order):
    return convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def original_order_amount(order, requested):
    """The refund intent is in hundredths and the order header retains tenths."""
    original = _original_amount(order)
    if parse_refund_amount(requested, original) != original:
        raise RefundError('当前百分位礼物仅支持首笔全额退款', code='REFUND_INVALID_AMOUNT')
    return order.amount


def build_plan(order, requested, *, lock=False, draft_refund_id=None):
    from club_accounts.models import ClubAccount
    from engagement.confirmation import refund_within_aftersale_window
    from users.models import EscortProfile
    from .models import Order

    amount = _original_amount(order)
    original_order_amount(order, requested)
    # A transition may already have set CANCELLED on its in-memory instance.
    original = Order.objects.get(pk=order.pk) if draft_refund_id else order
    proof = precise_gift_posting(original, draft_refund_id=draft_refund_id)
    if (not proof or not current_store() or proof.income.amount <= 0
            or original.transactions.filter(status=Transaction.Status.SUCCESS,
                tx_type__in=[Transaction.TxType.EARNINGS_RELEASE, Transaction.TxType.DEPOSIT,
                            Transaction.TxType.DEPOSIT_INCOME]).exists()):
        raise RefundError('原礼物分账或收益冻结待核对', code='REFUND_LEDGER_INCOMPLETE')
    # Keep the existing refund lock order: owner wallet, profile, provider
    # wallet, store wallet and then the original income hold.
    credits = [proof.income] + ([proof.shop] if proof.shop else [])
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
    if not ClubAccount.objects.filter(pk=original.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
            license_membership_active=True, business_cycle=original.gift_provider_business_cycle).exists():
        raise RefundError('收礼陪玩业务周期待核对', code='REFUND_INCOME_CYCLE_REVIEW')
    holds = IncomeHold.objects.filter(income_transaction=proof.income).select_related('freeze_transaction', 'income_transaction')
    hold = (holds.select_for_update() if lock else holds).first()
    hours = max(original.gift_aftersale_hours, original.gift_freeze_hours)
    provider_wallet = wallets[proof.income.wallet_id]
    if (not hold or not hours or hold.wallet_id != provider_wallet.pk or hold.amount != proof.income.amount
            or hold.account_business_cycle != original.gift_provider_business_cycle
            or hold.recovered_amount or hold.cancelled_at or hold.released_at or hold.release_transaction_id
            or hold.release_at != original.completed_at + timedelta(hours=hours)
            or provider_wallet.frozen_amount < hold.amount or not valid_freeze_transaction(hold)
            or hold.freeze_transaction.reversals.exists()):
        raise RefundError('须核对本笔礼物仍全额冻结的原凭证', code='REFUND_LEDGER_INCOMPLETE')
    try:
        clock = sample(fresh=lock)
        _require_freeze_clock(hold, clock)
    except SettlementClockError as exc:
        raise RefundError(str(exc), code='REFUND_LEDGER_INCOMPLETE') from exc

    deposit_pool = 0
    if proof.shop:
        grouped = Transaction.objects.filter(wallet_id=proof.shop.wallet_id,
            tx_type=Transaction.TxType.DEPOSIT_INCOME, status=Transaction.Status.SUCCESS
        ).order_by().values('coin_units_per_coin').annotate(total=Sum('amount'))
        deposit_pool = max(0, sum(convert_coin_units(entry['total'], entry['coin_units_per_coin'], COIN_HUNDREDTHS)
                                  for entry in grouped))
    recoveries = []
    shortfalls = []
    for credit in credits:
        wallet = wallets[credit.wallet_id]
        held = hold.amount if credit.pk == proof.income.pk else 0
        protected = deposit_pool if credit.pk != proof.income.pk else 0
        required = credit.amount - held
        available = max(0, wallet.balance - protected)
        item = {'wallet_id': wallet.pk, 'account_id': wallet.account_id, 'role': 'PROVIDER' if held else 'PLATFORM',
                'income_amount': credit.amount, 'held_amount': held, 'deposit_amount': 0,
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
    fingerprint = hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()
    signed = {'order_id': order.pk, 'store': current_store().slug, 'coin_units_per_coin': COIN_HUNDREDTHS,
              'refund_amount': amount, 'fingerprint': fingerprint}
    public = {'order_id': order.pk, 'coin_units_per_coin': COIN_HUNDREDTHS, 'is_settled': True, 'eligible': eligible,
              'original_amount': amount, 'refunded_amount': 0, 'remaining_amount': amount, 'refund_amount': amount,
              'remaining_after_refund': 0, 'full_refund': True, 'recovery_total': amount, 'referral_store_funding': 0,
              'recoveries': recoveries, 'shortfalls': shortfalls,
              'plan_token': signing.dumps(signed, salt=PLAN_SALT, compress=True)}
    return public, {'wallets': wallets, 'credits': credits, 'deltas': {entry.pk: entry.amount for entry in credits},
                    'hold_freezes': [(hold, hold.freeze_transaction, hold.amount)], 'deposit_pairs': [],
                    'referral_funding': None, 'fingerprint': fingerprint, 'signed': signed}


def posted_gift_refund(order, refund):
    """Prove the original gift and every original reversal of this full receipt."""
    effects = refund.benefit_effects
    payment = refund.customer_transaction
    proof = precise_gift_posting(order, posted_refund=refund)
    if (not proof or refund.order_id != order.pk or not refund.plan_fingerprint
            or refund.amount != order.amount or refund.recovered_amount != order.amount
            or not isinstance(effects, dict) or effects.get('wallet_coin_units_per_coin') != COIN_HUNDREDTHS
            or not payment or payment.order_id != order.pk or payment.wallet_id != proof.payment.wallet_id
            or payment.tx_type != Transaction.TxType.REFUND or payment.status != Transaction.Status.SUCCESS
            or payment.amount != -proof.payment.amount or payment.coin_units_per_coin != COIN_HUNDREDTHS
            or payment.balance_before + payment.amount != payment.balance_after
            or payment.reversal_of_id or payment.reversals.exists()
            or (payment.operator_account_id, payment.operator_id) != (refund.operator_account_id, refund.operator_id)):
        return None
    hold = IncomeHold.objects.filter(income_transaction=proof.income).select_related('freeze_transaction', 'income_transaction').first()
    if (not hold or not hold.cancelled_at or hold.cancelled_by_refund_id != refund.pk or hold.released_at
            or hold.release_transaction_id or hold.amount != proof.income.amount or hold.recovered_amount != hold.amount
            or hold.account_business_cycle != order.gift_provider_business_cycle
            or hold.release_at != order.completed_at + timedelta(hours=max(order.gift_aftersale_hours, order.gift_freeze_hours))
            or not valid_freeze_transaction(hold)):
        return None
    expected = {proof.income.pk: (proof.income, -proof.income.amount, 'INCOME'),
                hold.freeze_transaction_id: (hold.freeze_transaction, hold.amount, 'HOLD')}
    if proof.shop:
        expected[proof.shop.pk] = (proof.shop, -proof.shop.amount, 'COMMISSION')
    lines = list(refund.recovery_lines.select_related('reversal_transaction'))
    if set(expected) != {line.original_transaction_id for line in lines}:
        return None
    for line in lines:
        original, amount, source = expected[line.original_transaction_id]
        tx = line.reversal_transaction
        if (line.amount != amount or line.source != source or line.wallet_id != original.wallet_id
                or tx.order_id != order.pk or tx.wallet_id != original.wallet_id
                or tx.reversal_of_id != original.pk or tx.tx_type != original.tx_type
                or tx.status != Transaction.Status.SUCCESS or tx.coin_units_per_coin != COIN_HUNDREDTHS
                or tx.amount != amount or tx.balance_before + tx.amount != tx.balance_after
                or (tx.operator_account_id, tx.operator_id) != (refund.operator_account_id, refund.operator_id)
                or tx.reversals.exists() or original.reversals.exclude(pk=tx.pk).exists()):
            return None
    return proof
