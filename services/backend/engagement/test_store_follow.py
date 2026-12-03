from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError, InterfaceError
from django.db.models import F
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.retirement import preview_retirement, retire
from engagement.models import StoreFollow
from orders.tests.factories import make_console_user
from stores.closure_clock import CLOCK_SOURCE
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, StoreClosureNotice
from stores.tests_hosts import xinan_store
from users.models import PasswordLoginChallenge
from wallet.models import IdempotencyKey


@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False)
class StoreFollowTests(TestCase):
    databases = {'default', 'store_b'}
    boss_url = '/api/club/store-follow/'
    staff_url = '/api/admin/store-followers/'

    @staticmethod
    def client_for(account, host):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def test_follow_is_bound_to_store_and_membership_cycle(self):
        stores = [(resolve_store(), 'sl.esports.club', '声浪老板'), (xinan_store(), 'xa.esports.club', '兴安老板')]
        accounts, operators, bosses, staff = [], [], [], []
        for store, host, nickname in stores:
            with store_context(store):
                account = ClubAccount.objects.create_account(id=6700, account_type='BOSS',
                    username='follow-local-boss', nickname=nickname)
                employee = make_console_user(['store_follow:view', 'user:retire', 'user:ban'])
                operator = get_or_create_account_for_legacy_user(employee)
                employee.admin_membership.account = operator
                employee.admin_membership.save(update_fields=['account'])
                accounts.append(account)
                operators.append(operator)
                bosses.append(self.client_for(account, host))
                staff.append(self.client_for(operator, 'admin.esports.club'))

        for boss, reader, (_, _, nickname) in zip(bosses, staff, stores):
            empty = boss.get(self.boss_url)
            self.assertEqual(empty.status_code, 200, empty.content)
            self.assertEqual(empty.data['data'], {'following': False, 'followers_count': 0})
            first = boss.put(self.boss_url, {'following': True, 'client_request_id': 'same-local-follow'}, format='json')
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(first.data['data']['followers_count'], 1)
            listing = reader.get(self.staff_url)
            self.assertEqual(listing.status_code, 200, listing.data)
            self.assertEqual(listing.data['data']['list'][0]['nickname'], nickname)
            self.assertEqual(boss.get(self.staff_url).status_code, 403)

        mismatch = bosses[0].get(self.boss_url, HTTP_HOST=stores[1][1])
        self.assertEqual(mismatch.status_code, 401)
        first_store, first_host, _ = stores[0]
        original = {'following': True, 'client_request_id': 'same-local-follow'}
        self.assertEqual(bosses[0].put(self.boss_url, original, format='json', HTTP_HOST=stores[1][1]).status_code, 401)
        with store_context(first_store):
            account, operator = accounts[0], operators[0]
            observer = self.client_for(ClubAccount.objects.create_account(
                account_type='BOSS', username='follow-observer'), first_host)
            unapproved = make_console_user(['engagement:view'])
            account_without_permission = get_or_create_account_for_legacy_user(unapproved)
            unapproved.admin_membership.account = account_without_permission
            unapproved.admin_membership.save(update_fields=['account'])
            viewer = self.client_for(account_without_permission, 'admin.esports.club')
            self.assertEqual(viewer.get(self.staff_url).status_code, 403)

            path = f'/api/admin/users/{account.pk}/'
            reader = staff[0]
            self.assertEqual(reader.post(f'{path}ban/', {'reason': '隔离关注验收'}, format='json').status_code, 200)
            self.assertEqual(bosses[0].get(self.boss_url).status_code, 401)
            self.assertEqual(bosses[0].put(self.boss_url, original, format='json').status_code, 401)
            self.assertEqual(observer.get(self.boss_url).data['data'], {'following': False, 'followers_count': 1})
            self.assertEqual(reader.get(self.staff_url).data['data']['list'][0]['account_id'], account.pk)
            self.assertEqual(staff[1].get(self.staff_url).data['data']['total'], 1)
            self.assertEqual(reader.post(f'{path}unban/', {}, format='json').status_code, 200)
            self.assertEqual(observer.get(self.boss_url).data['data'], {'following': False, 'followers_count': 1})
            self.assertEqual(reader.get(self.staff_url).data['data']['list'][0]['account_id'], account.pk)
            self.assertEqual(bosses[0].put(self.boss_url, original, format='json').data['data'],
                             {'following': True, 'followers_count': 1, 'replayed': True})

            preview = preview_retirement(account, operator)
            self.assertTrue(preview['can_retire'], preview)
            retired = retire(account, operator, '测试老板退店', preview['confirmation_token'])
        self.assertEqual(staff[0].get(self.staff_url).data['data']['total'], 0)
        self.assertEqual(staff[1].get(self.staff_url).data['data']['total'], 1)
        self.assertEqual(bosses[0].get(self.boss_url).status_code, 401)

        with store_context(first_store):
            rejoined = rejoin_if_retired(retired)
            new_boss = self.client_for(rejoined, first_host)
        self.assertEqual(new_boss.get(self.boss_url).data['data'], {'following': False, 'followers_count': 0})
        stale = new_boss.put(self.boss_url, {'following': True, 'client_request_id': 'same-local-follow'}, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        current = {'following': True, 'client_request_id': 'new-cycle-follow'}
        self.assertEqual(new_boss.put(self.boss_url, current, format='json').status_code, 200)
        cancel = {'following': False, 'client_request_id': 'new-cycle-unfollow'}
        self.assertEqual(new_boss.put(self.boss_url, cancel, format='json').status_code, 200)
        replay = new_boss.put(self.boss_url, current, format='json')
        self.assertTrue(replay.data['data']['replayed'], replay.data)
        self.assertEqual(new_boss.get(self.boss_url).data['data'], {'following': False, 'followers_count': 0})
        conflict = new_boss.put(self.boss_url, {**current, 'following': False}, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(bosses[1].get(self.boss_url).data['data'], {'following': True, 'followers_count': 1})
        with store_context(stores[0][0]):
            memberships = list(StoreFollow.objects.order_by('business_cycle').values_list(
                'business_cycle', 'unfollowed_at'))
            self.assertEqual([(cycle, removed is None) for cycle, removed in memberships], [(1, True), (2, False)])

    def test_in_flight_follow_rechecks_the_current_login_before_using_a_request_number(self):
        store = resolve_store()
        with store_context(store):
            account = ClubAccount.objects.create_account(username='follow-session-boss', account_type='BOSS')
            original = {'following': True, 'client_request_id': 'received-before-session-change'}
            pending = {'following': False, 'client_request_id': 'pending-before-session-change'}
            client = self.client_for(account, 'sl.esports.club')
            self.assertEqual(client.put(self.boss_url, original, format='json').status_code, 200)

            authenticate = ClubAccountAuthentication.authenticate

            def authenticate_then_revoke(authenticator, request):
                result = authenticate(authenticator, request)
                ClubAccount.objects.filter(pk=account.pk).update(
                    boss_session_generation=F('boss_session_generation') + 1)
                return result

            for command in (original, pending):
                with self.subTest(request_id=command['client_request_id']):
                    client = self.client_for(account, 'sl.esports.club')
                    with patch.object(ClubAccountAuthentication, 'authenticate', authenticate_then_revoke):
                        response = client.put(self.boss_url, command, format='json')
                    account.refresh_from_db()
                    self.assertEqual(response.status_code, 401, response.data)
                    self.assertNotIn('data', response.data)
                    self.assertEqual(client.get(self.boss_url).status_code, 401)

            self.assertFalse(IdempotencyKey.objects.filter(account=account, request_id=pending['client_request_id']).exists())
            valid = self.client_for(account, 'sl.esports.club')
            self.assertEqual(valid.get(self.boss_url).data['data'], {'following': True, 'followers_count': 1})
            self.assertEqual(valid.put(self.boss_url, original, format='json').data['data'],
                             {'following': True, 'followers_count': 1, 'replayed': True})
            self.assertEqual(StoreFollow.objects.filter(account=account).count(), 1)

    def test_follow_receipt_rechecks_sms_session_after_phone_change(self):
        store = resolve_store()
        host = 'sl.esports.club'
        old_phone, new_phone = '13800001123', '13800001124'
        password = 'follow-phone-test-password'
        with store_context(store):
            account = ClubAccount.objects.create_account(account_type='BOSS', username='follow-phone-boss',
                                                         phone=old_phone, password=password)
            employee = make_console_user(['user:edit'])
            operator = get_or_create_account_for_legacy_user(employee)
            employee.admin_membership.account = operator
            employee.admin_membership.save(update_fields=['account'])
            manager = self.client_for(operator, 'admin.esports.club')

            def sms_login(phone):
                client = APIClient(HTTP_HOST=host)
                path = '/api/users/password-login/'
                data = {'audience': 'boss', 'username': account.username, 'password': password}
                with patch('users.password_login.send_verification_code') as delivery:
                    challenge = client.post(path, data, format='json').data['data']['smsChallenge']
                delivery.assert_called_once()
                sent_phone, code = delivery.call_args.args
                self.assertEqual(sent_phone, phone)
                login = client.post(path, {**data, 'smsChallenge': challenge, 'smsCode': code}, format='json')
                self.assertEqual(login.status_code, 200, login.data)
                return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + login.data['data']['token'])

            old_session = sms_login(old_phone)
            original = {'following': True, 'client_request_id': 'same-follow-through-phone-change'}
            first = old_session.put(self.boss_url, original, format='json')
            self.assertEqual(first.status_code, 200, first.data)
            for error in (DatabaseError, InterfaceError):
                with self.subTest(error=error.__name__), patch(
                        'engagement.store_follow.account_for_claims', side_effect=error('isolated account read failure')):
                    unavailable = old_session.put(self.boss_url, original, format='json')
                    self.assertEqual(unavailable.status_code, 503, unavailable.data)
                    self.assertEqual(unavailable.data['msg'], '门店账号服务暂不可用，请稍后重试')
                    self.assertNotIn('data', unavailable.data)

            authenticate = ClubAccountAuthentication.authenticate

            def authenticate_then_change_phone(authenticator, request):
                result = authenticate(authenticator, request)
                if request.path == self.boss_url:
                    update = manager.patch(f'/api/admin/users/{account.pk}/', {'phone': new_phone}, format='json')
                    self.assertEqual(update.status_code, 200, update.data)
                return result

            with patch.object(ClubAccountAuthentication, 'authenticate', authenticate_then_change_phone):
                stale = old_session.put(self.boss_url, original, format='json')
            self.assertEqual(stale.status_code, 401, stale.data)
            self.assertNotIn('data', stale.data)
            self.assertEqual(old_session.get(self.boss_url).status_code, 401)

            PasswordLoginChallenge.objects.filter(account=account).update(
                sms_sent_at=timezone.now() - timedelta(seconds=61))
            fresh = sms_login(new_phone)
            self.assertEqual(fresh.put(self.boss_url, original, format='json').data['data'],
                             {**first.data['data'], 'replayed': True})
            self.assertEqual(old_session.put(self.boss_url, original, format='json').status_code, 401)
            self.assertEqual(StoreFollow.objects.filter(account=account).count(), 1)
            self.assertEqual(IdempotencyKey.objects.filter(account=account).count(), 1)

    def test_closed_store_allows_read_and_unfollow_but_blocks_new_follow(self):
        store = resolve_store()
        with store_context(store):
            boss = ClubAccount.objects.create_account(username='closure-follow-boss', account_type='BOSS')
            client = self.client_for(boss, 'sl.esports.club')
            self.assertEqual(client.put(self.boss_url, {'following': 'true', 'client_request_id': 'invalid'},
                                         format='json').status_code, 400)
            self.assertEqual(client.get(self.boss_url).data['data'], {'following': False, 'followers_count': 0})
            self.assertFalse(StoreFollow.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(account=boss).exists())
            original = {'following': True, 'client_request_id': 'before-closure'}
            self.assertEqual(client.put(self.boss_url, original, format='json').status_code, 200)
        actor = PlatformAccount.objects.create(username='closure-store-follow-actor')
        now = timezone.now()
        StoreClosureNotice.objects.create(store=store, applicant=actor, reason_category='OPERATOR_REQUEST',
            reason='测试关店公示', started_at=now, notice_policy_version='SA02_NOTICE_30D_V1', notice_days=30,
            earliest_settlement_at=now + timedelta(days=30), client_request_id='closure-store-follow',
            request_fingerprint='b' * 64, clock_source=CLOCK_SOURCE, clock_identity='sqlite-test:default')
        self.assertEqual(client.get(self.boss_url).data['data'], {'following': True, 'followers_count': 1})
        self.assertTrue(client.put(self.boss_url, original, format='json').data['data']['replayed'])
        removed = client.put(self.boss_url, {'following': False, 'client_request_id': 'after-closure'}, format='json')
        self.assertEqual(removed.data['data'], {'following': False, 'followers_count': 0})
        blocked = client.put(self.boss_url, {'following': True, 'client_request_id': 'blocked'}, format='json')
        self.assertEqual((blocked.status_code, blocked.data['errorCode']), (409, 'STORE_CLOSURE_RESTRICTED'))
        with store_context(store):
            self.assertFalse(IdempotencyKey.objects.filter(account=boss, request_id='blocked').exists())
