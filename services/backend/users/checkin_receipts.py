"""Recover a dated check-in or makeup reward from the store ledger."""
from rest_framework.exceptions import APIException

from orders.refunds import request_fingerprint
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import CheckinRecord


SCOPE = 'boss.checkin'


class CheckinReceiptConflict(APIException):
    status_code = 409
    default_code = 'CHECKIN_RECEIPT_CONFLICT'


def fingerprint(account, date, is_makeup):
    return request_fingerprint(date.isoformat(), '', [account.business_cycle, is_makeup])


def find(account, key, signature, expected_date, is_makeup, *, lock=False):
    receipts = IdempotencyKey.objects.filter(account=account, request_id=key)
    if lock:
        receipts = receipts.select_for_update()
    receipt = receipts.first()
    if not receipt:
        return None
    if receipt.scope != SCOPE or receipt.request_fingerprint != signature:
        raise CheckinReceiptConflict('请求编号已用于其他签到内容')
    result = receipt.response
    if (not isinstance(result, dict) or type(result.get('record_id')) is not int
            or result.get('account_business_cycle') != account.business_cycle):
        raise CheckinReceiptConflict('原签到回执待核对')
    record = CheckinRecord.objects.select_related('reward_transaction__wallet').filter(
        pk=result['record_id'], account=account, checkin_date=expected_date, is_makeup=is_makeup).first()
    units = result.get('coin_units_per_coin')
    if not record or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise CheckinReceiptConflict('原签到记录待核对')
    amount = convert_coin_units(record.reward_amount, LEGACY_COIN_UNITS, units)
    if (amount < 0 or result.get('reward_amount') != amount or result.get('checkin_date') != expected_date.isoformat()
            or result.get('is_makeup') is not is_makeup or result.get('seq_in_month') != record.seq_in_month):
        raise CheckinReceiptConflict('原签到金额或日期待核对')
    credit = record.reward_transaction
    if amount > 0:
        if (not credit or credit.wallet.account_id != account.pk or credit.order_id is not None
                or credit.tx_type != Transaction.TxType.REWARD or credit.status != Transaction.Status.SUCCESS
                or (credit.amount, credit.coin_units_per_coin, credit.balance_after) != (amount, units, result.get('balance'))
                or credit.balance_before + credit.amount != credit.balance_after or credit.reversal_of_id
                or credit.remark != f'月度签到礼物：{record.gift_name}' or credit.reversals.exists()):
            raise CheckinReceiptConflict('原签到奖励流水待核对')
    elif credit:
        raise CheckinReceiptConflict('原签到零额记录待核对')
    return result


def save(account, key, signature, result):
    changed = IdempotencyKey.objects.filter(account=account, request_id=key, scope=SCOPE,
        response__isnull=True).update(response=result, request_fingerprint=signature)
    if changed != 1:
        raise CheckinReceiptConflict('原签到请求和入账不一致')
