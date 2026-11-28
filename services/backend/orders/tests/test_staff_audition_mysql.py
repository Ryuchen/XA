"""SA05 through the real store APIs, MySQL locks and the wallet ledger."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from urllib.parse import urlsplit

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from chat.models import ChatSession
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_settlement_time, require_disposable_mysql
from engagement.models import ClubOperationConfig, DefaultPaymentSource
from orders.models import Order, StaffAudition
from orders.tasks import expire_staff_auditions
from orders.tests import test_audition_recording, test_release_flow as release_flow
from orders.tests.factories import make_provider
from site_messages.models import Message
from stores.context import current_store, resolve_store, store_context
from stores.models import Store
from wallet.models import Wallet


USER = '/api/orders/staff-auditions/'
STAFF = '/api/admin/staff-auditions/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections and 'store_b' in connections
            and connections['default'].vendor == 'mysql', 'Requires isolated two-store MySQL')
@override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PROVIDER_WECHAT_GATE_ENABLED=True)
class StaffAuditionMySQLTest(TransactionTestCase):
    databases = {'default', *settings.STORE_DATABASE_ALIASES}
    login = release_flow.ReleaseFlowTest.login
    ok = release_flow.ReleaseFlowTest.ok
    recharge = release_flow.ReleaseFlowTest.recharge
    prepare = test_audition_recording.AuditionRecordingTests.prepare
    upload = test_audition_recording.AuditionRecordingTests.upload

    def test_single_paid_once(self):
        self.exercise(1)

    def test_double_paid_once(self):
        self.exercise(2)

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True)
    def test_paused_book_defers_confirmed_payment_but_keeps_original_result(self):
        self.exercise(1, pause_book=True)

    def test_timeout_releases_group_without_charging(self):
        self.exercise(1, expired=True)

    def test_double_timeout_releases_group_without_charging(self):
        self.exercise(2, expired=True)

    def exercise(self, count, *, expired=False, pause_book=False):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        routes = (('shenglang', 'sl.esports.club', 'store_a'), ('xinan', 'xa.esports.club', 'store_b'))
        stores = {slug: self.store(slug, alias) for slug, _, alias in routes}
        for slug, host, _ in routes:
            with self.subTest(store=slug), store_context(stores[slug]):
                self.client = APIClient(HTTP_HOST=host)
                release_flow.ReleaseFlowTest.setUp(self)
                self.scenario(slug, count, expired=expired, pause_book=pause_book)

    @staticmethod
    def store(slug, alias):
        Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
        })
        return resolve_store(slug)

    def post(self, path, data):
        return self.client.post(path, data, format='json')

    def post_concurrently(self, paths, payload, staff):
        store = current_store()
        host = self.client.defaults['HTTP_HOST']
        token = issue_account_tokens(staff)[0]
        barrier = Barrier(2)

        def execute(path):
            try:
                with store_context(store):
                    client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                    barrier.wait(timeout=5)
                    return client.post(path, payload, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [executor.submit(execute, path) for path in paths]
            return [result.result(timeout=15) for result in results]

    def scenario(self, slug, count, *, expired, pause_book):
        staff = self.accounts[self.admin.pk]
        boss = self.accounts[self.boss.pk]
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'chat:view', 'chat:supervise']
        role.save(update_fields=['permissions'])
        ClubOperationConfig.objects.get_or_create(pk=1)
        if pause_book:
            from wallet.models import WalletBookWriteGate
            from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes
            WalletBookWriteGate.objects.get_or_create(pk=1)
        session = ChatSession.objects.create(account=boss, claimed_by=staff)
        self.service.billing_provider_count = count
        self.service.fulfillment_provider_count = count
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        self.ok(self.recharge())
        group = self.ok(self.post(f'{STAFF}groups/', {'name': '联调派单组', 'member_ids': [staff.pk]}))
        self.login(self.boss)
        payload = {'session_id': session.pk, 'service_id': self.service.pk, 'client_request_id': 'commission-1'}
        item = self.ok(self.post(USER, payload))
        self.assertEqual(self.ok(self.post(USER, payload))['id'], item['id'])
        second = self.ok(self.post(USER, {**payload, 'client_request_id': 'commission-2'}))
        self.login(self.admin)
        launch = {'group_id': group['id']}
        if not expired:
            paths = [f"{STAFF}{entry['id']}/open/" for entry in (item, second)]
            opened = self.post_concurrently(paths, launch, staff)
            self.assertEqual(sorted(row.status_code for row in opened), [200, 409])
            if opened[1].status_code == 200:
                item, second = second, item
        else:
            self.ok(self.post(f"{STAFF}{item['id']}/open/", launch))
        detail = f"{USER}{item['id']}/"
        work = f"{STAFF}{item['id']}/"
        self.assertEqual(self.client.get(f'{work}execute/').status_code, 405)
        self.assertEqual(self.post(STAFF, {}).status_code, 405)
        self.ok(self.post(f'{work}open/', launch))
        self.assertEqual(self.post(f"{STAFF}{second['id']}/open/", launch).status_code, 409)
        self.assertEqual(self.post(f'{work}execute/', {'confirmation_id': 1, 'client_request_id': 'early'}).status_code, 409)

        lead = self.prepare(self.provider)
        recording = self.upload(self.provider, '本人试音')
        data = {'recording_id': recording['id']}
        recordings = {lead.pk: recording['id']}
        providers = [lead.pk]
        if count == 2:
            partner = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
            partner_account = self.prepare(partner)
            roster = self.ok(self.client.get(f'{detail}teammates/'))['items']
            self.assertIn(partner_account.pk, [entry['account_id'] for entry in roster])
            data['partner_id'] = partner_account.pk
            providers.append(partner_account.pk)
        candidate = self.ok(self.post(f'{detail}candidates/', data))
        self.assertEqual(self.ok(self.post(f'{detail}candidates/', data))['id'], candidate['id'])
        self.login(self.boss)
        quote_payload = {'candidate_id': candidate['id'], 'payment_method': 'WALLET'}
        if count == 2:
            self.assertEqual(self.post(f'{detail}quote/', quote_payload).status_code, 409)
            partner_recording = self.upload(partner, '队友本人试音')
            recordings[partner_account.pk] = partner_recording['id']
            self.ok(self.post(f"{detail}candidates/{candidate['id']}/confirm/", {'recording_id': partner_recording['id']}))
            self.login(self.boss)
        listing = self.ok(self.client.get(detail))['candidates'][0]
        self.assertTrue(listing['ready'])
        self.assertEqual(len(listing['members']), count)
        self.assertEqual({member['account_id']: member['recording']['id'] for member in listing['members']}, recordings)
        other_host = 'xa.esports.club' if slug == 'shenglang' else 'sl.esports.club'
        self.assertIn(self.client.get(detail, HTTP_HOST=other_host).status_code, (401, 403))
        audio_urls = []
        for member in listing['members']:
            url = urlsplit(member['recording']['audio_url'])
            audio_path = f'{url.path}?{url.query}' if url.query else url.path
            audio_urls.append(audio_path)
            response = self.client.get(audio_path, HTTP_RANGE='bytes=0-43')
            self.assertEqual(response.status_code, 206)
            self.assertEqual(b''.join(response.streaming_content)[:4], b'RIFF')
            if url.query:
                self.assertEqual(self.client.get(audio_path, HTTP_HOST=other_host).status_code, 400)
            self.assertEqual(self.client.get(url.path, HTTP_HOST=other_host).status_code, 404)
        quote = self.ok(self.post(f'{detail}quote/', quote_payload))
        authorized = {'quote_token': quote['quote_token'], 'client_request_id': 'confirm-1'}
        self.login(self.admin)
        self.assertEqual(self.post(f'{detail}confirm/', authorized).status_code, 404)
        self.login(self.boss)
        previous = self.ok(self.post(f'{detail}confirm/', authorized))['confirmation']
        self.assertEqual(self.ok(self.post(f'{detail}confirm/', authorized))['confirmation']['id'], previous['id'])
        confirmation = self.ok(self.post(f'{detail}confirm/', {**authorized, 'client_request_id': 'confirm-2'}))['confirmation']
        self.assertNotEqual(previous['id'], confirmation['id'])
        self.assertFalse(Order.objects.exists())
        self.login(self.admin)
        execute = {'confirmation_id': confirmation['id'], 'client_request_id': 'execute-1'}
        self.assertEqual(self.post(f'{work}execute/', {**execute, 'confirmation_id': previous['id']}).status_code, 409)
        self.assertFalse(Order.objects.exists())
        wallet = Wallet.objects.get(account=boss)
        self.assertEqual(wallet.balance, 21000)
        prior_entries = list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount'))
        if expired:
            deadline = StaffAudition.objects.get(pk=item['id']).expires_at
            with mysql_settlement_time(deadline + timedelta(seconds=1)):
                if count == 1:
                    self.assertGreaterEqual(expire_staff_auditions.apply(headers={'store_slug': slug}).get(), 1)
                    self.assertEqual(expire_staff_auditions.apply(headers={'store_slug': slug}).get(), 0)
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                self.login(self.boss)
                for audio_path in audio_urls:
                    self.assertEqual(self.client.get(audio_path).status_code, 404)
                self.login(self.admin)
            self.assertEqual(self.ok(self.client.get(work))['status'], 'EXPIRED')
            self.assertIsNone(StaffAudition.objects.get(pk=item['id']).active_group_id)
            self.assertEqual(Message.objects.filter(recipient_account=boss, title='客服代派试音已超时',
                action_url=f'/staff-auditions/{item["id"]}').count(), 1)
            self.assertFalse(Order.objects.exists())
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 21000)
            self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), prior_entries)
            print(f'SA05 {slug} audition={item["id"]} expired balance=21000 order=none', flush=True)
        else:
            if pause_book:
                self.assertTrue(pause_wallet_writes('audition-execution-pause'))
                blocked = self.post(f'{work}execute/', execute)
                self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
                self.assertEqual(StaffAudition.objects.get(pk=item['id']).status, 'CONFIRMED')
                self.assertFalse(Order.objects.exists())
                self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), prior_entries)
                self.assertTrue(resume_wallet_writes('audition-execution-pause', expected_coin_units=10))
            self.service.price += 100
            self.service.save(update_fields=['price'])
            self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
            self.assertFalse(Order.objects.exists())
            self.service.price -= 100
            self.service.save(update_fields=['price'])
            outcomes = [self.ok(response) for response in self.post_concurrently([f'{work}execute/'] * 2, execute, staff)]
            outcome = outcomes[0]
            self.assertEqual(outcomes[1]['order_id'], outcome['order_id'])
            if pause_book:
                self.assertTrue(pause_wallet_writes('audition-execution-replay'))
            self.assertEqual(self.ok(self.post(f'{work}execute/', execute))['order_id'], outcome['order_id'])
            self.assertEqual(self.post(f'{work}execute/', {**execute, 'confirmation_id': previous['id']}).status_code, 409)
            order = Order.objects.get(pk=outcome['order_id'])
            self.assertEqual(Order.objects.count(), 1)
            self.assertEqual((order.status, order.payment_status), ('GRABBED', 'PAID'))
            self.assertEqual((order.responsible_staff_id, order.funding_confirmation['confirmed_by_account_id'],
                              order.funding_confirmation['confirmation_id']), (staff.pk, boss.pk, confirmation['id']))
            self.assertEqual(set(order.providers.values_list('provider_account_id', flat=True)), set(providers))
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount', 'operator_account_id')),
                             [('PAY', -10000 * count, staff.pk)])
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 21000 - 10000 * count)
            self.assertEqual(list(DefaultPaymentSource.objects.filter(snapshot__order=order).values_list('kind', 'amount')),
                             [('PREPAID', 10000 * count)])
            self.assertEqual(Message.objects.filter(recipient_account=boss, related_order_id=order.pk,
                                                    title='客服已按你的试音确认付款派单').count(), 1)
            self.ok(self.post(f"{STAFF}{second['id']}/open/", launch))
            for player in ([self.provider, partner] if count == 2 else [self.provider]):
                self.login(player)
                assigned = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
                self.assertEqual(assigned['status'], 'GRABBED')
            print(f'SA05 {slug} audition={item["id"]} order={order.order_no} boss={boss.pk} '
                  f'staff={staff.pk} providers={providers} wallet=21000/{wallet.balance}', flush=True)
