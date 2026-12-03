"""Deliver a group's committed activity notices in its own store database."""

import logging
from datetime import timedelta

from django.db import DatabaseError
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from club_accounts.models import ClubAccount
from engagement.models import ClubContent
from engagement.public_content import published_content
from site_messages.models import Message
from site_messages.utils import create_message
from stores.context import current_store
from stores.db import transaction

from .group_authorization import active_account, lock_accounts, lock_policy
from .group_models import StoreUserGroup, StoreUserGroupCampaignRecipient, StoreUserGroupMember

log = logging.getLogger(__name__)


def lock_published_activity(activity_id):
    return published_content(timezone.now()).select_for_update().filter(kind=ClubContent.Kind.HOT, pk=activity_id).first()


def _is_current_recipient(receipt, group, account):
    if not active_account(account) or account.account_type != ClubAccount.AccountType.BOSS:
        return False
    member = StoreUserGroupMember.objects.select_for_update().filter(
        pk=receipt.member_id, group=group, account=account, removed_at__isnull=True,
        account_type=account.account_type, business_cycle=account.business_cycle,
    ).first()
    return bool(member and member.account_no == account.account_no)


def _authorized_at_acceptance(operation):
    # Revocation appends a new grant event, leaving an already accepted operation intact.
    grant = operation.staff_grant
    return bool(grant and grant.enabled and grant.changed and grant.staff_account_no
                and grant.staff_id == operation.operator_id
                and grant.staff_business_cycle == operation.operator_business_cycle)


def deliver_campaign_recipient(receipt_id, *, store_slug):
    store = current_store()
    if store is None or not store.is_active or store.slug != store_slug:
        raise PermissionDenied('无法核验活动通知所属门店')

    with transaction.atomic():
        policy = lock_policy()
        receipt = StoreUserGroupCampaignRecipient.objects.select_for_update().filter(
            pk=receipt_id, completed_at__isnull=True, next_attempt_at__lte=timezone.now(),
        ).first()
        if receipt is None:
            return
        campaign = receipt.campaign
        operation = campaign.operation
        account = lock_accounts(receipt.account_id).get(receipt.account_id)
        group = StoreUserGroup.objects.select_for_update().get(pk=operation.group_id)
        store_open = policy and policy.enabled and campaign.access_version == policy.version
        # Keep the publication row locked through message creation.
        activity = lock_published_activity(campaign.activity_id) if store_open and group.campaigns_enabled else None
        reason = receipt.SkipReason
        if campaign.access_version is None or not _authorized_at_acceptance(operation):
            receipt.skipped_reason = reason.ACCESS_UNVERIFIED
        elif not store_open:
            receipt.skipped_reason = reason.STORE_ACCESS_CHANGED
        elif not group.campaigns_enabled:
            receipt.skipped_reason = reason.GROUP_DISABLED
        elif activity is None:
            receipt.skipped_reason = reason.ACTIVITY_NOT_AVAILABLE
        elif activity.updated_at != campaign.activity_updated_at:
            receipt.skipped_reason = reason.ACTIVITY_CHANGED
        elif not _is_current_recipient(receipt, group, account):
            receipt.skipped_reason = reason.MEMBERSHIP_CHANGED
        else:
            message = create_message(recipient_account_id=account.pk, recipient_business_cycle=account.business_cycle,
                                     title=activity.title, msg_type=Message.Type.PROMOTION)
            if message is None:
                raise RuntimeError('活动站内消息创建未完成')
            receipt.message = message
        receipt.completed_at = timezone.now()
        receipt.last_error = ''
        receipt.save(update_fields=['completed_at', 'message', 'skipped_reason', 'last_error'])


def recover_group_campaigns(*, campaign_id=None):
    store = current_store()
    if store is None or not store.is_active:
        return 0
    pending = StoreUserGroupCampaignRecipient.objects.filter(completed_at__isnull=True)
    due = pending.filter(next_attempt_at__lte=timezone.now())
    if campaign_id is not None:
        due = due.filter(campaign_id=campaign_id)
    ids = list(due.order_by('next_attempt_at', 'pk').values_list('pk', flat=True)[:100])
    for receipt_id in ids:
        try:
            deliver_campaign_recipient(receipt_id, store_slug=store.slug)
        except Exception as exc:
            log.exception('群活动通知创建待重试: store=%s receipt=%s', store.slug, receipt_id)
            try:
                pending.filter(pk=receipt_id).update(
                    last_error=type(exc).__name__[:100], next_attempt_at=timezone.now() + timedelta(seconds=30),
                )
            except DatabaseError:
                log.exception('群活动通知重试时间待更新: store=%s receipt=%s', store.slug, receipt_id)
    return len(ids)
