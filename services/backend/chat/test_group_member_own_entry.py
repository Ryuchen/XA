from functools import partial
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from engagement.retirement import preview_retirement, retire
from site_messages.models import Message
from stores.context import current_database, resolve_store, store_context
from stores.models import Store

from .group_models import StoreUserGroup
from .store_user_groups import add_group_member, remove_group_member, stage_activity_campaign
from .test_group_campaign_delivery import make_activity, make_primary_store
from .test_store_user_groups import PERMISSION, make_member, make_staff


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class GroupMemberOwnEntryTests(TestCase):
    databases = {'default', 'store_b'} | ({'store_a'} if settings.ISOLATED_CONTROL_PLANE else set())
    url = '/api/chat/user-groups/mine/'

    def setUp(self):
        self.store = make_primary_store() if settings.ISOLATED_CONTROL_PLANE else resolve_store('shenglang')

    def client_for(self, account, host='sl.esports.club'):
        token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def join_group(self, actor, account, group, request_id):
        return add_group_member(actor, group, account, request_id, required_permission=PERMISSION).member

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    def send_activity(self, actor, group, activity, request_id):
        with self.captureOnCommitCallbacks(using=current_database(), execute=True):
            campaign = stage_activity_campaign(actor, group, activity, request_id)
        return campaign

    def read(self, client, **query):
        response = client.get(self.url, query)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        return response.json()['data']

    def test_equal_ids_and_owner_scope_from_real_host_requests_without_writes(self):
        branch = Store.objects.create(slug='xinan', name='兴安合成店', database_alias='store_b', status=Store.Status.ACTIVE)
        fixtures = []
        for store, host in ((self.store, 'sl.esports.club'), (branch, 'xa.esports.club')):
            with store_context(store):
                actor, account = make_staff(), make_member()
                group = StoreUserGroup.objects.create(pk=7103, name=store.slug + '群', campaigns_enabled=True)
                self.join_group(actor, account, group, 'join-same-group')
                activity = make_activity('same-activity', store.slug + '活动', pk=7203)
                # MySQL allocates IDs independently in each store, even across rolled-back tests.
                with patch.object(Message.objects, 'create', partial(Message.objects.create, pk=7204)):
                    message_id = self.send_activity(actor, group, activity, 'same-send').recipients.get().message_id
                self.assertIsNotNone(message_id)
                fixtures.append((self.client_for(account, host), group, activity, message_id))
        self.assertEqual(fixtures[0][3], fixtures[1][3])
        with store_context(self.store):
            outsider = ClubAccount.objects.create_account(username='group-own-outsider', account_type='BOSS')
            outsider_client = self.client_for(outsider)

        with (CaptureQueriesContext(connections[self.store.database_alias]) as first_queries,
              CaptureQueriesContext(connections[branch.database_alias]) as second_queries):
            for client, group, activity, message_id in fixtures:
                data = self.read(client)
                self.assertEqual(data['groups']['items'], [{'id': group.pk, 'name': group.name}])
                receipt, = data['activity_receipts']['items']
                self.assertEqual(set(receipt), {'message_id', 'title', 'received_at', 'cycle_relation'})
                self.assertEqual((receipt['message_id'], receipt['title'], receipt['cycle_relation']),
                                 (message_id, activity.title, 'CURRENT'))
            outsider_data = self.read(outsider_client, account_id=7102, group_id=7103, message_id=fixtures[0][3])
            self.assertEqual(outsider_data['groups']['total'], 0)
            self.assertEqual(outsider_data['activity_receipts']['total'], 0)
            self.assertEqual(fixtures[0][0].get(self.url, HTTP_HOST='xa.esports.club').status_code, 401)
            self.assertEqual(fixtures[1][0].get(self.url, HTTP_HOST='sl.esports.club').status_code, 401)
            self.assertEqual(fixtures[0][0].get(self.url, {'store': 'xinan'}).status_code, 400)
            self.assertEqual(fixtures[0][0].post(self.url, {}, format='json').status_code, 405)

        for alias, queries in ((self.store.database_alias, first_queries), (branch.database_alias, second_queries)):
            with self.subTest(alias=alias):
                sql = [row['sql'] for row in queries.captured_queries]
                self.assertTrue(any('chat_storeusergroup' in statement for statement in sql), sql)
                self.assertEqual([statement for statement in sql if statement.lstrip().split()[0].upper() not in
                    {'SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK'}], [])
        for store in (self.store, branch):
            with store_context(store):
                self.assertEqual(list(Message.objects.values_list('is_read', flat=True)), [False])

        Store.objects.filter(pk=branch.pk).update(status=Store.Status.DISABLED)
        self.assertEqual(fixtures[1][0].get(self.url).status_code, 403)
        self.assertEqual(self.read(fixtures[0][0])['groups']['total'], 1)

    def test_group_exit_and_pause_hide_current_access_but_keep_only_received_own_history(self):
        with store_context(self.store):
            actor, account = make_staff(), make_member()
            other = ClubAccount.objects.create_account(username='group-own-other-member', account_type='BOSS')
            left = StoreUserGroup.objects.create(name='退出群', campaigns_enabled=True)
            paused = StoreUserGroup.objects.create(name='停用群', campaigns_enabled=True)
            member = self.join_group(actor, account, left, 'join-left-group')
            self.join_group(actor, other, left, 'join-other-member')
            self.join_group(actor, account, paused, 'join-paused-group')
            activity = make_activity('group-own-then-left', '本人退出前收到')
            left_batch = self.send_activity(actor, left, activity, 'send-before-exit')
            paused_batch = self.send_activity(actor, paused, activity, 'send-before-pause')
            left_message = left_batch.recipients.get(account_id=account.pk).message_id
            other_message = left_batch.recipients.get(account_id=other.pk).message_id
            paused_message = paused_batch.recipients.get().message_id
            manual = Message.objects.create(recipient_account=account, recipient_business_cycle=account.business_cycle,
                                            type=Message.Type.PROMOTION, title='通用站内活动')
            pending = stage_activity_campaign(actor, paused, activity, 'pending-campaign')
            self.assertIsNone(pending.recipients.get().message_id)
            client = self.client_for(account)

        self.assertEqual(self.read(client)['groups']['total'], 2)
        with store_context(self.store):
            remove_group_member(actor, left, member, 'leave-own-group', required_permission=PERMISSION)
            StoreUserGroup.objects.filter(pk=paused.pk).update(campaigns_enabled=False)
        after = self.read(client)
        self.assertEqual(after['groups'], {'items': [], 'total': 0, 'has_more': False})
        history = {row['message_id']: row['cycle_relation'] for row in after['activity_receipts']['items']}
        self.assertEqual(history, {left_message: 'CURRENT', paused_message: 'CURRENT'})
        self.assertNotIn(other_message, history)
        self.assertNotIn(manual.pk, history)

    def test_retirement_reentry_keeps_previous_received_cycle_without_reviving_old_admission(self):
        with store_context(self.store):
            actor, account = make_staff(), make_member()
            group = StoreUserGroup.objects.create(name='重入周期群', campaigns_enabled=True)
            original_member = self.join_group(actor, account, group, 'original-join')
            old_activity = make_activity('group-old-cycle', '旧周期已收到')
            original_message_id = self.send_activity(actor, group, old_activity, 'send-old-cycle').recipients.get().message_id
            old_client = self.client_for(account)
            preview = preview_retirement(account, actor)
            retired = retire(account, actor, '合成退店测试', preview['confirmation_token'])

        self.assertEqual(old_client.get(self.url).status_code, 401)
        with store_context(self.store):
            rejoined = rejoin_if_retired(retired)
            self.assertGreater(rejoined.business_cycle, original_member.business_cycle)
            new_client = self.client_for(rejoined)
        before_admission = self.read(new_client)
        self.assertEqual(before_admission['groups']['items'], [])
        self.assertEqual([(row['message_id'], row['cycle_relation'])
                          for row in before_admission['activity_receipts']['items']], [(original_message_id, 'PREVIOUS')])
        self.assertEqual(old_client.get(self.url).status_code, 401)
        with store_context(self.store):
            fresh_member = self.join_group(actor, rejoined, group, 'fresh-join')
            self.assertNotEqual(fresh_member.pk, original_member.pk)
            activity = make_activity('group-new-cycle', '新周期收到')
            new_message_id = self.send_activity(actor, group, activity, 'send-new-cycle').recipients.get().message_id
        after_admission = self.read(new_client)
        self.assertEqual(after_admission['groups']['items'], [{'id': group.pk, 'name': group.name}])
        self.assertEqual([(row['message_id'], row['cycle_relation']) for row in after_admission['activity_receipts']['items']],
                         [(new_message_id, 'CURRENT'), (original_message_id, 'PREVIOUS')])

    def test_anonymous_disabled_and_changed_identity_do_not_read_group_data(self):
        self.assertEqual(APIClient(HTTP_HOST='sl.esports.club').get(self.url).status_code, 401)
        with store_context(self.store):
            actor, account = make_staff(), make_member()
            group = StoreUserGroup.objects.create(name='身份检查群', campaigns_enabled=True)
            self.join_group(actor, account, group, 'join-identity-group')
            owner, staff = self.client_for(account), self.client_for(actor)
        self.assertEqual(self.read(owner)['groups']['total'], 1)
        self.assertEqual(staff.get(self.url).status_code, 403)
        with store_context(self.store):
            ClubAccount.objects.filter(pk=account.pk).update(can_view=False)
        self.assertEqual(owner.get(self.url).status_code, 403)
        with store_context(self.store):
            ClubAccount.objects.filter(pk=account.pk).update(is_active=False)
        self.assertEqual(owner.get(self.url).status_code, 401)
        with store_context(self.store):
            ClubAccount.objects.filter(pk=account.pk).update(
                is_active=True, can_view=True, account_type=ClubAccount.AccountType.PROVIDER,
            )
            account.refresh_from_db()
            changed = self.client_for(account)
        self.assertEqual(owner.get(self.url).status_code, 401)
        self.assertEqual(changed.get(self.url).status_code, 403)

    def test_group_and_receipt_pages_are_bounded_and_sorted_before_slicing(self):
        with store_context(self.store):
            actor, account = make_staff(), make_member()
            activity = make_activity('own-group-page', '合成分页活动')
            group_ids, message_ids = [], []
            for number in range(3):
                group = StoreUserGroup.objects.create(name=f'分页群 {number}', campaigns_enabled=True)
                self.join_group(actor, account, group, f'join-page-{number}')
                campaign = self.send_activity(actor, group, activity, f'send-page-{number}')
                group_ids.append(group.pk)
                message_ids.append(campaign.recipients.get().message_id)
            Message.objects.filter(pk__in=message_ids).update(created_at=timezone.now())
            client = self.client_for(account)

        front = self.read(client, page=1, page_size=2)
        back = self.read(client, page=2, page_size=2)
        for key, id_field, identities in (('groups', 'id', group_ids), ('activity_receipts', 'message_id', message_ids)):
            ordered = list(reversed(identities))
            self.assertEqual([row[id_field] for row in front[key]['items']], ordered[:2])
            self.assertEqual([row[id_field] for row in back[key]['items']], ordered[2:])
            self.assertEqual((front[key]['total'], front[key]['has_more'], back[key]['has_more']), (3, True, False))
        beyond = self.read(client, page='999999999999999999999', page_size=500)
        self.assertEqual(beyond['page_size'], 100)
        self.assertEqual((beyond['groups']['items'], beyond['activity_receipts']['items']), ([], []))
        fallback = self.read(client, page='bad', page_size='bad')
        self.assertEqual((fallback['page'], fallback['page_size']), (1, 20))
