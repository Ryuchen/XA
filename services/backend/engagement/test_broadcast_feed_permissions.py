from datetime import timedelta

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store

from .models import Broadcast, ClubContent


@override_settings(
    ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
    LEGACY_FORCE_AUTH_COMPAT=False,
)
class BroadcastFeedPermissionTests(APITestCase):
    databases = {'default', 'store_b'}
    feed_url = '/api/club/feed/?page=1&kind=BIRTHDAY'
    content_url = '/api/club/content/'

    def test_feed_uses_current_boss_permission_in_each_store(self):
        shops = (
            (resolve_store(), 'sl.esports.club', 'xa.esports.club'),
            (xinan_store(), 'xa.esports.club', 'sl.esports.club'),
        )
        now = timezone.now()
        for store, _, _ in shops:
            with store_context(store):
                Broadcast.objects.create(
                    kind='BIRTHDAY', event_key='broadcast-feed-test', content=f'门店喜报 {store.slug}',
                    starts_at=now, published_at=now, expires_at=now + timedelta(hours=1),
                )
                ClubContent.objects.create(
                    code='public-rules-test', kind='ORDER_RULES', title=f'门店须知 {store.slug}',
                )

        for store, host, other_host in shops:
            with self.subTest(store=store.slug):
                with store_context(store):
                    boss = ClubAccount.objects.create_account(username='broadcast-feed-boss', account_type='BOSS')
                    token = issue_account_tokens(boss)[0]
                client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                feed = client.get(self.feed_url)
                self.assertEqual(feed.status_code, 200, feed.data)
                self.assertEqual([row['content'] for row in feed.data['data']['items']], [f'门店喜报 {store.slug}'])
                self.assertEqual(client.get(self.feed_url, HTTP_HOST=other_host).status_code, 401)

                guest = APIClient(HTTP_HOST=host)
                self.assertEqual(guest.get(self.feed_url).status_code, 401)
                public = guest.get(self.content_url)
                self.assertEqual(public.status_code, 200, public.data)
                self.assertEqual([row['title'] for row in public.data['data']], [f'门店须知 {store.slug}'])

                with store_context(store):
                    boss.can_view = False
                    boss.save(update_fields=['can_view'])
                self.assertEqual(client.get(self.content_url).data, public.data)
                restricted = client.get(self.feed_url)
                self.assertEqual(restricted.status_code, 403, restricted.data)

    def test_staff_reads_through_existing_admin_permission(self):
        with store_context(resolve_store()):
            user = make_console_user(['engagement:view'])
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]

        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')
        for url in ('/api/admin/broadcasts/', '/api/admin/broadcast-rules/'):
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.get(self.feed_url, HTTP_HOST='sl.esports.club').status_code, 403)
