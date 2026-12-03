"""Store-local group operations for callers that bind an approved permission server-side."""

import hashlib
import json

from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions, is_console_account
from engagement.models import ClubContent
from stores.context import current_store
from stores.db import transaction

from .group_campaign_delivery import lock_published_activity
from .group_models import (StoreUserGroup, StoreUserGroupCampaign, StoreUserGroupCampaignRecipient,
                           StoreUserGroupChange, StoreUserGroupMember)
from .tasks import drain_group_campaign


class GroupRequestConflict(APIException):
    status_code = 409
    default_code = 'store_group_request_conflict'
    default_detail = '群操作请求编号已用于其他操作，请使用新的请求编号'


def _is_local(instance, model):
    store = current_store()
    return bool(store and store.is_active and isinstance(instance, model)
                and instance.pk is not None and not instance._state.adding
                and instance._state.db == store.database_alias)


def _check_operator_origin(operator):
    if not _is_local(operator, ClubAccount) or operator.account_type != ClubAccount.AccountType.STAFF:
        raise PermissionDenied('无法核验本店后台账号')


def _same_active_account(snapshot, current):
    return bool(current and current.account_type == snapshot.account_type
                and current.business_cycle == snapshot.business_cycle and current.business_cycle > 0
                and current.is_active and current.can_login and current.license_membership_active)


def _require_permission(operator, current, permission):
    if (not _same_active_account(operator, current) or not is_console_account(current)
            or not isinstance(permission, str) or permission not in get_account_permissions(current)):
        raise PermissionDenied('缺少当前门店的群操作权限')


def _locked_accounts(*account_ids):
    rows = ClubAccount.objects.select_for_update().filter(pk__in=account_ids).order_by('pk')
    return {account.pk: account for account in rows}


def _locked_group(group):
    if _is_local(group, StoreUserGroup):
        return StoreUserGroup.objects.select_for_update().filter(pk=group.pk).first()
    return None


def _request_value(value, field, limit):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise ValidationError({field: f'请填写 1 至 {limit} 个字符'})
    return value.strip()


def _fingerprint(action, *payload):
    return hashlib.sha256(json.dumps([action, *payload], separators=(',', ':')).encode()).hexdigest()


def _replay(operator, request_id, fingerprint):
    receipt = StoreUserGroupChange.objects.filter(operator=operator, client_request_id=request_id).first()
    if receipt and (receipt.client_request_id != request_id or receipt.request_fingerprint != fingerprint
                    or receipt.operator_business_cycle != operator.business_cycle):
        raise GroupRequestConflict()
    return receipt


def _record(operator, permission, request_id, fingerprint, action, group, *, member=None, changed=True):
    return StoreUserGroupChange.objects.create(
        operator=operator, operator_business_cycle=operator.business_cycle, permission=permission,
        client_request_id=request_id, request_fingerprint=fingerprint, action=action,
        group=group, member=member, changed=changed,
    )


def create_group(operator, name, client_request_id, *, required_permission):
    _check_operator_origin(operator)
    name = _request_value(name, 'name', 80)
    request_id = _request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.CREATE
    fingerprint = _fingerprint(action, name)
    with transaction.atomic():
        current = _locked_accounts(operator.pk).get(operator.pk)
        _require_permission(operator, current, required_permission)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay
        group = StoreUserGroup.objects.create(name=name)
        return _record(current, required_permission, request_id, fingerprint, action, group)


def add_group_member(operator, group, account, client_request_id, *, required_permission):
    _check_operator_origin(operator)
    request_id = _request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.ADD
    account_id = account.pk if _is_local(account, ClubAccount) else None
    with transaction.atomic():
        accounts = _locked_accounts(operator.pk, account_id)
        current = accounts.get(operator.pk)
        group = _locked_group(group)
        _require_permission(operator, current, required_permission)
        if group is None or account_id is None:
            raise NotFound('本店找不到该群或账号')

        fingerprint = _fingerprint(action, group.pk, account_id, account.account_type, account.business_cycle)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay
        member_account = accounts.get(account_id)
        if not _same_active_account(account, member_account):
            raise GroupRequestConflict('账号状态或所属周期已变化，请重新选择成员')

        # The group lock serializes admission and removal. Each admission keeps its own ID.
        member = StoreUserGroupMember.objects.select_for_update().filter(
            group=group, account=member_account, business_cycle=member_account.business_cycle,
            account_type=member_account.account_type, removed_at__isnull=True,
        ).first()
        changed = member is None
        if changed:
            member = StoreUserGroupMember.objects.create(group=group, account=member_account,
                business_cycle=member_account.business_cycle, account_type=member_account.account_type)
        return _record(current, required_permission, request_id, fingerprint, action, group,
                       member=member, changed=changed)


def remove_group_member(operator, group, member, client_request_id, *, required_permission):
    _check_operator_origin(operator)
    request_id = _request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.REMOVE
    with transaction.atomic():
        current = _locked_accounts(operator.pk).get(operator.pk)
        group = _locked_group(group)
        _require_permission(operator, current, required_permission)
        if group is None or not _is_local(member, StoreUserGroupMember):
            raise NotFound('本店找不到该群或成员')
        fingerprint = _fingerprint(action, group.pk, member.pk)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay
        member = StoreUserGroupMember.objects.select_for_update().filter(group=group, pk=member.pk).first()
        if member is None:
            raise NotFound('本店找不到该群成员')
        changed = member.removed_at is None
        if changed:
            member.removed_at = timezone.now()
            member.save(update_fields=['removed_at'])
        return _record(current, required_permission, request_id, fingerprint, action, group,
                       member=member, changed=changed)


def _current_members(group):
    return StoreUserGroupMember.objects.filter(
        group=group, removed_at__isnull=True, account__business_cycle=F('business_cycle'),
        account__account_type=F('account_type'), account__license_membership_active=True,
        account__is_active=True, account__can_login=True,
    )


def is_current_group_member(group, account):
    """Check the authenticated account snapshot against its current admission."""
    return (_is_local(group, StoreUserGroup) and _is_local(account, ClubAccount)
            and _current_members(group).filter(account=account, business_cycle=account.business_cycle,
                                               account_type=account.account_type).exists())


def list_current_group_members(operator, group, *, required_permission):
    _check_operator_origin(operator)
    current = ClubAccount.objects.filter(pk=operator.pk).first()
    _require_permission(operator, current, required_permission)
    if not _is_local(group, StoreUserGroup):
        raise NotFound('本店找不到该群')
    return list(_current_members(group).order_by('pk'))


def stage_activity_campaign(operator, group, activity, client_request_id):
    """Stage a local activity notification for the group's original eligible admissions."""
    _check_operator_origin(operator)
    request_id = _request_value(client_request_id, 'client_request_id', 64)
    permission = 'message:push'
    action = StoreUserGroupChange.Action.PROMOTE
    with transaction.atomic():
        current = _locked_accounts(operator.pk).get(operator.pk)
        group = _locked_group(group)
        _require_permission(operator, current, permission)
        if group is None or not _is_local(activity, ClubContent):
            raise NotFound('本店找不到该群或活动')

        fingerprint = _fingerprint(action, group.pk, activity.pk)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay.campaign
        if not group.campaigns_enabled:
            raise PermissionDenied('该群未开通活动通知')
        activity = lock_published_activity(activity.pk)
        if activity is None:
            raise ValidationError({'activity': '活动未发布或已下架'})

        operation = _record(current, permission, request_id, fingerprint, action, group)
        campaign = StoreUserGroupCampaign.objects.create(
            operation=operation, activity_id=activity.pk, activity_updated_at=activity.updated_at,
        )
        StoreUserGroupCampaignRecipient.objects.bulk_create([
            StoreUserGroupCampaignRecipient(campaign=campaign, member_id=member_id, account_id=account_id)
            for member_id, account_id in _current_members(group).values_list('pk', 'account_id')
        ])
        transaction.on_commit(lambda: drain_group_campaign.delay(campaign.pk), robust=True)
        return campaign
