from io import StringIO
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.core.management.base import CommandError
from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, LegacyAccountMap
from common.mysql_test_support import require_disposable_mysql
from orders.amount_contract import order_amount_units
from stores.context import store_context
from stores.models import Store, StoreDomain
from stores.provision_claim import reserve_claim
from stores.provisioning import _initialize_store_data
from wallet.book_write_gate import WalletBookWritePaused
from wallet.models import SystemConfig, Transaction, Wallet, WalletBookPause, WalletBookWriteGate, WALLET_COIN_UNITS_KEY
from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and connection.vendor == 'mysql' and 'store_a' in connections,
            'Requires the registered isolated MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True)
class WalletBookProvisioningTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.store = Store.objects.create(slug='precision-bootstrap', name='百分位隔离店', database_alias='store_a',
                                          status=Store.Status.PROVISIONING)
        self.other = Store.objects.create(slug='precision-neighbor', name='原单位隔离店', database_alias='store_b',
                                           status=Store.Status.CONFIGURING, initialized_at=timezone.now())
        for store in (self.store, self.other):
            with store_context(store):
                # The real migration seeds this row. Django flushes the shared
                # disposable test schema between these test methods.
                WalletBookWriteGate.objects.get_or_create(pk=1)

    def initialize(self, *, resume_claim=None):
        if resume_claim is None:
            resume_claim = reserve_claim(self.store, admin_username='wallet-bootstrap-admin')
        _initialize_store_data(self.store, stdout=StringIO(), admin_username='wallet-bootstrap-admin',
                               password_env=None, admin_password='Provisioned-Local-Test-Admin-849!',
                               admin_phone='13800009428', admin_nickname='首位测试管理员', resume_claim=resume_claim)

    def test_initial_wallets_use_the_shared_hundredth_contract_and_retry_after_interruption(self):
        from stores.provisioning import _bootstrap_admin

        claim = reserve_claim(self.store, admin_username='wallet-bootstrap-admin')
        self.assertEqual(claim.wallet_coin_units_per_coin, 100)
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
            with self.assertRaisesMessage(CommandError, '百分位'):
                self.initialize(resume_claim=claim)
            with store_context(self.store):
                self.assertFalse(SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).exists())
        with patch('stores.provisioning._bootstrap_admin', side_effect=CommandError('隔离测试中断')):
            with self.assertRaisesMessage(CommandError, '隔离测试中断'):
                self.initialize()
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, Store.Status.PROVISIONING)
        self.assertIsNone(self.store.initialized_at)
        with store_context(self.store):
            self.assertEqual(SystemConfig.objects.get(key=WALLET_COIN_UNITS_KEY).value, '100')
            original = Wallet.objects.get(user__username=settings.PLATFORM_SYSTEM_USERNAME)
            self.assertEqual((original.coin_units_per_coin, original.balance), (100, 0))
            self.assertFalse(ClubAccount.objects.exists())
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
            with self.assertRaisesMessage(CommandError, '百分位'):
                self.initialize()
        with patch('stores.provisioning._bootstrap_admin', wraps=_bootstrap_admin) as bootstrap:
            self.initialize()
        bootstrap.assert_called_once()
        self.assertEqual(self.store.status, Store.Status.CONFIGURING)
        with store_context(self.store):
            self.assertEqual(Wallet.objects.get(user__username=settings.PLATFORM_SYSTEM_USERNAME).pk, original.pk)
            admin = ClubAccount.objects.get(username='wallet-bootstrap-admin')
            wallet = Wallet.objects.get(user__username=admin.username)
            self.assertEqual((wallet.account_id, wallet.coin_units_per_coin), (admin.pk, 100))
            for role in ('BOSS', 'PROVIDER'):
                owner = ClubAccount.objects.create_account(username=f'bootstrap-{role.lower()}', account_type=role)
                self.assertEqual(get_wallet(account=owner).coin_units_per_coin, 100)
            self.assertEqual(order_amount_units(), 100)
        with store_context(self.other):
            self.assertFalse(SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).exists())
            self.assertEqual(Wallet.objects.get(user__username=settings.PLATFORM_SYSTEM_USERNAME).coin_units_per_coin, 10)
            self.assertEqual(order_amount_units(), 10)

    def test_initialization_refuses_a_nonempty_financial_book(self):
        with store_context(self.store):
            system_wallet = Wallet.objects.get(user__username=settings.PLATFORM_SYSTEM_USERNAME)
            Transaction.objects.create(wallet=system_wallet, tx_type='ADJUST', amount=0,
                                       balance_before=0, balance_after=0)
        with self.assertRaisesMessage(CommandError, '资金'):
            self.initialize()
        self.store.refresh_from_db()
        self.assertIsNone(self.store.initialized_at)
        with store_context(self.store):
            self.assertFalse(SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).exists())
            self.assertEqual(Wallet.objects.get(pk=system_wallet.pk).coin_units_per_coin, 10)
            self.assertFalse(get_user_model().objects.filter(username='wallet-bootstrap-admin').exists())
            self.assertEqual(Transaction.objects.count(), 1)

    def test_retry_after_first_admin_committed_preserves_the_original_accounts_and_wallets(self):
        claim = reserve_claim(self.store, admin_username='wallet-bootstrap-admin')
        with patch.object(Store, 'save', side_effect=RuntimeError('目录初始化登记中断')):
            with self.assertRaisesMessage(RuntimeError, '目录初始化登记中断'):
                self.initialize(resume_claim=claim)
        self.store.refresh_from_db()
        self.assertIsNone(self.store.initialized_at)
        with store_context(self.store):
            staff = ClubAccount.objects.get(username=claim.admin_username, account_type='STAFF')
            wallets = list(Wallet.objects.order_by('pk').values_list('pk', 'coin_units_per_coin'))
            self.assertEqual(len(wallets), 2)
            self.assertEqual([units for _, units in wallets], [100, 100])
            original_wallet = Wallet.objects.get(user__username=staff.username)
            Wallet.objects.filter(pk=original_wallet.pk).update(account=None)
        self.initialize(resume_claim=claim)
        with store_context(self.store):
            self.assertEqual(ClubAccount.objects.get(username=claim.admin_username).pk, staff.pk)
            self.assertEqual(list(Wallet.objects.order_by('pk').values_list('pk', 'coin_units_per_coin')), wallets)
            self.assertEqual(Wallet.objects.get(account=staff).pk, original_wallet.pk)
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, Store.Status.CONFIGURING)

    def test_first_admin_waits_if_the_wallet_book_pauses_after_initialization(self):
        from stores.provisioning import _bootstrap_admin

        def pause_before_opening(*args, **kwargs):
            self.assertTrue(pause_wallet_writes('pause-before-first-admin'))
            return _bootstrap_admin(*args, **kwargs)

        with patch('stores.provisioning._bootstrap_admin', side_effect=pause_before_opening):
            with self.assertRaises(WalletBookWritePaused):
                self.initialize()
        self.store.refresh_from_db()
        self.assertIsNone(self.store.initialized_at)
        with store_context(self.store):
            self.assertFalse(ClubAccount.objects.exists())
            self.assertEqual(Wallet.objects.count(), 1)
            system_wallet = Wallet.objects.get(user__username=settings.PLATFORM_SYSTEM_USERNAME)
        with self.assertRaisesMessage(CommandError, '停写'):
            self.initialize()
        with store_context(self.store):
            self.assertTrue(resume_wallet_writes('pause-before-first-admin', expected_coin_units=100))
            pause = WalletBookPause.objects.get(pk='pause-before-first-admin')
            self.assertEqual(pause.resumed_coin_units, 100)
            WalletBookPause.objects.filter(pk=pause.pk).update(resumed_coin_units=10)
        with self.assertRaisesMessage(CommandError, '停写'):
            self.initialize()
        with store_context(self.store):
            self.assertFalse(ClubAccount.objects.exists())
            WalletBookPause.objects.filter(pk=pause.pk).update(resumed_coin_units=100)
        self.initialize()
        self.assertEqual(self.store.status, Store.Status.CONFIGURING)
        with store_context(self.store):
            self.assertEqual(WalletBookPause.objects.get(pk=pause.pk).resumed_at, pause.resumed_at)
            self.assertEqual(Wallet.objects.get(user__username=settings.PLATFORM_SYSTEM_USERNAME).pk, system_wallet.pk)
            admin = ClubAccount.objects.get(username='wallet-bootstrap-admin')
            self.assertEqual(Wallet.objects.get(account=admin).coin_units_per_coin, 100)

    def test_legacy_reservation_retains_its_unit_when_switches_are_enabled_before_retry(self):
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
            claim = reserve_claim(self.store, admin_username='wallet-bootstrap-admin')
            with patch.object(Store, 'save', side_effect=RuntimeError('十分位目录登记中断')):
                with self.assertRaisesMessage(RuntimeError, '十分位目录登记中断'):
                    self.initialize(resume_claim=claim)
        self.store.refresh_from_db()
        self.assertIsNone(self.store.initialized_at)
        self.assertEqual(reserve_claim(self.store).wallet_coin_units_per_coin, 10)
        with store_context(self.store):
            original_admin = ClubAccount.objects.get(username=claim.admin_username).pk
            Wallet.objects.filter(account_id=original_admin).update(account=None)
            wrong_user = get_user_model().objects.create_user(username='wrong-wallet-owner', role='ADMIN')
            mapping = LegacyAccountMap.objects.get(account_id=original_admin)
            LegacyAccountMap.objects.filter(pk=mapping.pk).update(legacy_user_id=wrong_user.pk)
        try:
            with self.assertRaisesMessage(CommandError, '原钱包归属待核对'):
                _initialize_store_data(self.store, stdout=StringIO(), admin_username=None, password_env=None,
                                       admin_password=None, admin_phone=None, admin_nickname=None, resume_claim=claim)
            with store_context(self.store):
                self.assertIsNone(Wallet.objects.get(user=wrong_user).account_id)
        finally:
            with store_context(self.store):
                LegacyAccountMap.objects.filter(pk=mapping.pk).update(legacy_user_id=mapping.legacy_user_id)
        self.initialize(resume_claim=claim)
        with store_context(self.store):
            self.assertEqual(ClubAccount.objects.get(username=claim.admin_username).pk, original_admin)
            self.assertEqual(set(Wallet.objects.values_list('coin_units_per_coin', flat=True)), {10})
            self.assertEqual(order_amount_units(), 10)

    def test_first_receipt_and_three_wallet_apis_share_the_provisioned_unit(self):
        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from engagement.models import PointFundingLot
        from orders.tests.factories import make_provider, make_user
        from orders.tests.test_release_flow import screenshot
        from wallet.models import RechargeRecord

        host = 'sl.esports.club'
        self.enterContext(override_settings(
            ALLOWED_HOSTS=[host], STORE_HOST_BINDINGS={host: self.store.slug},
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), MEDIA_ROOT=self.enterContext(TemporaryDirectory()),
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, REQUIRE_RECHARGE_PROOF=True,
        ))
        self.initialize()
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': self.store, 'active': True})
        # The opening checklist has separate coverage. This fixture isolates
        # the first live funds action and the three authenticated read paths.
        self.store.status = Store.Status.ACTIVE
        self.store.save(update_fields=['status'])
        with store_context(self.store):
            staff = ClubAccount.objects.get(username='wallet-bootstrap-admin')
            boss = get_or_create_account_for_legacy_user(make_user())
            provider = get_or_create_account_for_legacy_user(make_provider())
            buyer_wallet = get_wallet(account=boss)
            self.assertEqual((buyer_wallet.coin_units_per_coin, buyer_wallet.balance), (100, 0))
            self.assertFalse(PointFundingLot.objects.exists())
            clients = [APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
                       for account in (staff, boss, provider)]

        console, buyer, player = clients
        payload = {'account_id': boss.pk, 'amount': 1000, 'coin_units_per_coin': 100, 'gift_amount': 0,
                   'trade_no': 'first-provisioned-receipt', 'client_request_id': 'first-provisioned-credit'}
        posted = console.post('/api/admin/wallets/recharge/', {**payload, 'proof_image': screenshot()}, format='multipart')
        self.assertEqual((posted.status_code, posted.data.get('code')), (200, 0), posted.content)
        with store_context(self.store):
            receipt = RechargeRecord.objects.get(trade_no=payload['trade_no'])
            lot = PointFundingLot.objects.get(account=boss)
            self.assertEqual((receipt.paid_fen, receipt.recharge_tx.amount, receipt.recharge_tx.coin_units_per_coin),
                             (100, 1000, 100))
            self.assertEqual((lot.remaining, lot.coin_units_per_coin), (1000, 100))
        for client, path, field, expected in (
            (buyer, '/api/wallet/info/', 'balance', 1000),
            (player, '/api/wallet/income/', 'total_income', 0),
            (console, f'/api/admin/wallets/{buyer_wallet.pk}/', 'balance', 1000),
        ):
            result = client.get(path)
            self.assertEqual((result.status_code, result.data.get('code')), (200, 0), result.content)
            self.assertEqual((result.data['data']['coin_units_per_coin'], result.data['data'][field]), (100, expected))

    def test_opening_evidence_detects_disabled_contract_and_mismatched_wallet(self):
        from stores.models import PlatformAccount, PlatformRoleGrant
        from stores.platform_auth import issue_tokens

        self.enterContext(override_settings(PLATFORM_IDENTITY_ENABLED=True, ALLOWED_HOSTS=['*']))
        self.initialize()
        actor = PlatformAccount.objects.create(username='wallet-bootstrap-platform', phone='13800009429',
                                                is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role='SUPER_ADMIN', scope_slug='*')
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        path = f'/api/admin/platform/store-management/{self.store.pk}/setup/readiness'

        def check():
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.content)
            return next(row for row in response.data['data']['checks'] if row['key'] == 'wallet_book')['status']

        self.assertEqual(check(), 'READY')
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
            self.assertEqual(check(), 'BLOCKED')
        with store_context(self.store):
            SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).delete()
        self.assertEqual(check(), 'BLOCKED')
        with store_context(self.store):
            SystemConfig.objects.create(key=WALLET_COIN_UNITS_KEY, value='100')
            Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME).update(coin_units_per_coin=10)
        self.assertEqual(check(), 'BLOCKED')
        self.store.refresh_from_db()
        self.assertEqual(self.store.status, Store.Status.CONFIGURING)
