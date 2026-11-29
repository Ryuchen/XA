"""Post transfer penalties and recover confirmed financial transfer receipts."""

from django.db import DatabaseError
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions
from stores.db import connection, transaction
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable
from wallet.models import DisposeRecord, IdempotencyKey, Transaction
from wallet.money import (COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT, LEGACY_COIN_UNITS,
                          coin_amount_limit, convert_coin_units)
from wallet.receipts import fingerprint_for
from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id

from .models import OrderStatusLog, OrderTransferSeatEvent
from .settlement import SettlementError
from .state_machine import IllegalTransitionError


SCOPE = 'admin.transfer.penalty'
NATIVE_TRANSFER_SCOPE = 'admin.transfer.native'


class TransferPenaltyUnitChanged(IllegalTransitionError):
    pass


class TransferPenaltyConflict(IllegalTransitionError):
    pass


def request_key(value):
    key = normalize_request_id(value) if isinstance(value, str) else ''
    return key if key and key == value and not key.startswith(DERIVED_KEY_PREFIX) else None


def participant_id(value):
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError('转单陪玩编号无效')
    return value


def current_staff(actor):
    if actor._state.db != connection.alias:
        raise PermissionDenied('无权办理本店转单罚款')
    account = ClubAccount.objects.filter(pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
        business_cycle=actor.business_cycle, is_active=True, can_login=True, license_membership_active=True).first()
    if not account or 'order:dispatch' not in get_account_permissions(account):
        raise PermissionDenied('转单权限已变化，请重新登录核对')
    return account


def post_penalty(order, wallet, profile, event, *, amount, units, reason, operator, operator_user):
    if wallet.coin_units_per_coin != units:
        raise TransferPenaltyUnitChanged('原陪玩钱包记账单位已变化，请刷新后重新确认')
    if wallet.account_id != event.old_account_id or profile.account_id != wallet.account_id or profile.user_id != wallet.user_id:
        raise IllegalTransitionError('转单罚款的钱包归属待核对')
    if not wallet.is_active or wallet.balance < amount:
        raise IllegalTransitionError('原陪玩可用余额不足以扣除罚款，转单失败')
    total = (convert_coin_units(profile.total_penalty, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
             + profile.total_penalty_tail_hundredths + convert_coin_units(amount, units, COIN_HUNDREDTHS))
    if total > coin_amount_limit(COIN_HUNDREDTHS):
        raise IllegalTransitionError('罚款累计超过系统范围')
    before = wallet.balance
    wallet.balance -= amount
    wallet.save(update_fields=['balance'])
    debit = Transaction.objects.create(wallet=wallet, order=order, amount=-amount, coin_units_per_coin=units,
        tx_type=Transaction.TxType.PENALTY, balance_before=before, balance_after=wallet.balance,
        remark=reason or f'转单罚款：{order.order_no}', operator=operator_user, operator_account=operator)
    record = DisposeRecord.objects.create(user_id=wallet.user_id, account_id=wallet.account_id,
        dispose_type=DisposeRecord.DisposeType.PENALTY, amount=amount, coin_units_per_coin=units,
        reason=reason or '转单罚款', operator=operator_user, operator_account=operator, transaction=debit)
    profile.total_penalty, profile.total_penalty_tail_hundredths = divmod(total, COIN_HUNDREDTHS_PER_LEGACY_UNIT)
    profile.save(update_fields=['total_penalty', 'total_penalty_tail_hundredths'])
    return {'seat_event_id': event.pk, 'dispose_id': record.pk, 'transaction_id': debit.pk,
            'account_id': event.old_account_id, 'new_account_id': event.new_account_id, 'amount': amount}


def matches_posted_penalty(order, line, event, log, *, reason, provider_id=None, transferred_at=None):
    units = COIN_HUNDREDTHS
    if (not isinstance(line, dict) or not isinstance(reason, str) or len(reason) > 255
            or any(type(line.get(key)) is not int or line[key] <= 0
                   for key in ('amount', 'seat_event_id', 'dispose_id', 'transaction_id', 'account_id', 'new_account_id'))
            or line['amount'] > coin_amount_limit(units)
            or (line['seat_event_id'], line['account_id'], line['new_account_id'])
               != (event.pk, event.old_account_id, event.new_account_id)
            or event.seat.order_id != order.pk or log.order_id != order.pk):
        return False
    amount = line['amount']
    records = list(DisposeRecord.objects.select_related('transaction__wallet')
                   .filter(transaction_id=line['transaction_id']).order_by('pk')[:2])
    if len(records) != 1:
        return False
    record = records[0]
    if ((record.pk, record.account_id, record.amount, record.coin_units_per_coin, record.dispose_type, record.operator_account_id)
            != (line['dispose_id'], event.old_account_id, amount, units, DisposeRecord.DisposeType.PENALTY, log.operator_account_id)
            or record.reason != (reason or '转单罚款')):
        return False
    debit = record.transaction
    return bool(debit.order_id == order.pk and debit.wallet.account_id == event.old_account_id
        and debit.wallet.user_id == record.user_id and (provider_id is None or record.user_id == provider_id)
        and debit.tx_type == Transaction.TxType.PENALTY and debit.status == Transaction.Status.SUCCESS
        and debit.coin_units_per_coin == units and debit.amount == -amount and debit.balance_after >= 0
        and debit.balance_before - amount == debit.balance_after and not debit.reversal_of_id
        and not debit.reversals.filter(status=Transaction.Status.SUCCESS).exists()
        and event.created_at <= debit.created_at <= record.created_at <= log.created_at
        and (transferred_at is None or transferred_at <= debit.created_at)
        and debit.operator_account_id == log.operator_account_id and record.operator_id == debit.operator_id == log.operator_id
        and debit.remark == (reason or f'转单罚款：{order.order_no}'))


def replay(order, request):
    request_id = request_key(request.data.get('client_request_id'))
    if not request_id:
        return None
    found = IdempotencyKey.objects.filter(account=request.account, request_id=request_id).first()
    if found is None:
        return None
    transfer_scopes = (SCOPE, NATIVE_TRANSFER_SCOPE)
    if found.scope not in transfer_scopes and 'penalty_coin_units_per_coin' not in request.data:
        return None
    if found.scope not in transfer_scopes or found.request_fingerprint != fingerprint_for(request.path, request.data):
        return Response({'code': 409, 'errorCode': 'REQUEST_ID_CONFLICT', 'msg': '操作编号已用于其他请求'}, status=409)
    native = found.scope == NATIVE_TRANSFER_SCOPE
    try:
        from .points_native_transfer_refund import applies as native_points_transfer, verify_original_locked
        if native and native_points_transfer(order):
            from .financial_lock import lock_existing_order_money
            with transaction.atomic():
                order = type(order).objects.select_for_update().get(pk=order.pk)
                lock_existing_order_money()
                proof, _ = verify_original_locked(order)
                verified = _verified(order, request, request_id, found.response, native=True, verified_transfer=proof)
        elif connection.vendor == 'mysql' and not connection.in_atomic_block:
            with read_wallet_book():
                verified = _verified(order, request, request_id, found.response, native=native)
        else:
            verified = _verified(order, request, request_id, found.response, native=native)
    except SettlementError:
        verified = False
    except (DatabaseError, ValueError) as exc:
        raise WalletBookGateUnavailable() from exc
    if not verified:
        if native:
            return Response({'code': 409, 'errorCode': 'SERVICE_TRANSFER_RECEIPT_REVIEW',
                             'msg': '原转单及资金凭证待核对'}, status=409)
        return Response({'code': 409, 'errorCode': 'TRANSFER_PENALTY_RECEIPT_REVIEW',
                         'msg': '原转单罚款凭证待核对'}, status=409)
    current_staff(request.account)
    return Response(found.response)


def _verified(order, request, request_id, response, *, native=False, verified_transfer=None):
    data = response.get('data') if isinstance(response, dict) and response.get('code') == 0 else None
    moves = request.data.get('transfers')
    if not isinstance(data, dict) or data.get('id') != order.pk or not isinstance(moves, list):
        return False
    penalty_receipt = data.get('transfer_penalty_receipt')
    if native:
        proof = data.get('native_transfer_receipt')
        if not isinstance(proof, dict):
            return False
        from .segment_native_wallet import verify
        terms = verified_transfer if verified_transfer is not None else verify(order)
        if not terms or proof != {
            'order_id': order.pk, 'client_request_id': request_id, 'operator_cycle': request.account.business_cycle,
            'transfer_log_id': terms['transfer']['status_log_id'], 'event_id': terms['transfer']['event_id'],
        } or terms['transfer']['operator_id'] != request.account.pk:
            return False
        posted = terms['transfer'].get('penalty')
        if not posted:
            return penalty_receipt is None and all(not int(move.get('penalty_amount', 0)) for move in moves)
        if (len(moves) != 1 or posted['line']['amount'] != int(moves[0].get('penalty_amount', 0))
                or posted['line']['account_id'] != participant_id(moves[0].get('old_provider_id'))
                or posted['line']['new_account_id'] != participant_id(moves[0].get('new_provider_id'))
                or posted['reason'] != (moves[0].get('reason') or '').strip()[:255]):
            return False
        return str(request.data.get('penalty_coin_units_per_coin')) == str(COIN_HUNDREDTHS) and penalty_receipt == {
            'order_id': order.pk, 'client_request_id': request_id, 'operator_cycle': request.account.business_cycle,
            'coin_units_per_coin': COIN_HUNDREDTHS, 'transfer_log_id': proof['transfer_log_id'], 'penalties': [posted['line']],
        }
    if not isinstance(penalty_receipt, dict):
        return False
    from .precise_settlement_models import OrderPreciseSettlement
    from .segment_native_wallet import has_transfer
    if (request.data.get('native_wallet_transfer') is True or data.get('native_transfer_receipt') is not None
            or OrderPreciseSettlement.objects.filter(order=order).exists() or has_transfer(order)):
        return False
    proof = penalty_receipt
    units, lines, log_id = proof.get('coin_units_per_coin'), proof.get('penalties'), proof.get('transfer_log_id')
    if (proof.get('order_id') != order.pk or proof.get('client_request_id') != request_id
            or units != COIN_HUNDREDTHS or str(units) != str(request.data.get('penalty_coin_units_per_coin'))
            or proof.get('operator_cycle') != request.account.business_cycle
            or not isinstance(lines, list) or type(log_id) is not int):
        return False
    log = OrderStatusLog.objects.filter(pk=log_id, order=order, action=OrderStatusLog.Action.TRANSFER,
        operator_account=request.account, reason=(request.data.get('reason') or '转单').strip()[:255],
        from_status=order.Status.IN_SERVICE, to_status=order.Status.IN_SERVICE).first()
    if not log:
        return False
    requested = [(participant_id(row['old_provider_id']), participant_id(row['new_provider_id']), int(row['penalty_amount']),
                  (row.get('reason') or '').strip()[:255])
                 for row in moves if int(row.get('penalty_amount', 0))]
    if len(lines) != len(requested) or not lines:
        return False
    for line, (account, replacement, amount, reason) in zip(lines, requested, strict=True):
        if (not isinstance(line, dict) or (line.get('account_id'), line.get('new_account_id'), line.get('amount'))
                != (account, replacement, amount)
                or any(type(line.get(key)) is not int for key in ('seat_event_id', 'dispose_id', 'transaction_id'))):
            return False
        event = OrderTransferSeatEvent.objects.select_related('seat').filter(pk=line['seat_event_id'], seat__order=order,
            old_account_id=account, new_account_id=replacement).first()
        if not event or not matches_posted_penalty(order, line, event, log, reason=reason):
            return False
    return True
