from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from engagement import h5_publishing
from engagement.models import H5Page, H5PageVersion
from engagement import test_h5_publishing as fixtures
from console.models import AdminAuditLog
from stores.context import resolve_store
from wallet.models import IdempotencyKey


@skipUnless(connection.vendor == 'mysql', 'Requires isolated MySQL row locks')
@override_settings(ALLOWED_HOSTS=['admin.esports.club', 'sl.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
class H5FirstPublishMySQLTests(TransactionTestCase):
    staff = fixtures.H5PublishingTests.staff
    client_for = fixtures.H5PublishingTests.client_for

    def test_two_staff_first_publications_create_one_version_and_receipt(self):
        store = resolve_store()
        store.introduction = '隔离测试的门店介绍'
        store.content_compliance_enabled = False
        store.save(update_fields=['introduction', 'content_compliance_enabled'])
        actors = [self.staff(store, f'h5-race-{index}', ['engagement:view', 'engagement:edit'])
                  for index in range(2)]
        clients = [self.client_for(actor) for actor in actors]
        barrier = Barrier(2, timeout=15)
        lock_page = h5_publishing._locked_page
        path = '/api/admin/h5-pages/INTRODUCTION/publish/'

        def contenders(kind, *, create):
            barrier.wait()
            return lock_page(kind, create=create)

        def publish(index):
            try:
                response = clients[index].post(path, {
                    'expected_version': 0, 'client_request_id': f'first-h5-race-{index}',
                    'copyright_confirmed': True,
                }, format='json')
                return response.status_code, response.data
            finally:
                connections.close_all()

        with patch.object(h5_publishing, '_locked_page', contenders), ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(publish, range(2)))
        self.assertEqual(sorted(status for status, _ in outcomes), [201, 409], outcomes)
        winner = next(body['data'] for status, body in outcomes if status == 201)
        page = H5Page.objects.get(kind='INTRODUCTION')
        self.assertEqual((H5PageVersion.objects.count(), page.revision, page.current_version.version), (1, 1, 1))
        self.assertEqual(AdminAuditLog.objects.filter(resource='h5-page-publish').count(), 1)
        self.assertEqual(IdempotencyKey.objects.filter(request_id__startswith='first-h5-race-').count(), 1)
        public = APIClient(HTTP_HOST='sl.esports.club').get(winner['jsonPath'])
        self.assertEqual(public.status_code, 200, public.content)

    def test_two_staff_withdrawals_keep_the_page_unpublished_after_replays(self):
        store = resolve_store()
        store.introduction = '隔离测试的撤回页面'
        store.content_compliance_enabled = False
        store.save(update_fields=['introduction', 'content_compliance_enabled'])
        actors = [self.staff(store, f'h5-withdraw-{index}', ['engagement:view', 'engagement:edit'])
                  for index in range(2)]
        clients = [self.client_for(actor) for actor in actors]
        publish_path = '/api/admin/h5-pages/INTRODUCTION/publish/'
        publish_payload = {'expected_version': 0, 'client_request_id': 'h5-initial-publish', 'copyright_confirmed': True}
        initial = clients[0].post(publish_path, publish_payload, format='json')
        self.assertEqual(initial.status_code, 201, initial.data)
        paths = [initial.data['data'][key] for key in ('publicPath', 'jsonPath')]
        public = APIClient(HTTP_HOST='sl.esports.club')
        for path in paths:
            self.assertEqual(public.get(path).status_code, 200)

        barrier = Barrier(2, timeout=15)
        lock_page = h5_publishing._locked_page
        withdraw_path = '/api/admin/h5-pages/INTRODUCTION/withdraw/'

        def contenders(kind, *, create):
            barrier.wait()
            return lock_page(kind, create=create)

        def payload(index):
            return {'expected_version': 1, 'client_request_id': f'h5-withdraw-race-{index}', 'reason': '隔离测试撤回'}

        def withdraw(index):
            try:
                response = clients[index].post(withdraw_path, payload(index), format='json')
                return response.status_code, response.data
            finally:
                connections.close_all()

        with patch.object(h5_publishing, '_locked_page', contenders), ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(withdraw, range(2)))
        self.assertEqual(sorted(status for status, _ in outcomes), [200, 409], outcomes)
        winner = next(index for index, (status, _) in enumerate(outcomes) if status == 200)
        repeated = clients[winner].post(withdraw_path, payload(winner), format='json')
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertTrue(repeated.data['data']['replayed'])
        blocked = clients[1 - winner].post(withdraw_path, payload(1 - winner), format='json')
        self.assertEqual(blocked.status_code, 409, blocked.data)
        old_publish = clients[0].post(publish_path, publish_payload, format='json')
        self.assertEqual(old_publish.status_code, 200, old_publish.data)
        self.assertTrue(old_publish.data['data']['replayed'])

        page = H5Page.objects.get(kind='INTRODUCTION')
        self.assertEqual((H5PageVersion.objects.count(), page.revision, page.current_version_id), (1, 1, None))
        self.assertEqual(AdminAuditLog.objects.filter(resource='h5-page-withdraw').count(), 1)
        self.assertEqual(IdempotencyKey.objects.filter(request_id__startswith='h5-withdraw-race-').count(), 1)
        for path in paths:
            response = public.get(path)
            self.assertEqual(response.status_code, 404, response.content)
            self.assertEqual(response['Cache-Control'], 'no-store')

    def _checked_mixed_overlap(self, first_action):
        store = resolve_store()
        store.introduction = '最初公开版本'
        store.content_compliance_enabled = False
        store.save(update_fields=['introduction', 'content_compliance_enabled'])
        publisher = self.client_for(self.staff(store, 'pub-mixed', ['engagement:view', 'engagement:edit']))
        editor = self.client_for(self.staff(store, 'wd-mixed', ['engagement:view', 'engagement:edit']))
        base = '/api/admin/h5-pages/INTRODUCTION/'
        initial_payload = {'expected_version': 0, 'client_request_id': 'mixed-initial', 'copyright_confirmed': True}
        initial = publisher.post(base + 'publish/', initial_payload, format='json')
        self.assertEqual(initial.status_code, 201, initial.data)
        store.introduction = '新版公开内容'
        store.save(update_fields=['introduction'])
        public = APIClient(HTTP_HOST='sl.esports.club')
        paths = [initial.data['data'][key] for key in ('publicPath', 'jsonPath')]
        pub_payload = {'expected_version': 1, 'client_request_id': 'mixed-publish',
                       'copyright_confirmed': True, 'expected_published': True}
        wd_payload = {'expected_version': 1, 'client_request_id': 'mixed-withdraw',
                      'reason': '隔离测试撤下', 'expected_published': True}
        locked = Event()
        attempted = Event()
        lock_page = h5_publishing._locked_page
        actor = local()

        def ordered_lock(kind, *, create):
            if actor.action == first_action:
                page = lock_page(kind, create=create)
                locked.set()
                if not attempted.wait(10):
                    raise AssertionError('The second request did not reach the page lock')
                return page
            if not locked.wait(10):
                raise AssertionError('The first request did not acquire the page lock')
            attempted.set()
            return lock_page(kind, create=create)

        def post(action):
            actor.action = action
            try:
                client, body = (publisher, pub_payload) if action == 'publish' else (editor, wd_payload)
                response = client.post(base + action + '/', body, format='json')
                return response.status_code, response.data
            finally:
                connections.close_all()

        actions = ('publish', 'withdraw')
        with patch.object(h5_publishing, '_locked_page', ordered_lock), ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = dict(zip(actions, pool.map(post, actions)))
        expected = (201, 409) if first_action == 'publish' else (409, 200)
        self.assertEqual(tuple(outcomes[action][0] for action in actions), expected, outcomes)
        replay = publisher.post(base + 'publish/', initial_payload, format='json')
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.data['data']['replayed'])
        page = H5Page.objects.get(kind='INTRODUCTION')
        if first_action == 'withdraw':
            self.assertEqual((page.revision, page.current_version_id), (1, None))
            self.assertFalse(IdempotencyKey.objects.filter(request_id='mixed-publish').exists())
            for path in paths:
                response = public.get(path)
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response['Cache-Control'], 'no-store')
            listing = publisher.get('/api/admin/h5-pages/').data['data']['list']
            refreshed = next(item for item in listing if item['kind'] == 'INTRODUCTION')
            deliberate = publisher.post(base + 'publish/', {
                **pub_payload, 'client_request_id': 'mixed-confirmed-republish',
                'expected_version': refreshed['revision'], 'expected_published': refreshed['published'],
            }, format='json')
            self.assertEqual(deliberate.status_code, 201, deliberate.data)
            page.refresh_from_db()
        self.assertEqual((page.revision, page.current_version.version), (2, 2))
        for path in paths:
            response = public.get(path)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIn('新版公开内容', response.content.decode())
            self.assertNotIn('最初公开版本', response.content.decode())

    def test_mixed_publish_first(self):
        self._checked_mixed_overlap('publish')

    def test_mixed_withdraw_first_blocks_stale_guarded_publish(self):
        self._checked_mixed_overlap('withdraw')
