"""Account-level withdrawal restriction attached to an open aftersale episode."""
from django.db.models import F
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from console.permissions import get_account_permissions, is_console_account
from site_messages.order_cycle import recipient_cycle
from stores.db import transaction
from wallet.services import WalletAddressingError, get_wallet

from .models import AfterSale, AfterSaleWithdrawalHold, Order


PERMISSION = 'aftersale:withdraw_hold'
ERROR_CODE = 'WITHDRAWAL_AFTERSALE_HOLD'
MESSAGE = '售后核对期间暂缓提现'


class HoldConflict(APIException):
    status_code = 409
    default_code = 'AFTERSALE_WITHDRAWAL_HOLD_CONFLICT'


def active_holds():
    return AfterSaleWithdrawalHold.objects.filter(case__status='OPEN', case_opened_at=F('case__created_at'),
        case_request_id=F('case__client_request_id'), provider_business_cycle=F('provider_account__business_cycle'))


def withdrawal_held(account_id, business_cycle=None):
    rows = active_holds().filter(provider_account_id=account_id)
    if business_cycle is not None:
        rows = rows.filter(provider_business_cycle=business_cycle)
    return rows.exists()


def serialize(hold):
    case = hold.case
    active = (case.status == 'OPEN' and case.created_at == hold.case_opened_at
              and case.client_request_id == hold.case_request_id
              and hold.provider_account.business_cycle == hold.provider_business_cycle)
    return {'id': hold.pk, 'provider_account_id': hold.provider_account_id, 'case_opened_at': hold.case_opened_at,
            'reason': hold.reason, 'created_at': hold.created_at, 'active': active}


def _current_operator(actor):
    current = ClubAccount.objects.filter(pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
        business_cycle=actor.business_cycle, is_active=True, can_login=True, license_membership_active=True).first()
    if not is_console_account(current) or PERMISSION not in get_account_permissions(current):
        raise PermissionDenied('当前账号无权限制售后涉及的陪玩提现')
    return current


@transaction.atomic
def place(case, *, actor, provider_id, reason, request_id, case_key=None, opened_at=None):
    order = Order.objects.select_for_update().get(pk=case.order_id)
    case = AfterSale.objects.select_for_update().get(pk=case.pk, order=order)
    actor = _current_operator(actor)
    prior = case.withdrawal_holds.filter(client_request_id=request_id).first()
    if prior:
        if ((prior.provider_account_id, prior.operator_id, prior.operator_business_cycle, prior.reason) != (
                provider_id, actor.pk, actor.business_cycle, reason)
                or (case_key is not None and case_key != prior.case_request_id)
                or (opened_at is not None and opened_at != prior.case_opened_at)):
            raise HoldConflict('操作编号已用于其他提现限制')
        return prior
    if case.status != 'OPEN' or case.account_id != order.customer_account_id:
        raise HoldConflict('该售后当前不能新增提现限制')
    if ((case_key is not None and case_key != case.client_request_id)
            or (opened_at is not None and opened_at != case.created_at)
            or (not case.client_request_id and opened_at is None)):
        raise HoldConflict('售后轮次已变化，请刷新后重新核对')
    scope = case.affected_provider_account_ids
    if scope is not None and (not isinstance(scope, list) or provider_id not in scope):
        raise ValidationError('仅能限制原工单涉及的陪玩')
    cycle = recipient_cycle(order, provider_id)
    account = ClubAccount.objects.filter(pk=provider_id, account_type=ClubAccount.AccountType.PROVIDER,
                                         business_cycle=cycle).first() if cycle else None
    ids = list(LegacyAccountMap.objects.filter(account=account).values_list('legacy_user_id', flat=True)[:2]) if account else []
    if len(ids) != 1:
        raise ValidationError('原工单的陪玩身份或业务周期待核对')
    try:
        wallet = get_wallet(account=account, user_id=ids[0], for_update=True, create=False, bind_missing=False)
    except WalletAddressingError as exc:
        raise HoldConflict('原陪玩钱包归属待核对') from exc
    if (not wallet or (wallet.account_id, wallet.user_id) != (provider_id, ids[0])
            or not ClubAccount.objects.filter(pk=provider_id, business_cycle=cycle).exists()):
        raise HoldConflict('原陪玩钱包归属或业务周期待核对')
    # All withdrawal admission and review writes take this wallet lock before checking the restriction.
    actor = _current_operator(actor)
    if case.withdrawal_holds.filter(case_opened_at=case.created_at, provider_account=account).exists():
        raise HoldConflict('原工单已限制该陪玩提现，请使用原操作编号核对')
    hold = AfterSaleWithdrawalHold.objects.create(case=case, case_opened_at=case.created_at,
        case_request_id=case.client_request_id, provider_account=account, provider_business_cycle=cycle,
        operator=actor, operator_business_cycle=actor.business_cycle, reason=reason, client_request_id=request_id)
    from wallet.notifier import notify_wallet_update
    transaction.on_commit(lambda: notify_wallet_update(wallet))
    return hold
