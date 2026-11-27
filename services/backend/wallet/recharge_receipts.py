"""Recover an actual admin recharge without posting its funds twice."""
import hashlib
import json

from django.db.models import Q

from stores.db import transaction
from .models import IdempotencyKey, RechargeRecord, Transaction
from .services import DERIVED_KEY_PREFIX, claim_fund_write, normalize_request_id


ORIGINAL_RECEIPT = 'ADMIN_RECHARGE_V1'
REPLAYED_RECEIPT = 'ADMIN_RECHARGE_RECEIPT_REPLAY_V1'


class RechargeReplayError(ValueError):
    pass


def _fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def fingerprints(data, proof):
    fields = ('account_id', 'user_id', 'amount', 'gift_amount', 'trade_no', 'remark', 'bonus_version')
    payload = {field: '' if data.get(field) is None else str(data.get(field)).strip() for field in fields}
    payload['trade_no'] = payload['trade_no'].casefold()
    if proof:
        digest = hashlib.sha256()
        try:
            for chunk in proof.chunks():
                digest.update(chunk)
        finally:
            proof.seek(0)
        payload['proof_sha256'] = digest.hexdigest()
    else:
        payload['proof_sha256'] = ''
    request_fingerprint = _fingerprint(payload)
    del payload['bonus_version'], payload['remark']
    return request_fingerprint, _fingerprint(payload)


def receipt_key(trade_no):
    normalized = trade_no.strip().casefold()
    return hashlib.sha256(normalized.encode()).hexdigest() if normalized else None


def _records():
    return RechargeRecord.objects.select_related('recharge_tx__wallet', 'gift_tx', 'gift_approval')


def _verify_receipt_key(record, signature):
    if (not record or not record.receipt_key or record.receipt_key != receipt_key(record.trade_no)
            or record.receipt_fingerprint != signature):
        raise RechargeReplayError('该收款流水已登记，凭证内容不一致或原记录待核对')


def find(actor, key, signatures, *, lock=False):
    request_fingerprint, receipt_fingerprint = signatures
    normalized = normalize_request_id(key)
    if not normalized or normalized.startswith(DERIVED_KEY_PREFIX):
        return None
    query = IdempotencyKey.objects.filter(account=actor, request_id=normalized)
    if lock:
        query = query.select_for_update()
    receipt = query.first()
    if not receipt:
        return None
    if receipt.scope != 'admin.recharge' or receipt.request_fingerprint != request_fingerprint:
        raise RechargeReplayError('请求编号已用于其他操作或充值内容不同')
    saved = receipt.response
    if (not isinstance(saved, dict) or saved.get('kind') not in (ORIGINAL_RECEIPT, REPLAYED_RECEIPT)
            or type(saved.get('record_id')) is not int):
        raise RechargeReplayError('原充值结果缺少可核对的回执')
    records = _records().filter(pk=saved['record_id'])
    if saved['kind'] == ORIGINAL_RECEIPT:
        records = records.filter(operator_account=actor)
    record = records.first()
    if saved['kind'] == REPLAYED_RECEIPT or (record and record.receipt_fingerprint):
        _verify_receipt_key(record, receipt_fingerprint)
    return _verify_record(record)


def restore_by_receipt(actor, key, trade_no, signatures):
    if not trade_no or len(trade_no) > 64:
        return None
    digest = receipt_key(trade_no)
    matches = list(_records().filter(Q(receipt_key=digest) | Q(trade_no__iexact=trade_no)).order_by()[:2])
    if not matches:
        return None
    if len(matches) != 1 or matches[0].receipt_key != digest:
        raise RechargeReplayError('该收款流水有冲突记录，请先核对')
    record = matches[0]
    request_fingerprint, receipt_fingerprint = signatures
    _verify_receipt_key(record, receipt_fingerprint)
    _verify_record(record)
    with transaction.atomic():
        allowed, reason = claim_fund_write(account=actor, request_id=key, scope='admin.recharge')
        if not allowed:
            prior = find(actor, key, signatures)
            if prior and prior.pk == record.pk:
                return prior
            raise RechargeReplayError(reason)
        save(actor, key, request_fingerprint, record, kind=REPLAYED_RECEIPT)
    return record


def _verify_record(record):
    tx = record.recharge_tx if record else None
    if (not record or not record.operator_account_id or not tx or tx.wallet.account_id != record.account_id
            or (record.user_id is not None and tx.wallet.user_id != record.user_id) or tx.tx_type != Transaction.TxType.TOPUP
            or tx.operator_account_id != record.operator_account_id or tx.amount != record.amount
            or tx.status != Transaction.Status.SUCCESS or tx.reversal_of_id
            or tx.reversals.exists() or tx.balance_after != tx.balance_before + tx.amount):
        raise RechargeReplayError('原充值本金流水待核对')
    from .models import RechargeGiftApproval
    approval = getattr(record, 'gift_approval', None)
    if approval:
        from .recharge_approval import RechargeApprovalError, _verify_original, _verify_completed
        try:
            _verify_original(record, approval, tx.wallet)
            if approval.status == RechargeGiftApproval.Status.PENDING:
                if record.gift_amount or record.gift_tx_id:
                    raise RechargeApprovalError('待审批赠送不应提前到账')
            else:
                _verify_completed(record, approval, tx.wallet)
        except RechargeApprovalError as exc:
            raise RechargeReplayError(str(exc)) from exc
    else:
        gift = record.gift_tx
        snapshot = record.bonus_snapshot
        if (not isinstance(snapshot, dict) or snapshot.get('amount') != record.amount
                or snapshot.get('gift_amount') != record.gift_amount
                or (not record.gift_amount and gift)
                or (record.gift_amount and (not gift or gift.wallet_id != tx.wallet_id
                    or gift.tx_type != Transaction.TxType.GIFT or gift.status != Transaction.Status.SUCCESS
                    or gift.amount != record.gift_amount or gift.operator_account_id != record.operator_account_id
                    or gift.reversal_of_id or gift.reversals.exists()
                    or gift.balance_after != gift.balance_before + gift.amount))):
            raise RechargeReplayError('原充值赠送流水待核对')
    return record


def save(actor, key, signature, record, *, kind=ORIGINAL_RECEIPT):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('充值回执必须在原资金事务内保存')
    changed = IdempotencyKey.objects.filter(account=actor, request_id=normalize_request_id(key),
        scope='admin.recharge', response__isnull=True).update(
            request_fingerprint=signature, response={'kind': kind, 'record_id': record.pk})
    if changed != 1:
        raise RechargeReplayError('充值请求与原资金回执不一致')
