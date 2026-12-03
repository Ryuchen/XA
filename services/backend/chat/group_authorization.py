"""Store-local access and staff delegations for the user group module."""
from contextlib import contextmanager

from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount
from console.models import AdminMembership
from stores.context import current_store
from stores.db import transaction

from .group_models import StoreUserGroupAccess, StoreUserGroupStaffGrant


class GroupRequestConflict(APIException):
    status_code = 409
    default_code = 'store_group_request_conflict'
    default_detail = '群操作请求编号已用于其他操作，请使用新的请求编号'


def request_value(value, field, limit):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise ValidationError({field: f'请填写 1 至 {limit} 个字符'})
    return value.strip()


def is_local(instance, model):
    store = current_store()
    return bool(store and store.is_active and isinstance(instance, model)
                and instance.pk is not None and not instance._state.adding
                and instance._state.db == store.database_alias)


def check_staff_origin(operator):
    if not is_local(operator, ClubAccount) or operator.account_type != ClubAccount.AccountType.STAFF:
        raise PermissionDenied('无法核验本店后台账号')


def lock_accounts(*account_ids):
    rows = ClubAccount.objects.select_for_update().filter(pk__in=account_ids).order_by('pk')
    return {account.pk: account for account in rows}


def active_account(account):
    return bool(account and account.is_active and account.can_login
                and account.license_membership_active and account.business_cycle > 0)


def identity_matches(account, number, cycle):
    return bool(account and number and account.account_no == number and account.business_cycle == cycle)


def lock_policy():
    # Take the store gate before account, group, activity and receipt locks.
    return StoreUserGroupAccess.objects.select_for_update().filter(pk=current_store().slug).first()


def require_open_policy(policy):
    if not policy or not policy.enabled:
        raise PermissionDenied('平台尚未开通本店用户群')


def lock_staff_membership(account):
    if not active_account(account) or account.account_type != ClubAccount.AccountType.STAFF:
        return None
    return AdminMembership.objects.select_for_update().filter(account=account, is_active=True).first()


def _require_current_staff(operator, current):
    if identity_matches(current, operator.account_no, operator.business_cycle):
        membership = lock_staff_membership(current)
        if membership:
            return membership
    raise PermissionDenied('本店后台身份已变化，请重新登录')


def _require_grant_admin(operator, current):
    membership = _require_current_staff(operator, current)
    if not membership.roles.select_for_update().filter(code='super_admin', is_active=True).exists():
        raise PermissionDenied('需要本店超管授权员工操作用户群')


def _latest_grant(account):
    return (StoreUserGroupStaffGrant.objects.select_for_update()
            .filter(staff=account, changed=True).order_by('-pk').first())


def current_staff_grant(account):
    grant = _latest_grant(account)
    if grant and grant.enabled and identity_matches(account, grant.staff_account_no, grant.staff_business_cycle):
        return grant
    return None


def require_staff_grant(operator, current):
    _require_current_staff(operator, current)
    grant = current_staff_grant(current)
    if grant is None:
        raise PermissionDenied('缺少当前门店的群操作授权')
    return grant


@contextmanager
def authorized_group_read(operator):
    check_staff_origin(operator)
    with transaction.atomic():
        require_open_policy(lock_policy())
        current = lock_accounts(operator.pk).get(operator.pk)
        require_staff_grant(operator, current)
        yield


def change_staff_grant(operator, staff, client_request_id, *, enabled, account_no, business_cycle):
    check_staff_origin(operator)
    request_id = request_value(client_request_id, 'client_request_id', 64)
    staff_id = staff.pk if is_local(staff, ClubAccount) else None
    with transaction.atomic():
        policy = lock_policy()
        if enabled or policy is None:
            require_open_policy(policy)
        accounts = lock_accounts(operator.pk, staff_id)
        current = accounts.get(operator.pk)
        _require_grant_admin(operator, current)
        target = accounts.get(staff_id)
        if target is None or target.account_type != ClubAccount.AccountType.STAFF:
            raise NotFound('本店找不到该员工')
        if not identity_matches(target, account_no, business_cycle):
            raise GroupRequestConflict('员工编号或账号周期已变化，请重新选择员工')
        if enabled and not lock_staff_membership(target):
            raise PermissionDenied('只能授权当前可登录本店后台的员工')

        original = StoreUserGroupStaffGrant.objects.filter(operator=current, client_request_id=request_id).first()
        if original:
            if (original.client_request_id != request_id or original.enabled != enabled
                    or original.staff_id != target.pk or original.staff_account_no != account_no
                    or original.staff_business_cycle != business_cycle
                    or original.operator_business_cycle != current.business_cycle):
                raise GroupRequestConflict()
            return original
        last = _latest_grant(target)
        already_enabled = bool(last and last.enabled)
        same_identity = already_enabled and identity_matches(target, last.staff_account_no, last.staff_business_cycle)
        changed = not same_identity if enabled else already_enabled
        return StoreUserGroupStaffGrant.objects.create(
            staff=target, staff_account_no=account_no, staff_business_cycle=business_cycle,
            operator=current, operator_business_cycle=current.business_cycle,
            client_request_id=request_id, enabled=enabled, changed=changed,
        )


def staff_grant_status(operator, account_id):
    check_staff_origin(operator)
    with transaction.atomic():
        policy = lock_policy()
        accounts = lock_accounts(operator.pk, account_id)
        _require_grant_admin(operator, accounts.get(operator.pk))
        if policy is None:
            require_open_policy(policy)
        staff = accounts.get(account_id)
        if staff is None or staff.account_type != ClubAccount.AccountType.STAFF:
            raise NotFound('本店找不到该员工')
        # A store pause blocks group operations while leaving the staff delegation in place.
        enabled = bool(lock_staff_membership(staff) and current_staff_grant(staff))
        return staff, enabled
