from functools import partial
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from club_accounts.otp import encrypt_secret, hotp
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership
from engagement.retirement import preview_retirement, retire
from site_messages.models import Message
from stores.context import store_context
from stores.models import PlatformAccount, PlatformOtpCredential, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens, start_challenge, verify_challenge

from .group_models import (StoreUserGroup, StoreUserGroupAccess, StoreUserGroupAccessChange, StoreUserGroupCampaign,
                           StoreUserGroupChange, StoreUserGroupMember, StoreUserGroupStaffGrant)
from .tasks import drain_group_campaign
from .test_group_campaign_delivery import make_activity
from .test_store_user_groups import make_member, make_staff, make_store_super


ADMIN = '/api/admin/user-groups/'
MINE = '/api/chat/user-groups/mine/'


def account_client(account, host='admin.esports.club'):
    return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])


def platform_client(role):
    actor = PlatformAccount.objects.create(username=f'group-platform-{role}')
    PlatformRoleGrant.objects.create(account=actor, role=role)
    secret = 'JBSWY3DPEHPK3PXP'
    PlatformOtpCredential.objects.create(account=actor, secret_ciphertext=encrypt_secret(secret))
    challenge = start_challenge(actor)['otpChallenge']
    code = hotp(secret, int(timezone.now().timestamp()) // 30)
    verified, version = verify_challenge(actor, challenge, code, 'OTP')
    return actor, APIClient(HTTP_HOST='admin.esports.club',
                            HTTP_AUTHORIZATION='Bearer ' + issue_tokens(verified, 'OTP', version)[0])


def account_identity(account):
    return {'account_no': account.account_no, 'business_cycle': account.business_cycle}


@override_settings(PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False)
class GroupAuthorityCase(TestCase):
    databases = {'default', 'store_a'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def setUp(self):
        alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
        self.store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '合成声浪', 'database_alias': alias, 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })
        self.platform_actor, self.platform = platform_client(PlatformRoleGrant.Role.SUPER_ADMIN)

    @staticmethod
    def access_url(store):
        return f'/api/admin/platform/store-management/{store.pk}/user-groups'

    def post(self, client, url, key, *, status=200, **fields):
        response = client.post(url, {'client_request_id': key, **fields}, format='json')
        self.assertEqual(response.status_code, status, response.content)
        if status == 200:
            return response.json()['data']

    def access(self, store, key, enabled=True):
        return self.post(self.platform, self.access_url(store), key, enabled=enabled)

    def staff_fixture(self, store, host):
        with store_context(store):
            superuser = make_store_super()
            employee = make_staff(permissions=('user:retire', 'engagement:edit'), authorized=False)
            boss = make_member()
            return (account_client(superuser), employee, account_client(employee), boss,
                    account_client(boss, host))

    def grant(self, superuser, employee, key, enabled=True, *, status=200):
        return self.post(superuser, f'{ADMIN}staff-grants/{employee.pk}/', key, enabled=enabled,
                         status=status, **account_identity(employee))

    def group(self, operator, title='合成群'):
        return self.post(operator, ADMIN, 'create-group', name=title)['group_id']

    def add_member(self, operator, group, boss, key, *, status=200):
        return self.post(operator, f'{ADMIN}{group}/members/', key, status=status,
                         account_id=boss.pk, **account_identity(boss))

    def campaign(self, employee, group, activity, key, *, status=200):
        result = self.post(employee, f'{ADMIN}{group}/campaigns/', key, status=status, activity_id=activity.pk)
        return result['campaign_id'] if result else None

    def read(self, boss):
        response = boss.get(MINE)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']


class StoreGroupAuthorityTests(GroupAuthorityCase):
    def test_platform_open_and_stop_replay_preserves_the_original_version(self):
        superuser, employee, operator, boss, reader = self.staff_fixture(self.store, 'sl.esports.club')
        _, finance = platform_client(PlatformRoleGrant.Role.FINANCE)
        self.post(finance, self.access_url(self.store), 'open-store', enabled=True, status=403)
        self.post(superuser, self.access_url(self.store), 'open-store', enabled=True, status=401)
        self.assertEqual(self.platform.post(self.access_url(self.store), {'enabled': True, 'client_request_id': 'wrong-host'},
                                           HTTP_HOST='sl.esports.club', format='json').status_code, 403)
        self.grant(superuser, employee, 'grant-before-open', status=403)
        self.post(operator, ADMIN, 'create-group', name='待开通群', status=403)

        opened = self.access(self.store, 'open-store')
        self.assertEqual(self.access(self.store, 'open-store'), opened)
        self.post(self.platform, self.access_url(self.store), 'open-store', enabled=False, status=409)
        self.grant(superuser, employee, 'grant-employee')
        group = self.group(operator)
        self.add_member(operator, group, boss, 'join-boss')
        with store_context(self.store):
            activity = make_activity('pending-stop', '合成停发活动')
        delivered_id = self.campaign(operator, group, activity, 'send-before-stop')
        pending_id = self.campaign(operator, group, activity, 'pending-stop')
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(delivered_id), 1)
        history = self.read(reader)['activity_receipts']['items']
        self.assertEqual(len(history), 1)

        paused = self.access(self.store, 'stop-store', enabled=False)
        self.assertEqual(paused['version'], opened['version'] + 1)
        self.assertEqual(self.access(self.store, 'open-store'), opened)
        self.post(operator, ADMIN, 'create-group', name='合成群', status=403)
        self.assertEqual(self.read(reader)['groups']['items'], [])
        self.assertEqual(self.read(reader)['activity_receipts']['items'], history)
        self.access(self.store, 'reopen-store')
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(pending_id), 1)
            recipient = StoreUserGroupCampaign.objects.get(pk=pending_id).recipients.get()
            self.assertEqual((recipient.skipped_reason, recipient.message_id), ('STORE_ACCESS_CHANGED', None))
            self.assertEqual(StoreUserGroupAccessChange.objects.filter(platform_account_id=self.platform_actor.pk).count(), 3)
            self.assertEqual(Message.objects.count(), 1)

    def test_employee_revocation_blocks_new_campaigns_and_keeps_accepted_delivery(self):
        superuser, employee, operator, boss, _ = self.staff_fixture(self.store, 'sl.esports.club')
        with store_context(self.store):
            standalone_pusher = make_staff(7105, ('message:push',), authorized=False)
            pusher = account_client(standalone_pusher)
        self.access(self.store, 'open-store')
        self.post(pusher, ADMIN, 'create-group', name='无群授权', status=403)
        self.grant(pusher, employee, 'not-super', status=403)
        grant_url = f'{ADMIN}staff-grants/{employee.pk}/'
        self.assertEqual(pusher.get(grant_url).status_code, 403)
        preview = superuser.get(grant_url)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual(preview['Cache-Control'], 'private, no-store')
        target = preview.json()['data']
        self.assertEqual(target.pop('account_id'), employee.pk)
        self.assertIs(target.pop('enabled'), False)
        first_grant = self.post(superuser, grant_url, 'grant-employee', enabled=True, **target)
        group = self.group(operator)
        self.add_member(operator, group, boss, 'join-boss')
        with store_context(self.store):
            activity = make_activity('pending-revoke', '合成撤权活动')
            withdrawn = make_activity('pending-revoke-withdraw', '合成撤权后撤回活动')
        pending_id = self.campaign(operator, group, activity, 'pending-revoke')
        withdrawn_id = self.campaign(operator, group, withdrawn, 'pending-revoke-withdraw')
        self.assertEqual(self.campaign(operator, group, activity, 'pending-revoke'), pending_id)
        revoked = self.grant(superuser, employee, 'revoke-employee', enabled=False)
        self.assertEqual(self.grant(superuser, employee, 'revoke-employee', enabled=False), revoked)
        self.assertEqual(self.grant(superuser, employee, 'grant-employee'), first_grant)
        self.post(operator, ADMIN, 'create-group', name='合成群', status=403)
        self.campaign(operator, group, activity, 'pending-revoke', status=403)
        self.campaign(operator, group, activity, 'new-after-revocation', status=403)
        self.assertEqual(operator.patch(f'/api/admin/club-content/{withdrawn.pk}/', {'is_active': False},
                                        format='json').status_code, 200)
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(pending_id), 1)
            self.assertEqual(drain_group_campaign.run(pending_id), 0)
            accepted = StoreUserGroupCampaign.objects.get(pk=pending_id)
            self.assertEqual((accepted.operation.operator_id, accepted.operation.staff_grant_id),
                             (employee.pk, first_grant['id']))
            receipt = accepted.recipients.get()
            message = Message.objects.get(recipient_account_id=boss.pk)
            self.assertEqual((receipt.skipped_reason, receipt.message_id, message.title),
                             ('', message.pk, activity.title))
            self.assertEqual(drain_group_campaign.run(withdrawn_id), 1)
            stopped = StoreUserGroupCampaign.objects.get(pk=withdrawn_id).recipients.get()
            self.assertEqual((stopped.skipped_reason, stopped.message_id), ('ACTIVITY_NOT_AVAILABLE', None))
            event = StoreUserGroupStaffGrant.objects.get(pk=revoked['id'])
            self.assertEqual((event.staff_id, event.operator_id, event.enabled, event.changed),
                             (employee.pk, 7100, False, True))
            self.assertEqual(event.staff_business_cycle, employee.business_cycle)
        self.grant(superuser, employee, 'regrant-employee')
        self.assertEqual(self.campaign(operator, group, activity, 'pending-revoke'), pending_id)
        with store_context(self.store):
            self.assertEqual(StoreUserGroupCampaign.objects.count(), 2)
            self.assertEqual(StoreUserGroupStaffGrant.objects.count(), 3)
            self.assertEqual(Message.objects.count(), 1)

    def test_both_current_store_superadmins_can_change_group_delegation(self):
        first_client, employee, operator, _, _ = self.staff_fixture(self.store, 'sl.esports.club')
        with store_context(self.store):
            second = make_store_super(7106)
            second_client = account_client(second)
        self.access(self.store, 'open-store')
        self.grant(first_client, employee, 'first-grant')
        self.grant(second_client, employee, 'second-revoke', enabled=False)
        self.post(operator, ADMIN, 'try-revoked-staff', name='无权建群', status=403)
        self.grant(second_client, employee, 'second-grant')
        self.assertIsNotNone(self.group(operator))
        with store_context(self.store):
            self.assertEqual(list(StoreUserGroupStaffGrant.objects.order_by('pk').values_list(
                'operator_id', 'enabled', 'changed',
            )), [(7100, True, True), (second.pk, False, True), (second.pk, True, True)])

    def test_readmitted_boss_keeps_delivered_notice_without_receiving_old_pending_campaign(self):
        superuser, employee, operator, boss, reader = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        self.grant(superuser, employee, 'grant-employee')
        group = self.group(operator)
        admitted = self.add_member(operator, group, boss, 'join-before-removal')['member_id']
        with store_context(self.store):
            delivered_activity = make_activity('reentry-delivered', '移除前已收到的合成活动')
            pending_activity = make_activity('reentry-pending', '移除前待投递的合成活动')
        delivered_id = self.campaign(operator, group, delivered_activity, 'deliver-before-removal')
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(delivered_id), 1)
        original, = self.read(reader)['activity_receipts']['items']
        self.assertEqual(original['title'], delivered_activity.title)
        pending_id = self.campaign(operator, group, pending_activity, 'queue-before-removal')
        remove_url = f'{ADMIN}{group}/members/{admitted}/remove/'
        removed = self.post(operator, remove_url, 'remove-original-admission')
        readmitted = self.add_member(operator, group, boss, 'join-after-removal')['member_id']
        self.assertNotEqual(readmitted, admitted)
        self.assertEqual(self.post(operator, remove_url, 'remove-original-admission'), removed)

        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(pending_id), 1)
            pending = StoreUserGroupCampaign.objects.get(pk=pending_id).recipients.get()
            self.assertEqual((pending.member_id, pending.skipped_reason, pending.message_id),
                             (admitted, 'MEMBERSHIP_CHANGED', None))
            self.assertIsNotNone(pending.completed_at)
            self.assertEqual(drain_group_campaign.run(pending_id), 0)
            message = Message.objects.get(recipient_account=boss)
            self.assertEqual(message.pk, original['message_id'])

        activity_url = f'/api/club/content/{delivered_activity.pk}/'
        self.assertEqual(reader.get(activity_url).status_code, 200)
        editor = f'/api/admin/club-content/{delivered_activity.pk}/'
        self.assertEqual(operator.patch(editor, {'is_active': False}, format='json').status_code, 200)
        self.assertEqual(reader.get(activity_url).status_code, 404)
        current = self.read(reader)
        self.assertEqual([item['id'] for item in current['groups']['items']], [group])
        self.assertEqual(current['activity_receipts']['items'], [original])
        response = reader.get(f'/api/messages/{message.pk}/')
        self.assertEqual(response.status_code, 200, response.content)
        detail = response.json()['data']
        self.assertEqual((detail['id'], detail['title'], parse_datetime(detail['created_at']), detail['cycle_relation']),
                         (original['message_id'], original['title'], message.created_at, 'CURRENT'))

    def test_member_exit_account_cycle_and_withdrawal_leave_only_original_receipt(self):
        superuser, employee, operator, boss, reader = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        self.grant(superuser, employee, 'grant-employee')
        group = self.group(operator)
        members_url = f'{ADMIN}{group}/members/'
        target = operator.get(members_url, {'account_id': boss.pk})
        self.assertEqual(target.status_code, 200, target.content)
        identity = target.json()['data']
        self.assertIsNone(identity.pop('member_id'))
        self.assertEqual(identity, {'account_id': boss.pk, **account_identity(boss)})
        self.assertEqual(reader.get(members_url, {'account_id': boss.pk}).status_code, 403)
        self.post(operator, f'{ADMIN}{group}/members/', 'wrong-account-no', account_id=boss.pk,
                  account_no='wrong-number', business_cycle=boss.business_cycle, status=409)
        self.add_member(operator, group, employee, 'try-enroll-staff', status=404)
        joined = self.post(operator, members_url, 'initial-join', **identity)
        self.assertEqual(operator.get(members_url, {'account_id': boss.pk}).json()['data']['member_id'],
                         joined['member_id'])
        with store_context(self.store):
            activity = make_activity('title-snapshot', '合成原标题', pk=7203)
        delivered_id = self.campaign(operator, group, activity, 'send-before-withdrawal')
        withdrawn_id = self.campaign(operator, group, activity, 'pending-withdrawal')
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(delivered_id), 1)
        original, = self.read(reader)['activity_receipts']['items']
        self.assertEqual(original['title'], activity.title)

        editor = f'/api/admin/club-content/{activity.pk}/'
        detail = f'/api/club/content/{activity.pk}/'
        self.assertEqual(reader.get(detail).status_code, 200)
        self.assertEqual(operator.patch(editor, {'title': '修改标题', 'content': '合成活动正文'}, format='json').status_code, 200)
        self.assertEqual(operator.patch(editor, {'is_active': False}, format='json').status_code, 200)
        self.assertEqual(reader.get(detail).status_code, 404)
        self.assertEqual(self.read(reader)['activity_receipts']['items'], [original])
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(withdrawn_id), 1)
            row = StoreUserGroupCampaign.objects.get(pk=withdrawn_id).recipients.get()
            self.assertEqual((row.skipped_reason, row.message_id), ('ACTIVITY_NOT_AVAILABLE', None))
            later = make_activity('pending-exit', '合成退群活动')
        exit_id = self.campaign(operator, group, later, 'pending-exit')
        remove_url = f'{ADMIN}{group}/members/{joined["member_id"]}/remove/'
        removed = self.post(operator, remove_url, 'exit-group')
        self.assertEqual(self.post(operator, remove_url, 'exit-group'), removed)
        self.assertEqual(self.read(reader)['groups']['items'], [])
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(exit_id), 1)
            row = StoreUserGroupCampaign.objects.get(pk=exit_id).recipients.get()
            self.assertEqual((row.skipped_reason, row.message_id), ('MEMBERSHIP_CHANGED', None))
            preview = preview_retirement(boss, employee)
            rejoined = rejoin_if_retired(retire(boss, employee, '合成退店', preview['confirmation_token']))
            new_reader = account_client(rejoined, 'sl.esports.club')
        self.assertEqual(reader.get(MINE).status_code, 401)
        self.add_member(operator, group, boss, 'stale-join', status=409)
        self.post(operator, remove_url, 'stale-exit', status=409)
        self.assertEqual(self.read(new_reader)['activity_receipts']['items'], [{**original, 'cycle_relation': 'PREVIOUS'}])
        self.assertEqual(self.read(new_reader)['groups']['items'], [])

    def test_receipts_without_original_authority_require_review_and_preserve_delivered_history(self):
        superuser, employee, operator, boss, reader = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        self.grant(superuser, employee, 'grant-employee')
        group = self.group(operator)
        joined = self.add_member(operator, group, boss, 'join-boss')
        with store_context(self.store):
            activity = make_activity('legacy-group-campaign', '已有通知')
        received_id = self.campaign(operator, group, activity, 'already-delivered')
        pending_id = self.campaign(operator, group, activity, 'older-pending')
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(received_id), 1)
            pending = StoreUserGroupCampaign.objects.get(pk=pending_id)
            StoreUserGroupChange.objects.filter(pk=pending.operation_id).update(staff_grant=None)
            StoreUserGroupCampaign.objects.filter(pk=pending_id).update(access_version=None)
            StoreUserGroupMember.objects.filter(pk=joined['member_id']).update(account_no='')
            self.assertEqual(drain_group_campaign.run(pending_id), 1)
            row = pending.recipients.get()
            self.assertEqual((row.skipped_reason, row.message_id), ('ACCESS_UNVERIFIED', None))
            self.assertEqual(Message.objects.count(), 1)
        mine = self.read(reader)
        self.assertEqual(mine['groups']['items'], [])
        self.assertEqual([row['title'] for row in mine['activity_receipts']['items']], [activity.title])


class StoreGroupTenantAuthorityTests(GroupAuthorityCase):
    databases = GroupAuthorityCase.databases | {'store_b'}

    def test_boss_can_reopen_original_message_after_activity_withdrawal(self):
        second = Store.objects.create(slug='xinan', name='合成兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        superuser, employee, operator, boss, reader = self.staff_fixture(self.store, 'sl.esports.club')
        with store_context(second):
            neighbor = make_member()
            self.assertEqual(neighbor.pk, boss.pk)
            neighbor_reader = account_client(neighbor, 'xa.esports.club')
        with store_context(self.store):
            outsider = ClubAccount.objects.create_account(username='group-message-outsider', account_type='BOSS')
            outsider_reader = account_client(outsider, 'sl.esports.club')
            activity = make_activity('message-detail-activity', '原群活动通知')

        self.access(self.store, 'open-store')
        self.grant(superuser, employee, 'grant-employee')
        group = self.group(operator)
        self.add_member(operator, group, boss, 'join-boss')
        campaign_id = self.campaign(operator, group, activity, 'send-activity')
        self.grant(superuser, employee, 'revoke-employee', enabled=False)
        with store_context(self.store):
            self.assertEqual(drain_group_campaign.run(campaign_id), 1)
            message = Message.objects.get(recipient_account=boss)
            self.assertFalse(message.is_read)

        content_url = f'/api/club/content/{activity.pk}/'
        self.assertEqual(reader.get(content_url).status_code, 200)
        self.assertEqual(operator.patch(f'/api/admin/club-content/{activity.pk}/',
                                        {'is_active': False, 'title': '撤回时的新标题'}, format='json').status_code, 200)
        self.assertEqual(reader.get(content_url).status_code, 404)

        message_url = f'/api/messages/{message.pk}/'
        for other in (outsider_reader, neighbor_reader):
            with self.subTest(host=other.defaults['HTTP_HOST']):
                denied = other.get(message_url)
                self.assertEqual(denied.json(), {'code': 404, 'errorCode': 'NOT_FOUND', 'msg': '消息不存在'})
        self.assertEqual(reader.get(message_url, HTTP_HOST='xa.esports.club').status_code, 401)
        self.assertEqual(neighbor_reader.get(message_url, HTTP_HOST='sl.esports.club').status_code, 401)

        with store_context(self.store):
            message.refresh_from_db()
            self.assertFalse(message.is_read)
        listing = reader.get('/api/messages/').json()
        item, = listing['data']['messages']
        self.assertEqual((item['id'], item['title'], parse_datetime(item['created_at']), item['is_read']),
                         (message.pk, activity.title, message.created_at, False))
        for _ in range(2):
            response = reader.get(message_url)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['code'], 0)
            detail = response.json()['data']
            self.assertEqual((detail['id'], detail['title'], detail['created_at'], detail['is_read']),
                             (message.pk, activity.title, item['created_at'], True))
        with store_context(self.store):
            self.assertEqual(list(Message.objects.values_list('pk', 'is_read')), [(message.pk, True)])

    def test_same_store_local_ids_keep_platform_grants_and_receipts_separate(self):
        second = Store.objects.create(slug='xinan', name='合成兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        first_super, first_staff, first_operator, first_boss, first_reader = self.staff_fixture(self.store, 'sl.esports.club')
        second_super, second_staff, second_operator, second_boss, second_reader = self.staff_fixture(second, 'xa.esports.club')
        self.assertEqual((first_staff.pk, first_boss.pk), (second_staff.pk, second_boss.pk))
        self.access(self.store, 'same-open')
        with store_context(second):
            self.assertFalse(StoreUserGroupAccess.objects.exists())
        self.grant(second_super, second_staff, 'same-grant', status=403)
        self.access(second, 'same-open')
        self.grant(first_super, first_staff, 'same-grant')
        self.post(second_operator, ADMIN, 'create-group', name='缺少本店授权', status=403)
        grant_url = f'{ADMIN}staff-grants/{second_staff.pk}/'
        grant_body = {'client_request_id': 'wrong-store-grant', 'enabled': True, **account_identity(second_staff)}
        self.assertEqual(first_super.post(grant_url, grant_body, HTTP_HOST='xa.esports.club',
                                          format='json').status_code, 401)
        self.assertEqual(first_super.post(grant_url + '?store=xinan', grant_body,
                                          format='json').status_code, 400)
        self.grant(second_super, second_staff, 'same-grant')
        self.assertEqual(first_operator.post(ADMIN + '?store=xinan', {'name': '错店', 'client_request_id': 'wrong-store'},
                                             format='json').status_code, 400)
        self.assertEqual(first_operator.post(ADMIN, {'name': '错店', 'client_request_id': 'wrong-domain'},
                                             HTTP_HOST='xa.esports.club', format='json').status_code, 401)

        for store, operator, boss, reader in (
            (self.store, first_operator, first_boss, first_reader),
            (second, second_operator, second_boss, second_reader),
        ):
            title = store.name + '的合成群'
            # Keep the group number identical even with MySQL's per-store auto-increment history.
            with patch.object(StoreUserGroup.objects, 'create', partial(StoreUserGroup.objects.create, pk=7103)):
                group = self.group(operator, title)
            self.assertEqual(group, 7103)
            self.add_member(operator, group, boss, 'same-join')
            with store_context(store):
                activity = make_activity('same-activity', store.name + '的合成活动', pk=7203)
            campaign_id = self.campaign(operator, group, activity, 'same-send')
            with store_context(store):
                self.assertEqual(drain_group_campaign.run(campaign_id), 1)
                self.assertEqual(drain_group_campaign.run(campaign_id), 0)
                message = Message.objects.get(recipient_account_id=boss.pk)
                self.assertEqual(message.title, activity.title)
                self.assertEqual(StoreUserGroup.objects.get().name, title)
            data = self.read(reader)
            self.assertEqual(data['groups']['items'], [{'id': group, 'name': title}])
            self.assertEqual([item['title'] for item in data['activity_receipts']['items']], [activity.title])


class StaffGroupGrantReadTests(GroupAuthorityCase):
    databases = GroupAuthorityCase.databases | {'store_b'}

    def assert_grant_status(self, client, employee, *, enabled):
        response = client.get(f'{ADMIN}staff-grants/{employee.pk}/')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response.json(), {'code': 0, 'data': {
            'account_id': employee.pk, **account_identity(employee), 'enabled': enabled,
        }})

    def test_equal_staff_numbers_resolve_grants_in_the_callers_store(self):
        second = Store.objects.create(slug='xinan', name='合成兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        first_super, first_staff, first_operator, _, _ = self.staff_fixture(self.store, 'sl.esports.club')
        second_super, second_staff, _, _, _ = self.staff_fixture(second, 'xa.esports.club')
        with store_context(second):
            second_staff.account_no = first_staff.account_no
            second_staff.save(update_fields=['account_no'])
        self.assertEqual(first_staff.pk, second_staff.pk)
        self.assertEqual(account_identity(first_staff), account_identity(second_staff))
        url = f'{ADMIN}staff-grants/{first_staff.pk}/'
        self.assertEqual(first_super.get(url).status_code, 403)

        self.access(self.store, 'same-open')
        self.access(second, 'same-open')
        self.grant(first_super, first_staff, 'same-grant')
        self.assertEqual(first_operator.get(url).status_code, 403)
        self.assertEqual(first_super.get(url, HTTP_HOST='xa.esports.club').status_code, 401)
        self.assertEqual(first_super.get(url, {'store': 'xinan'}).status_code, 400)
        with CaptureQueriesContext(connections[self.store.database_alias]) as queries:
            self.assert_grant_status(first_super, first_staff, enabled=True)
        self.assertFalse(any(query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
                             for query in queries.captured_queries))
        self.assert_grant_status(second_super, second_staff, enabled=False)

        self.grant(second_super, second_staff, 'same-grant')
        self.grant(first_super, first_staff, 'revoke-grant', enabled=False)
        self.assert_grant_status(first_super, first_staff, enabled=False)
        self.assert_grant_status(second_super, second_staff, enabled=True)

    def test_grant_read_uses_current_staff_membership_and_account_cycle(self):
        superuser, employee, _, _, _ = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        original = self.grant(superuser, employee, 'original-grant')
        original_cycle = employee.business_cycle
        self.assert_grant_status(superuser, employee, enabled=True)

        self.access(self.store, 'pause-store', enabled=False)
        self.assert_grant_status(superuser, employee, enabled=True)
        self.access(self.store, 'reopen-store')
        with store_context(self.store):
            ClubAccount.objects.filter(pk=employee.pk).update(business_cycle=original_cycle + 1)
            employee.refresh_from_db()
        self.assert_grant_status(superuser, employee, enabled=False)
        self.grant(superuser, employee, 'current-grant')
        self.assert_grant_status(superuser, employee, enabled=True)

        with store_context(self.store):
            self.assertEqual(StoreUserGroupStaffGrant.objects.get(pk=original['id']).staff_business_cycle,
                             original_cycle)
            AdminMembership.objects.filter(account=employee).update(is_active=False)
        self.assert_grant_status(superuser, employee, enabled=False)


class PlatformGroupAccessReadTests(GroupAuthorityCase):
    databases = GroupAuthorityCase.databases | {'store_b'}

    def assert_access_state(self, store, *, enabled, version):
        response = self.platform.get(self.access_url(store))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response.json(), {'code': 0, 'data': {'enabled': enabled, 'version': version}})

    def test_reads_each_stores_effective_version_for_the_same_request_number(self):
        second = Store.objects.create(slug='xinan', name='合成兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        for store in (self.store, second):
            self.assert_access_state(store, enabled=False, version=0)
            with store_context(store):
                self.assertFalse(StoreUserGroupAccess.objects.exists())
                self.assertFalse(StoreUserGroupAccessChange.objects.exists())

        opened = self.access(self.store, 'same-open')
        self.assert_access_state(self.store, enabled=True, version=1)
        self.assert_access_state(second, enabled=False, version=0)
        self.access(second, 'same-open')
        self.access(self.store, 'stop-store', enabled=False)
        self.assertEqual(self.access(self.store, 'same-open'), opened)

        audit_count = self.platform_actor.audit_events.count()
        for store, enabled, version, changes in (
            (self.store, False, 2, [('same-open', True, 1), ('stop-store', False, 2)]),
            (second, True, 1, [('same-open', True, 1)]),
        ):
            self.assert_access_state(store, enabled=enabled, version=version)
            with store_context(store):
                access = StoreUserGroupAccess.objects.get(pk=store.slug)
                audit = access.changes.order_by('pk').values_list(
                    'platform_account_id', 'client_request_id', 'enabled', 'version',
                )
                self.assertEqual(list(audit), [(self.platform_actor.pk, *change) for change in changes])
        self.assertEqual(self.platform_actor.audit_events.count(), audit_count)

    def test_requires_current_platform_store_management_authority_and_host(self):
        url = self.access_url(self.store)
        superuser, _, _, _, _ = self.staff_fixture(self.store, 'sl.esports.club')
        _, finance = platform_client(PlatformRoleGrant.Role.FINANCE)
        self.assert_access_state(self.store, enabled=False, version=0)
        self.assertEqual(finance.get(url).status_code, 403)
        self.assertEqual(superuser.get(url).status_code, 401)
        self.assertEqual(self.platform.get(url, HTTP_HOST='sl.esports.club').status_code, 403)
        self.assertEqual(self.platform.get(url, {'store': 'xinan'}).status_code, 400)

        self.platform_actor.grants.update(is_active=False)
        self.assertEqual(self.platform.get(url).status_code, 401)

    def test_missing_and_uninitialized_stores_are_distinct_from_unopened(self):
        uninitialized = Store.objects.create(slug='new-group-store', name='合成待初始化店',
                                             database_alias='store_b')
        self.assertEqual(self.platform.get(self.access_url(Store(pk=999999))).status_code, 404)
        self.assertEqual(self.platform.get(self.access_url(uninitialized)).status_code, 503)
