"""Store-local group operations for an explicitly authorized employee."""

import hashlib
import json

from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount
from engagement.models import ClubContent
from stores.db import transaction

from .group_authorization import (GroupRequestConflict, active_account, authorized_group_read, check_staff_origin,
                                  identity_matches, is_local, lock_accounts, lock_policy, request_value,
                                  require_open_policy, require_staff_grant)
from .group_campaign_delivery import lock_published_activity
from .group_models import (StoreUserGroup, StoreUserGroupCampaign, StoreUserGroupCampaignRecipient,
                           StoreUserGroupChange, StoreUserGroupMember)
from .tasks import drain_group_campaign


def _locked_group(group):
    if is_local(group, StoreUserGroup):
        return StoreUserGroup.objects.select_for_update().filter(pk=group.pk).first()
    return None


def _fingerprint(action, *payload):
    return hashlib.sha256(json.dumps([action, *payload], separators=(',', ':')).encode()).hexdigest()


def _replay(operator, request_id, fingerprint):
    receipt = StoreUserGroupChange.objects.filter(operator=operator, client_request_id=request_id).first()
    if receipt and (receipt.client_request_id != request_id or receipt.request_fingerprint != fingerprint
                    or receipt.operator_business_cycle != operator.business_cycle):
        raise GroupRequestConflict()
    return receipt


def _record(operator, grant, request_id, fingerprint, action, group, *, member=None, changed=True):
    return StoreUserGroupChange.objects.create(
        operator=operator, operator_business_cycle=operator.business_cycle, staff_grant=grant,
        permission='store_user_groups:operate', client_request_id=request_id, request_fingerprint=fingerprint, action=action,
        group=group, member=member, changed=changed,
    )


def create_group(operator, name, client_request_id):
    check_staff_origin(operator)
    name = request_value(name, 'name', 80)
    request_id = request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.CREATE
    fingerprint = _fingerprint(action, name)
    with transaction.atomic():
        require_open_policy(lock_policy())
        current = lock_accounts(operator.pk).get(operator.pk)
        grant = require_staff_grant(operator, current)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay
        group = StoreUserGroup.objects.create(name=name, campaigns_enabled=True)
        return _record(current, grant, request_id, fingerprint, action, group)


def add_group_member(operator, group, account, client_request_id, *, account_no=None, business_cycle=None):
    check_staff_origin(operator)
    request_id = request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.ADD
    account_id = account.pk if is_local(account, ClubAccount) else None
    if account_id is not None and account_no is None and business_cycle is None:
        account_no, business_cycle = account.account_no, account.business_cycle
    with transaction.atomic():
        require_open_policy(lock_policy())
        accounts = lock_accounts(operator.pk, account_id)
        current = accounts.get(operator.pk)
        grant = require_staff_grant(operator, current)
        group = _locked_group(group)
        member_account = accounts.get(account_id)
        if group is None or member_account is None or member_account.account_type != ClubAccount.AccountType.BOSS:
            raise NotFound('本店找不到该群或老板账号')

        fingerprint = _fingerprint(action, group.pk, account_id, account_no, business_cycle)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay
        if not active_account(member_account) or not identity_matches(member_account, account_no, business_cycle):
            raise GroupRequestConflict('账号状态或所属周期已变化，请重新选择成员')

        # The group lock serializes admission and removal. Each admission keeps its own ID.
        member = StoreUserGroupMember.objects.select_for_update().filter(
            group=group, account=member_account, business_cycle=member_account.business_cycle,
            account_no=account_no, account_type=member_account.account_type, removed_at__isnull=True,
        ).first()
        changed = member is None
        if changed:
            member = StoreUserGroupMember.objects.create(group=group, account=member_account,
                business_cycle=member_account.business_cycle, account_no=account_no, account_type=member_account.account_type)
        return _record(current, grant, request_id, fingerprint, action, group, member=member, changed=changed)


def remove_group_member(operator, group, member, client_request_id):
    check_staff_origin(operator)
    request_id = request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.REMOVE
    account_id = member.account_id if is_local(member, StoreUserGroupMember) else None
    with transaction.atomic():
        require_open_policy(lock_policy())
        accounts = lock_accounts(operator.pk, account_id)
        current = accounts.get(operator.pk)
        grant = require_staff_grant(operator, current)
        group = _locked_group(group)
        if group is None or account_id is None:
            raise NotFound('本店找不到该群或成员')
        fingerprint = _fingerprint(action, group.pk, member.pk)
        replay = _replay(current, request_id, fingerprint)
        if replay:
            return replay
        member = StoreUserGroupMember.objects.select_for_update().filter(
            group=group, pk=member.pk, account_id=account_id, account_type=ClubAccount.AccountType.BOSS,
        ).first()
        if member is None:
            raise NotFound('本店找不到该群成员')
        account = accounts.get(account_id)
        if (not identity_matches(account, member.account_no, member.business_cycle)
                or account.account_type != ClubAccount.AccountType.BOSS):
            raise GroupRequestConflict('原入群身份已变化，请重新选择成员')
        changed = member.removed_at is None
        if changed:
            member.removed_at = timezone.now()
            member.save(update_fields=['removed_at'])
        return _record(current, grant, request_id, fingerprint, action, group, member=member, changed=changed)


def current_group_members(group):
    return StoreUserGroupMember.objects.filter(
        group=group, removed_at__isnull=True, account__business_cycle=F('business_cycle'),
        account_type=ClubAccount.AccountType.BOSS, account__account_type=F('account_type'),
        account__account_no=F('account_no'), account__license_membership_active=True,
        account__is_active=True, account__can_login=True,
    )


def is_current_group_member(group, account):
    """Check the authenticated account snapshot against its current admission."""
    return (is_local(group, StoreUserGroup) and is_local(account, ClubAccount)
            and current_group_members(group).filter(account=account, business_cycle=account.business_cycle,
                                                    account_no=account.account_no, account_type=account.account_type).exists())


def list_current_group_members(operator, group):
    with authorized_group_read(operator):
        if not is_local(group, StoreUserGroup):
            raise NotFound('本店找不到该群')
        return list(current_group_members(group).order_by('pk'))


def group_member_target(operator, group, account_id=None, *, account_no=None):
    check_staff_origin(operator)
    with transaction.atomic():
        require_open_policy(lock_policy())
        if account_no is not None:
            account_id = ClubAccount.objects.filter(account_no=account_no).values_list('pk', flat=True).first()
        accounts = lock_accounts(operator.pk, account_id)
        require_staff_grant(operator, accounts.get(operator.pk))
        group = _locked_group(group)
        account = accounts.get(account_id)
        # Compare the stored spelling under the lock because database lookups may fold case.
        if (group is None or not active_account(account)
                or account.account_type != ClubAccount.AccountType.BOSS
                or (account_no is not None and account.account_no != account_no)):
            raise NotFound('本店找不到该群或有效老板账号')
        if account_no is not None:
            return account, None
        member_id = current_group_members(group).filter(account=account).values_list('pk', flat=True).first()
        return account, member_id


def stage_activity_campaign(operator, group, activity, client_request_id):
    """Stage a local activity notification for the group's original eligible admissions."""
    check_staff_origin(operator)
    request_id = request_value(client_request_id, 'client_request_id', 64)
    action = StoreUserGroupChange.Action.PROMOTE
    with transaction.atomic():
        policy = lock_policy()
        require_open_policy(policy)
        current = lock_accounts(operator.pk).get(operator.pk)
        grant = require_staff_grant(operator, current)
        group = _locked_group(group)
        if group is None or not is_local(activity, ClubContent):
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

        operation = _record(current, grant, request_id, fingerprint, action, group)
        campaign = StoreUserGroupCampaign.objects.create(
            operation=operation, access_version=policy.version,
            activity_id=activity.pk, activity_updated_at=activity.updated_at,
        )
        StoreUserGroupCampaignRecipient.objects.bulk_create([
            StoreUserGroupCampaignRecipient(campaign=campaign, member_id=member_id, account_id=account_id)
            for member_id, account_id in current_group_members(group).values_list('pk', 'account_id')
        ])
        transaction.on_commit(lambda: drain_group_campaign.delay(campaign.pk), robust=True)
        return campaign
