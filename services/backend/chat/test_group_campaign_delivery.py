from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIClient

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from engagement.models import ClubContent
from engagement.retirement import preview_retirement, retire
from site_messages.models import ManualMessageCampaign, Message
from stores.context import current_database, current_store, store_context
from stores.models import Store

from .group_campaign_delivery import deliver_campaign_recipient
from .group_models import StoreUserGroup, StoreUserGroupCampaign
from .store_user_groups import (GroupRequestConflict, add_group_member, create_group, remove_group_member,
                                stage_activity_campaign)
from .tasks import drain_chat_notifications
from .test_store_user_groups import PERMISSION, make_member, make_staff, make_store


def make_activity(code, title, *, pk=None, is_active=True):
    return ClubContent.objects.create(pk=pk, code=code, kind=ClubContent.Kind.HOT,
                                      title=title, is_active=is_active)


def make_primary_store():
    return Store.objects.create(slug='shenglang', name='声浪合成店', database_alias='store_a',
                                status=Store.Status.ACTIVE, initialized_at=timezone.now())


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class GroupCampaignDeliveryTests(TestCase):
    databases = {'default', 'store_a'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def setUp(self):
        if settings.ISOLATED_CONTROL_PLANE:
            self.enterContext(store_context(make_primary_store()))
        self.actor = make_staff(permissions=(PERMISSION, 'engagement:edit', 'user:retire'))
        self.group = create_group(self.actor, '合成活动群', 'create-group', required_permission=PERMISSION).group
        self.activity = make_activity('group-campaign', '合成站内活动')
        self.account = make_member()
        self.original_member = self.add_member(self.account, 'join-group')

    def add_member(self, account, key):
        return add_group_member(self.actor, self.group, account, key, required_permission=PERMISSION).member

    def set_enabled(self, value):
        # Isolated fixture for the group's separate admission fact. Role binding is pending.
        StoreUserGroup.objects.filter(pk=self.group.pk).update(campaigns_enabled=value)

    def stage(self, key='announce-activity'):
        return stage_activity_campaign(self.actor, self.group, self.activity, key)

    def test_sending_permission_does_not_open_a_group_and_activity_must_be_published(self):
        with self.assertRaises(PermissionDenied):
            self.stage()
        self.set_enabled(True)
        viewer = make_staff(7104, ('engagement:edit', 'message:view'))
        with self.assertRaises(PermissionDenied):
            stage_activity_campaign(viewer, self.group, self.activity, 'unauthorized-send')
        self.activity.is_active = False
        self.activity.save(update_fields=['is_active', 'updated_at'])
        with self.assertRaises(ValidationError):
            self.stage()
        self.assertFalse(StoreUserGroupCampaign.objects.exists())
        self.assertFalse(Message.objects.exists())

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def test_commit_wakes_real_delivery_and_original_request_replays_without_duplicates(self):
        self.set_enabled(True)
        with self.captureOnCommitCallbacks(using=current_database(), execute=True):
            original = self.stage()
        recipient = original.recipients.get()
        self.assertEqual((recipient.member_id, recipient.account_id, recipient.skipped_reason),
                         (self.original_member.pk, self.account.pk, ''))
        self.assertIsNotNone(recipient.completed_at)
        message = Message.objects.get(recipient_account=self.account)
        self.assertEqual((recipient.message_id, message.recipient_business_cycle, message.type, message.title),
                         (message.pk, self.account.business_cycle, Message.Type.PROMOTION, self.activity.title))
        self.assertEqual(self.stage().pk, original.pk)
        other = make_activity('other-activity', '另一条合成活动')
        with self.assertRaises(GroupRequestConflict):
            stage_activity_campaign(self.actor, self.group, other, 'announce-activity')
        self.assertEqual(drain_chat_notifications.run(), 0)
        self.assertEqual(Message.objects.filter(recipient_account=self.account).count(), 1)
        self.assertFalse(ManualMessageCampaign.objects.exists())

    def test_failed_message_write_remains_pending_and_periodic_retry_creates_one_message(self):
        self.set_enabled(True)
        campaign = self.stage()
        inserted_ids = []

        def fail_after_message_insert(*args, **kwargs):
            inserted_ids.extend(Message.objects.values_list('pk', flat=True))
            raise DatabaseError('isolated failure after message insert')

        with patch('site_messages.notifier.notify_messages_after_commit', side_effect=fail_after_message_insert):
            with self.assertLogs('chat.group_campaign_delivery', level='ERROR'):
                self.assertEqual(drain_chat_notifications.run(), 1)
        self.assertEqual(len(inserted_ids), 1)
        recipient = campaign.recipients.get()
        self.assertIsNone(recipient.completed_at)
        self.assertIsNone(recipient.message_id)
        self.assertTrue(recipient.last_error)
        self.assertFalse(Message.objects.exists())
        self.assertEqual(drain_chat_notifications.run(), 0)
        campaign.recipients.filter(pk=recipient.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(drain_chat_notifications.run(), 1)
        self.assertEqual(drain_chat_notifications.run(), 0)
        recipient.refresh_from_db()
        self.assertEqual(recipient.last_error, '')
        self.assertEqual(Message.objects.filter(recipient_account=self.account).count(), 1)

    def test_retirement_and_removal_do_not_redirect_an_old_admission_to_a_new_one(self):
        self.set_enabled(True)
        removed = ClubAccount.objects.create_account(username='group-removed-boss', account_type='BOSS')
        retained = ClubAccount.objects.create_account(username='group-retained-boss', account_type='BOSS')
        removed_member = self.add_member(removed, 'join-removed-boss')
        self.add_member(retained, 'join-retained-boss')
        campaign = self.stage()

        preview = preview_retirement(self.account, self.actor)
        retired = retire(self.account, self.actor, '合成账号退店测试', preview['confirmation_token'])
        rejoined = rejoin_if_retired(retired)
        self.assertGreater(rejoined.business_cycle, self.original_member.business_cycle)
        self.add_member(rejoined, 'rejoin-retired-boss')
        remove_group_member(self.actor, self.group, removed_member, 'remove-boss', required_permission=PERMISSION)
        readmitted = self.add_member(removed, 'readmit-removed-boss')
        self.assertNotEqual(readmitted.pk, removed_member.pk)
        self.assertEqual(readmitted.business_cycle, removed_member.business_cycle)

        self.assertEqual(drain_chat_notifications.run(), 3)
        for account, member in ((rejoined, self.original_member), (removed, removed_member)):
            with self.subTest(account=account.pk):
                recipient = campaign.recipients.get(account_id=account.pk)
                self.assertEqual((recipient.member_id, recipient.skipped_reason, recipient.message_id),
                                 (member.pk, 'MEMBERSHIP_CHANGED', None))
                self.assertIsNotNone(recipient.completed_at)
        self.assertEqual(list(Message.objects.values_list('recipient_account_id', flat=True)), [retained.pk])
        self.assertEqual(drain_chat_notifications.run(), 0)

    def test_withdrawn_activity_and_disabled_group_skip_pending_receipts(self):
        self.set_enabled(True)
        withdrawn = self.stage('withdraw-before-delivery')
        editor = APIClient(HTTP_HOST='admin.esports.club',
                           HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.actor)[0])
        response = editor.patch(f'/api/admin/club-content/{self.activity.pk}/', {'is_active': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(drain_chat_notifications.run(), 1)
        recipient = withdrawn.recipients.get()
        self.assertEqual((recipient.skipped_reason, recipient.message_id), ('ACTIVITY_NOT_AVAILABLE', None))
        self.assertEqual(self.stage('withdraw-before-delivery').pk, withdrawn.pk)

        self.activity = make_activity('group-disabled-campaign', '群停用前的合成活动')
        disabled = self.stage('disable-before-delivery')
        self.set_enabled(False)
        self.assertEqual(drain_chat_notifications.run(), 1)
        recipient = disabled.recipients.get()
        self.assertEqual((recipient.skipped_reason, recipient.message_id), ('GROUP_DISABLED', None))
        self.set_enabled(True)
        self.assertEqual(drain_chat_notifications.run(), 0)
        self.assertFalse(Message.objects.exists())

    def test_changed_activity_row_does_not_reuse_the_original_pending_campaign(self):
        self.set_enabled(True)
        campaign = self.stage()
        ClubContent.objects.filter(pk=self.activity.pk).update(
            title='变更后的活动', updated_at=self.activity.updated_at + timedelta(seconds=1))
        self.assertEqual(drain_chat_notifications.run(), 1)
        recipient = campaign.recipients.get()
        self.assertEqual((recipient.skipped_reason, recipient.message_id), ('ACTIVITY_CHANGED', None))


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class GroupCampaignTenantTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    def test_equal_ids_and_task_replay_only_create_messages_in_their_store(self):
        first, second = make_store('store_a'), make_store('store_b')
        fixtures = []
        receipt_id = 7204
        for store in (first, second):
            with store_context(store):
                actor, account = make_staff(), make_member()
                group = StoreUserGroup.objects.create(pk=7103, name=store.slug, campaigns_enabled=True)
                activity = make_activity('same-activity', store.slug, pk=7203)
                add_group_member(actor, group, account, 'same-join', required_permission=PERMISSION)
                campaign = stage_activity_campaign(actor, group, activity, 'same-send')
                campaign.recipients.update(id=receipt_id)
                fixtures.append((actor, group, activity, account))

        with store_context(second):
            actor, group, activity, _ = fixtures[1]
            with self.assertRaises(NotFound):
                stage_activity_campaign(actor, group, fixtures[0][2], 'foreign-activity')
            with self.assertRaises(PermissionDenied):
                deliver_campaign_recipient(receipt_id, store_slug=first.slug)
            self.assertFalse(Message.objects.exists())
            self.assertEqual(drain_chat_notifications.run(), 1)
            self.assertEqual(drain_chat_notifications.run(), 0)
            self.assertEqual(list(Message.objects.values_list('title', flat=True)), [second.slug])

        with store_context(first):
            self.assertFalse(Message.objects.exists())
            deliver_campaign_recipient(receipt_id, store_slug=current_store().slug)
            deliver_campaign_recipient(receipt_id, store_slug=current_store().slug)
            self.assertEqual(drain_chat_notifications.run(), 0)
            self.assertEqual(list(Message.objects.values_list('title', flat=True)), [first.slug])
