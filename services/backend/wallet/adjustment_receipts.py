"""Persist and recover an adjustment from the actual posted transaction."""
import hashlib
import json

from .models import IdempotencyKey, Transaction
from .money import coin_amount_limit
from .services import DERIVED_KEY_PREFIX, normalize_request_id

SCOPE = 'admin.adjust'
BALANCE_FIELDS = ('balance', 'frozen_amount', 'total_recharge', 'total_gift')


class AdjustmentReceiptError(ValueError):
    pass


def adjustment_fingerprint(wallet_id, amount, kind, remark, units):
    intent = [str(wallet_id), amount, kind, remark, units]
    return hashlib.sha256(json.dumps(intent, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def find_adjustment_receipt(actor, key, fingerprint, wallet_id, amount, remark, units, *, lock=False):
    key = normalize_request_id(key)
    if not key or key.startswith(DERIVED_KEY_PREFIX):
        return None
    receipts = IdempotencyKey.objects.filter(account=actor, request_id=key)
    if lock:
        receipts = receipts.select_for_update()
    receipt = receipts.first()
    if receipt is None:
        return None
    if receipt.scope != SCOPE:
        raise AdjustmentReceiptError('该请求编号已使用或原调账内容不同')
    if not receipt.request_fingerprint:
        raise AdjustmentReceiptError('原调账未保存可核对回执，请核查流水')
    if receipt.request_fingerprint != fingerprint:
        raise AdjustmentReceiptError('该请求编号已使用或原调账内容不同')
    result = receipt.response
    limit = coin_amount_limit(units)
    if (not isinstance(result, dict) or str(result.get('id')) != str(wallet_id)
            or result.get('coin_units_per_coin') != units
            or type(result.get('transaction_id')) is not int
            or any(type(result.get(field)) is not int or not 0 <= result[field] <= limit for field in BALANCE_FIELDS)):
        raise AdjustmentReceiptError('原调账回执待核对')
    tx = Transaction.objects.filter(pk=result['transaction_id'], wallet_id=wallet_id, operator_account=actor,
        tx_type=Transaction.TxType.ADJUST, status=Transaction.Status.SUCCESS, amount=amount, remark=remark,
        coin_units_per_coin=units, reversal_of__isnull=True).first()
    if not tx or tx.balance_after != result['balance'] or tx.balance_before + tx.amount != tx.balance_after:
        raise AdjustmentReceiptError('原调账流水待核对')
    return result


def save_adjustment_receipt(actor, key, fingerprint, wallet, tx):
    result = {
        'id': wallet.pk, 'transaction_id': tx.pk, 'coin_units_per_coin': tx.coin_units_per_coin,
        **{field: getattr(wallet, field) for field in BALANCE_FIELDS},
    }
    changed = IdempotencyKey.objects.filter(account=actor, request_id=normalize_request_id(key),
        scope=SCOPE, response__isnull=True).update(request_fingerprint=fingerprint, response=result)
    if changed != 1:
        raise AdjustmentReceiptError('调账请求与回执不一致')
    return result
