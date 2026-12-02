"""Cash provenance for closure returns; funding classifications are not receipts."""
from __future__ import annotations

from collections import defaultdict
import re

from django.db.models import Q, Sum
from django.utils.dateparse import parse_datetime

from engagement.models import PointFundingLot
from stores.context import current_database, current_store

from .models import ClosureReturnCase, ClosureReturnLot, RechargeGiftApproval, RechargeRecord, Transaction
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .recharge_receipts import receipt_key
from .wechat_recharge_models import WeChatRechargeIntent


RECHARGE_KEY = re.compile(r'recharge:([1-9][0-9]*)')
CASH_LOT_KINDS = (PointFundingLot.Kind.PREPAID, PointFundingLot.Kind.RECHARGE)


def _reason(code):
    return None, code


def _cash_receipt_error(record, wechat_receipt, *, refund_observed_after):
    trade_no = (record.trade_no or '').strip()
    if not trade_no or (wechat_receipt is None and not record.proof_image):
        return 'CASH_RECEIPT_MISSING'
    if record.receipt_key != receipt_key(trade_no):
        return 'CASH_RECEIPT_MISMATCH'

    if wechat_receipt is None:
        # A known WeChat payment or refund must be reconciled to its own posting.
        if WeChatRechargeIntent.objects.filter(
            Q(channel_receipt__transaction_id__iexact=trade_no) | Q(refund_transaction_id__iexact=trade_no),
        ).exists():
            return 'CASH_RECEIPT_MISMATCH'
        return None

    intent = wechat_receipt.intent
    from .wechat_recharge_posting import _verify_posted, _verify_receipt, verified_refund_observation

    try:
        if intent.refund_observation or intent.refund_transaction_id:
            if refund_observed_after is None or intent.refund_transaction_id != wechat_receipt.transaction_id:
                return 'CASH_RECEIPT_MISMATCH'
            facts = verified_refund_observation(intent)
            if (not facts or not refund_observed_after < parse_datetime(facts['checked_at'])
                    <= parse_datetime(facts['trade_checked_at'])):
                return 'CASH_RECEIPT_MISMATCH'
        if (hasattr(wechat_receipt, 'closure_refund')
                or wechat_receipt.external_refunds.exists() or wechat_receipt.refund_requests.exists()):
            return 'CASH_RECEIPT_MISMATCH'
        _verify_receipt(wechat_receipt)
        _verify_posted(record, wechat_receipt)
    except (ValueError, KeyError, TypeError):
        return 'CASH_RECEIPT_MISMATCH'
    return None


def _record_for_lot(account, lot, business_cycle, *, refund_observed_after):
    match = RECHARGE_KEY.fullmatch(lot.source_key or '')
    if match is None:
        return _reason('CASH_SOURCE_UNVERIFIED')
    record = RechargeRecord.objects.select_related(
        'recharge_tx__wallet', 'gift_tx__wallet', 'gift_approval',
        'wechat_receipt__intent', 'wechat_receipt__closure_refund',
    ).filter(pk=int(match.group(1)), account=account).first()
    if record is None:
        return _reason('CASH_SOURCE_UNVERIFIED')
    if record.account_business_cycle != business_cycle:
        return _reason('CASH_CYCLE_MISMATCH')
    wechat_receipt = getattr(record, 'wechat_receipt', None)
    if wechat_receipt is not None and (
        not current_store() or account._state.db != current_database() or lot._state.db != current_database()
    ):
        return _reason('CASH_SOURCE_UNVERIFIED')
    if error := _cash_receipt_error(record, wechat_receipt, refund_observed_after=refund_observed_after):
        return _reason(error)
    tx = record.recharge_tx
    if (tx is None or tx.wallet.account_id != account.pk or tx.tx_type != Transaction.TxType.TOPUP
            or tx.status != Transaction.Status.SUCCESS or record.amount <= 0 or tx.amount != record.amount
            or record.paid_fen is None
            or tx.order_id is not None or tx.reversal_of_id is not None or tx.reversals.exists()
            or tx.balance_after != tx.balance_before + tx.amount or tx.created_at < record.created_at
            or RechargeRecord.objects.filter(recharge_tx_id=tx.pk).count() != 1):
        return _reason('CASH_TRANSACTION_INVALID')
    snapshot = record.bonus_snapshot
    if (not isinstance(snapshot, dict) or snapshot.get('amount') != record.amount
            or snapshot.get('coin_units_per_coin', LEGACY_COIN_UNITS) != tx.coin_units_per_coin
            or snapshot.get('gift_amount') != (record.gift_approval.standard_amount
                                               if hasattr(record, 'gift_approval') else record.gift_amount)):
        return _reason('CASH_TERMS_MISMATCH')
    try:
        approval = record.gift_approval
    except RechargeGiftApproval.DoesNotExist:
        approval = None
    if approval is not None:
        from .recharge_approval import RechargeApprovalError, _verify_completed, _verify_original
        if lot.kind != PointFundingLot.Kind.PREPAID or approval.status not in (
                RechargeGiftApproval.Status.PENDING, RechargeGiftApproval.Status.APPROVED,
                RechargeGiftApproval.Status.REJECTED):
            return _reason('CASH_GIFT_EVIDENCE_INVALID')
        try:
            _verify_original(record, approval, tx.wallet)
            if approval.status == RechargeGiftApproval.Status.PENDING:
                if record.gift_amount or record.gift_tx_id:
                    return _reason('CASH_GIFT_EVIDENCE_INVALID')
            else:
                _verify_completed(record, approval, tx.wallet)
        except RechargeApprovalError:
            return _reason('CASH_GIFT_EVIDENCE_INVALID')
    else:
        if lot.kind != PointFundingLot.Kind.RECHARGE:
            return _reason('CASH_SOURCE_UNVERIFIED')
        gift = record.gift_tx
        if record.gift_amount:
            if (gift is None or gift.wallet_id != tx.wallet_id or gift.tx_type != Transaction.TxType.GIFT
                    or gift.status != Transaction.Status.SUCCESS or gift.amount != record.gift_amount
                    or gift.coin_units_per_coin != tx.coin_units_per_coin
                    or gift.order_id is not None or gift.reversal_of_id is not None or gift.reversals.exists()
                    or gift.balance_after != gift.balance_before + gift.amount):
                return _reason('CASH_GIFT_EVIDENCE_INVALID')
        elif gift is not None:
            return _reason('CASH_GIFT_EVIDENCE_INVALID')
    return (record, approval), None


def verified_source_balances(account, lots, *, business_cycle=None,
                             snapshot_principal_hundredths=None, units=LEGACY_COIN_UNITS,
                             refund_observed_after=None):
    """Return known source amounts and independent blocking reasons.

    Any unproved positive source makes all cash-source totals unknown. Dedicated
    gift/compensation lots remain non-cash facts, never inferred cash principal.
    Cash and WeChat lots each require their own original receipt and posting.
    Only original freeze history supplies a time for comparing later signed observations.
    """
    if business_cycle is None:
        business_cycle = account.business_cycle
    snapshot_principal_hundredths = snapshot_principal_hundredths or {}
    values = {'PREPAID': 0, 'GIFT': 0, 'COMPENSATION': 0}
    reasons = []
    unknown = False
    cash_lot_ids = [lot.pk for lot in lots if lot.kind in CASH_LOT_KINDS]
    returned_or_frozen = defaultdict(int)
    captures = (
        ClosureReturnLot.objects.filter(
            source_lot_id__in=cash_lot_ids,
            case__status__in=[ClosureReturnCase.Status.FROZEN, ClosureReturnCase.Status.PAID,
                              ClosureReturnCase.Status.TAIL_SETTLED],
        ).order_by().values('source_lot_id', 'case__coin_units_per_coin').annotate(amount=Sum('principal_units'))
    )
    for row in captures:
        returned_or_frozen[row['source_lot_id']] += convert_coin_units(
            row['amount'], row['case__coin_units_per_coin'], COIN_HUNDREDTHS,
        )
    for lot in lots:
        amount = convert_coin_units(lot.remaining, lot.coin_units_per_coin, COIN_HUNDREDTHS)
        if lot.kind == PointFundingLot.Kind.GIFT:
            values['GIFT'] += amount
            continue
        if lot.kind == PointFundingLot.Kind.COMPENSATION:
            values['COMPENSATION'] += amount
            continue
        if lot.kind not in CASH_LOT_KINDS:
            unknown = True
            reasons.append('UNRECOGNIZED_FUNDING_SOURCE')
            continue
        evidence, error = _record_for_lot(account, lot, business_cycle, refund_observed_after=refund_observed_after)
        if error:
            unknown = True
            reasons.append(error)
            continue
        record, approval = evidence
        principal = amount
        gift = 0
        if lot.kind == PointFundingLot.Kind.RECHARGE:
            if type(lot.gift_remaining) is not int or not 0 <= lot.gift_remaining <= lot.remaining:
                unknown = True
                reasons.append('UNKNOWN_RECHARGE_SPLIT')
                continue
            gift = convert_coin_units(lot.gift_remaining, lot.coin_units_per_coin, COIN_HUNDREDTHS)
            principal -= gift
        elif lot.gift_remaining not in (None, 0):
            unknown = True
            reasons.append('CASH_LOT_KIND_MISMATCH')
            continue
        principal_required = max(snapshot_principal_hundredths.get(lot.pk, 0), principal + returned_or_frozen[lot.pk])
        receipt_units = record.recharge_tx.coin_units_per_coin
        if (gift > convert_coin_units(record.gift_amount, receipt_units, COIN_HUNDREDTHS)
                or principal_required > convert_coin_units(record.amount, receipt_units, COIN_HUNDREDTHS)):
            unknown = True
            reasons.append('CASH_LOT_AMOUNT_INVALID')
            continue
        if approval is not None and approval.status == RechargeGiftApproval.Status.PENDING:
            reasons.append('PENDING_GIFT_APPROVAL')
        values['GIFT'] += gift
        values['PREPAID'] += principal
    if unknown:
        return {'PREPAID': None, 'GIFT': None, 'COMPENSATION': None}, False, list(dict.fromkeys(reasons))
    try:
        return ({kind: convert_coin_units(amount, COIN_HUNDREDTHS, units) for kind, amount in values.items()},
                True, list(dict.fromkeys(reasons)))
    except ValueError:
        return dict.fromkeys(values), False, ['FUNDING_UNIT_MISMATCH']
