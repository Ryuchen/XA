from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from orders.tests.factories import make_provider
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from users.views import ProviderStatsView
from wallet.models import Transaction, Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
class ProviderStatsCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    path = '/api/users/provider-stats/'
    wallet_id = 63031

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.hosts = {self.left.slug: 'sl.esports.club', self.right.slug: 'xa.esports.club'}
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=list(self.hosts.values())))
        for store in (self.left, self.right):
            StoreDomain.objects.update_or_create(hostname=self.hosts[store.slug], defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)

    def client_for(self, store, account):
        token, _ = issue_account_tokens(account)
        return APIClient(HTTP_HOST=self.hosts[store.slug], HTTP_AUTHORIZATION=f'Bearer {token}')

    def stats(self, client):
        response = client.get(self.path)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def post_income(self, amount):
        with transaction.atomic():
            wallet = Wallet.objects.select_for_update().get(pk=self.wallet_id)
            before = wallet.balance
            wallet.balance += amount
            wallet.save(update_fields=['balance'])
            Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME,
                amount=amount, balance_before=before, balance_after=wallet.balance,
                coin_units_per_coin=wallet.coin_units_per_coin)

    def account_with_income(self, store, amount):
        with store_context(store):
            account = ClubAccount.objects.create_account(pk=63033, username='provider-statistics', account_type='PROVIDER')
            Wallet.objects.create(pk=self.wallet_id, account=account)
            self.post_income(amount)
            return self.client_for(store, account)

    def test_in_flight_stats_keep_old_unit_and_trend_when_cutover_posts_new_income(self):
        left_client = self.account_with_income(self.left, 19)
        right_client = self.account_with_income(self.right, 12)
        started, continue_read = Event(), Event()
        original_trend = ProviderStatsView._income_trend

        def wait_before_trend(view, *args, **kwargs):
            started.set()
            if not continue_read.wait(10):
                raise TimeoutError('收益趋势读取等待超时')
            return original_trend(view, *args, **kwargs)

        def read_stats():
            try:
                return self.stats(left_client)
            finally:
                connections.close_all()

        with (patch.object(ProviderStatsView, '_income_trend', autospec=True, side_effect=wait_before_trend),
              ThreadPoolExecutor(max_workers=1) as worker):
            original = worker.submit(read_stats)
            try:
                self.assertTrue(started.wait(10))
                with store_context(self.left):
                    self.assertTrue(pause_wallet_writes('stats-cutover'))
                    self.assertTrue(convert_live_wallets(pause_request_id='stats-cutover')['changed'])
                    self.assertTrue(resume_wallet_writes('stats-cutover', expected_coin_units=100))
                    self.post_income(19)
            finally:
                continue_read.set()
            old = original.result(timeout=10)

        self.assertEqual((old.get('coin_units_per_coin', 10), old['total_income'], old['income_trend'][-1]['income']),
                         (10, 19, 19))
        current = self.stats(left_client)
        self.assertEqual((current['coin_units_per_coin'], current['total_income'], current['income_trend'][-1]['income']),
                         (100, 209, 209))
        with store_context(self.left):
            rows = Transaction.objects.filter(wallet_id=self.wallet_id).order_by('pk').values_list('amount', 'coin_units_per_coin')
            self.assertEqual(list(rows), [(19, 10), (19, 100)])
            self.assertEqual(Wallet.objects.get(pk=self.wallet_id).balance, 209)
        right = self.stats(right_client)
        self.assertEqual((right.get('coin_units_per_coin', 10), right['total_income']), (10, 12))

    def test_paused_stats_never_bind_wallet_and_missing_income_does_not_hide_order_stats(self):
        with store_context(self.left):
            legacy = make_provider()
            provider = get_or_create_account_for_legacy_user(legacy)
            wallet = get_wallet(user=legacy, bind_missing=False)
            Wallet.objects.filter(pk=wallet.pk).update(account=None)
            Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME, amount=4,
                balance_before=0, balance_after=4, coin_units_per_coin=10)
            Wallet.objects.filter(pk=wallet.pk).update(balance=4)
            legacy_client = self.client_for(self.left, provider)
            unknown = ClubAccount.objects.create_account(username='stats-missing-wallet', account_type='PROVIDER')
            unknown_client = self.client_for(self.left, unknown)
            self.assertTrue(pause_wallet_writes('stats-read-only'))

            matched = self.stats(legacy_client)
            self.assertEqual((matched['total_income'], matched['income_trend'][-1]['income']), (4, 4))
            self.assertIsNone(Wallet.objects.get(pk=wallet.pk).account_id)
            missing = self.stats(unknown_client)
            self.assertIsNone(missing['total_income'])
            self.assertIsNone(missing['income_trend'])
            self.assertEqual(missing['active_orders'], 0)
            self.assertIn('escort_status', missing)
            self.assertFalse(Wallet.objects.filter(account=unknown).exists())
