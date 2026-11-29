"""Check an existing staff award or penalty against its original store ledger."""
from contextlib import nullcontext

from django.utils.dateparse import parse_datetime
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from club_accounts.models import ClubAccount
from stores.db import connection

from wallet.book_snapshot import read_wallet_book
from wallet.models import DisposeRecord, Transaction
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, submitted_coin_units

from .permissions import get_account_permissions


def require_dispose_operator(request):
    current = ClubAccount.objects.filter(pk=request.account.pk, account_type=ClubAccount.AccountType.STAFF,
        business_cycle=request.account.business_cycle).first()
    if 'escort:dispose' not in get_account_permissions(current):
        raise PermissionDenied('本店奖罚权限已变化，请重新登录核对')


def verify_dispose_receipt(request, profile, original):
    data = original.get('data') if isinstance(original, dict) and original.get('code') == 0 else None
    saved = data.get('record') if isinstance(data, dict) else None
    if not isinstance(saved, dict) or type(saved.get('id')) is not int:
        raise ValueError('原奖罚回执待核对')
    try:
        units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
        amount = serializers.IntegerField(min_value=1, max_value=coin_amount_limit(units)).run_validation(request.data.get('amount'))
        action = request.data['dispose_type'].strip().upper()
        reason = request.data.get('reason', '').strip()
        recorded_at = parse_datetime(saved['created_at'])
    except (KeyError, AttributeError, TypeError, ValueError, serializers.ValidationError) as exc:
        raise ValueError('原奖罚请求金额或单位待核对') from exc
    if (action not in DisposeRecord.DisposeType.values or amount != saved.get('amount')
            or units != data.get('coin_units_per_coin', LEGACY_COIN_UNITS)
            or units != saved.get('coin_units_per_coin', LEGACY_COIN_UNITS)
            or (units != LEGACY_COIN_UNITS and data.get('profile_id') != profile.pk)):
        raise ValueError('原奖罚回执的账号、金额或单位待核对')

    snapshot = read_wallet_book() if connection.vendor == 'mysql' else nullcontext()
    with snapshot:
        require_dispose_operator(request)
        record = DisposeRecord.objects.select_related('transaction__wallet').filter(pk=saved['id'],
            account_id=profile.account_id, user_id=profile.user_id, operator_account_id=request.account.pk,
            amount=amount, coin_units_per_coin=units, dispose_type=action, reason=reason).first()
        tx = record.transaction if record else None
        signed = amount if action == DisposeRecord.DisposeType.REWARD else -amount
        if (not tx or not record.account_id or recorded_at != record.created_at or tx.wallet.account_id != record.account_id
                or tx.wallet.user_id != record.user_id or saved.get('user') != record.user_id
                or tx.operator_account_id != record.operator_account_id or tx.operator_id != record.operator_id
                or saved.get('operator') != record.operator_id or saved.get('reason') != reason or saved.get('dispose_type') != action
                or tx.tx_type != action or tx.status != Transaction.Status.SUCCESS or tx.order_id or tx.reversal_of_id
                or tx.remark != (reason or ('奖励' if signed > 0 else '罚款'))
                or tx.coin_units_per_coin != units or tx.amount != signed or tx.balance_after != tx.balance_before + signed
                or tx.balance_after != data.get('balance_after') or tx.created_at > record.created_at
                or (units != LEGACY_COIN_UNITS and saved.get('transaction_id') != tx.pk)
                or DisposeRecord.objects.filter(transaction_id=tx.pk).exclude(pk=record.pk).exists()
                or tx.reversals.filter(status=Transaction.Status.SUCCESS).exists()):
            raise ValueError('原奖罚记录与实际扣发流水待核对')
