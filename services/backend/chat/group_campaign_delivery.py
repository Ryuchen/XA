"""Deliver a group's committed activity notices in its own store database."""

import logging
from datetime import timedelta

from django.db import DatabaseError
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from club_accounts.models import ClubAccount
from console.models import AdminMembership
from engagement.models import ClubContent
from engagement.public_content import published_content
from site_messages.models import Message
from site_messages.utils import create_message
from stores.context import current_store
from stores.db import transaction

from .group_models import StoreUserGroup, StoreUserGroupCampaignRecipient, StoreUserGroupMember

log = logging.getLogger(__name__)


def lock_published_activity(activity_id):
    return published_content(timezone.now()).select_for_update().filter(kind=ClubContent.Kind.HOT, pk=activity_id).first()


def _is_current_recipient(receipt, group, account):
    if account is None:
        return False
    if account.account_type == ClubAccount.AccountType.STAFF:
        if not AdminMembership.objects.select_for_update().filter(account=account, is_active=True).exists():
            return False
    return StoreUserGroupMember.objects.select_for_update().filter(
        pk=receipt.member_id, group=group, account=account, removed_at__isnull=True,
        account_type=account.account_type, business_cycle=account.business_cycle,
    ).exists()


def deliver_campaign_recipient(receipt_id, *, store_slug):
    store = current_store()
    if store is None or not store.is_active or store.slug != store_slug:
        raise PermissionDenied('无法核验活动通知所属门店')

    with transaction.atomic():
        receipt = StoreUserGroupCampaignRecipient.objects.select_for_update().filter(
            pk=receipt_id, completed_at__isnull=True, next_attempt_at__lte=timezone.now(),
        ).first()
        if receipt is None:
            return
        campaign = receipt.campaign
        # Match member changes' account-before-group lock order. Keep the activity
        # lock through message creation, so a recorded withdrawal cannot slip in.
        account = ClubAccount.objects.select_for_update().filter(
            pk=receipt.account_id, is_active=True, can_login=True, license_membership_active=True,
        ).first()
        group = StoreUserGroup.objects.select_for_update().get(pk=campaign.operation.group_id)
        activity = lock_published_activity(campaign.activity_id) if group.campaigns_enabled else None
        reason = receipt.SkipReason
        if not group.campaigns_enabled:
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
