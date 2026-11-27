from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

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
                employee = make_console_user(['store_follow:view', 'user:retire'])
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
        with store_context(first_store):
            account, operator = accounts[0], operators[0]
            unapproved = make_console_user(['engagement:view'])
            account_without_permission = get_or_create_account_for_legacy_user(unapproved)
            unapproved.admin_membership.account = account_without_permission
            unapproved.admin_membership.save(update_fields=['account'])
            viewer = self.client_for(account_without_permission, 'admin.esports.club')
            self.assertEqual(viewer.get(self.staff_url).status_code, 403)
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
