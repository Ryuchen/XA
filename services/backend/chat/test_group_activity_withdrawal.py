from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError
from django.utils.dateparse import parse_datetime

from chat.group_models import StoreUserGroupCampaign
from chat.tasks import drain_chat_notifications, drain_group_campaign
from chat.test_group_admin_entry import GroupAuthorityCase, account_client
from chat.test_group_campaign_delivery import make_activity
from club_accounts.models import ClubAccount
from site_messages.models import Message
from stores.context import store_context


class GroupActivityWithdrawalTests(GroupAuthorityCase):
    def test_withdrawal_stops_failed_recipient_in_a_partially_delivered_campaign(self):
        superuser, employee, operator, delivered_boss, delivered_reader = self.staff_fixture(
            self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        self.grant(superuser, employee, 'grant-employee')
        group = self.group(operator)
        with store_context(self.store):
            pending_boss = ClubAccount.objects.create_account(username='group-pending-boss', account_type='BOSS')
            pending_reader = account_client(pending_boss, 'sl.esports.club')
            activity = make_activity('partial-withdrawal', '合成群活动原标题')
        self.add_member(operator, group, delivered_boss, 'join-delivered-boss')
        self.add_member(operator, group, pending_boss, 'join-pending-boss')
        campaign_id = self.campaign(operator, group, activity, 'partial-delivery')

        def fail_pending_recipient(account_id, **kwargs):
            if account_id == pending_boss.pk:
                raise DatabaseError('合成的单收件人消息写入失败')

        with store_context(self.store):
            with patch('site_messages.notifier.notify_messages_after_commit', side_effect=fail_pending_recipient):
                with self.assertLogs('chat.group_campaign_delivery', level='ERROR'):
                    self.assertEqual(drain_group_campaign.run(campaign_id), 2)
            campaign = StoreUserGroupCampaign.objects.get(pk=campaign_id)
            delivered = campaign.recipients.get(account_id=delivered_boss.pk)
            pending = campaign.recipients.get(account_id=pending_boss.pk)
            message = Message.objects.get(recipient_account=delivered_boss)
            self.assertEqual(delivered.message_id, message.pk)
            self.assertEqual((pending.message_id, pending.completed_at, pending.last_error), (None, None, 'RuntimeError'))
            self.assertFalse(Message.objects.filter(recipient_account=pending_boss).exists())
        original, = self.read(delivered_reader)['activity_receipts']['items']
        self.assertEqual((original['title'], parse_datetime(original['received_at'])),
                         (activity.title, message.created_at))
        detail = f'/api/club/content/{activity.pk}/'
        self.assertEqual(delivered_reader.get(detail).status_code, 200)
        response = operator.patch(f'/api/admin/club-content/{activity.pk}/', {'is_active': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

        with store_context(self.store), patch('django.utils.timezone.now',
                                              return_value=pending.next_attempt_at + timedelta(seconds=1)):
            self.assertEqual(drain_chat_notifications.run(), 1)
            self.assertEqual(drain_group_campaign.run(campaign_id), 0)
            pending.refresh_from_db()
            self.assertEqual((pending.skipped_reason, pending.message_id, pending.last_error),
                             ('ACTIVITY_NOT_AVAILABLE', None, ''))
            self.assertIsNotNone(pending.completed_at)
            self.assertEqual(list(Message.objects.values_list('pk', 'title', 'created_at')),
                             [(message.pk, activity.title, message.created_at)])
        self.assertEqual(self.read(delivered_reader)['activity_receipts']['items'], [original])
        self.assertEqual(self.read(pending_reader)['activity_receipts']['items'], [])
        self.assertEqual(delivered_reader.get(detail).status_code, 404)
