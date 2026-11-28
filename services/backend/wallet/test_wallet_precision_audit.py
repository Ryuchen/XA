import json
from io import StringIO
from unittest import skipUnless

from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from stores.context import resolve_store, store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.models import IncomeHold, Transaction, Wallet, WithdrawRequest


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
class WalletPrecisionCutoverAuditTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.stores = WalletPrecisionAuditTests.make_stores(self)

    def seed(self, store, *, damaged=False):
        with store_context(store):
            boss = ClubAccount.objects.create_account(username='wallet-cutover-boss', password='test-only', account_type='BOSS')
            provider = ClubAccount.objects.create_account(username='wallet-cutover-provider', password='test-only', account_type='PROVIDER')
            Wallet.objects.create(pk=61001, account=boss, balance=79)
            PointFundingLot.objects.create(pk=62001, account=boss, source_key='wallet-cutover-batch',
                kind=PointFundingLot.Kind.RECHARGE, remaining=79, gift_remaining=None if damaged else 3)
            Wallet.objects.create(pk=61002, account=provider, coin_units_per_coin=100,
                                  balance=1999, frozen_amount=1110 if damaged else 1111)
            income = Transaction.objects.create(wallet_id=61002, tx_type=Transaction.TxType.INCOME,
                                                amount=150, balance_before=0, balance_after=150)
            freeze = Transaction.objects.create(wallet_id=61002, tx_type=Transaction.TxType.EARNINGS_FREEZE,
                                                amount=-11, balance_before=150, balance_after=139)
            IncomeHold.objects.create(wallet_id=61002, income_transaction=income, freeze_transaction=freeze,
                amount=11, release_at=timezone.now(), account_business_cycle=provider.business_cycle)
            debit = Transaction.objects.create(wallet_id=61002, tx_type=Transaction.TxType.WITHDRAW,
                amount=-1001, coin_units_per_coin=100, balance_before=3000, balance_after=1999,
                status=Transaction.Status.PENDING)
            WithdrawRequest.objects.create(account=provider, amount=1001, actual_amount=1001, coin_units_per_coin=100,
                payee_method='WECHAT', payee_account='test', payee_name='隔离用例', transaction=debit,
                account_business_cycle=provider.business_cycle, workflow_version=2)

    def audit(self, store):
        stdout = StringIO()
        call_command('audit_wallet_precision', store=store.slug, cutover_preflight=True, include_review_ids=True, stdout=stdout)
        return json.loads(stdout.getvalue())

    def test_cutover_preflight_reads_original_sources_in_one_store_snapshot(self):
        left, right = self.stores
        self.seed(left)
        self.seed(right, damaged=True)
        good = self.audit(left)
        self.assertEqual((good['store'], good['snapshot']), (left.slug, 'MYSQL_REPEATABLE_READ'))
        self.assertTrue(good['balances_verified'])
        self.assertEqual(good['frozen_coin_hundredths'], {'income_holds': 110, 'withdrawals': 1001, 'closure_returns': 0})
        self.assertEqual(good['wallet_totals']['balance'], 2789)
        self.assertEqual(good['lot_balance_coin_hundredths'], 790)
        bad = self.audit(right)
        self.assertFalse(bad['balances_verified'])
        self.assertEqual(bad['review_reasons'], {'FUNDING_LOT_GIFT_UNKNOWN': 1, 'WALLET_FROZEN_MISMATCH': 1})
        self.assertEqual({(item['kind'], item['id']) for item in bad['review']}, {('LOT', 62001), ('WALLET', 61002)})
        for store, frozen in ((left, 1111), (right, 1110)):
            with store_context(store):
                self.assertEqual(Wallet.objects.get(pk=61002).frozen_amount, frozen)
                self.assertEqual(Wallet.objects.get(pk=61001).coin_units_per_coin, 10)
                self.assertEqual(PointFundingLot.objects.get(pk=62001).coin_units_per_coin, 10)

    def test_cutover_preflight_keeps_the_original_view_during_a_committed_freeze(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        from stores.db import transaction
        from wallet.income import valid_freeze_transaction

        left, _ = self.stores
        self.seed(left)

        def freeze_more():
            with store_context(left):
                try:
                    with transaction.atomic():
                        wallet = Wallet.objects.select_for_update().get(pk=61002)
                        debit = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.WITHDRAW,
                            amount=-101, coin_units_per_coin=100, balance_before=wallet.balance,
                            balance_after=wallet.balance - 101, status=Transaction.Status.PENDING)
                        WithdrawRequest.objects.create(account=wallet.account, amount=101, actual_amount=101,
                            coin_units_per_coin=100, payee_method='WECHAT', payee_account='test', payee_name='隔离用例',
                            transaction=debit, account_business_cycle=wallet.account.business_cycle, workflow_version=2)
                        wallet.balance -= 101
                        wallet.frozen_amount += 101
                        wallet.save(update_fields=['balance', 'frozen_amount'])
                finally:
                    connections[left.database_alias].close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            def check_after_freeze(hold, *, reversals):
                executor.submit(freeze_more).result(timeout=10)
                return valid_freeze_transaction(hold, reversals=reversals)

            with patch('wallet.precision_preflight.valid_freeze_transaction', side_effect=check_after_freeze):
                original = self.audit(left)
        current = self.audit(left)
        self.assertTrue(original['balances_verified'])
        self.assertTrue(current['balances_verified'])
        self.assertEqual((original['frozen_coin_hundredths']['withdrawals'], current['frozen_coin_hundredths']['withdrawals']),
                         (1001, 1102))
        self.assertEqual((original['wallet_totals']['balance'], current['wallet_totals']['balance']), (2789, 2688))

    def test_cutover_preflight_rejects_a_write_in_the_snapshot_connection(self):
        from unittest.mock import patch

        left, _ = self.stores
        self.seed(left)

        def unexpected_write(_review_limit):
            Wallet.objects.filter(pk=61001).update(balance=0)
            self.fail('MySQL accepted a write in the preflight snapshot')

        with patch('wallet.precision_preflight._snapshot_balances', side_effect=unexpected_write):
            with self.assertRaisesMessage(CommandError, '无法取得门店钱包只读一致快照'):
                self.audit(left)
        with store_context(left):
            self.assertEqual(Wallet.objects.get(pk=61001).balance, 79)
        self.assertTrue(self.audit(left)['balances_verified'])

    def test_cutover_preflight_reconciles_closure_freeze_with_original_lot(self):
        from uuid import uuid4
        from wallet.models import ClosureReturnCase, ClosureReturnLot

        left, _ = self.stores
        self.seed(left)
        with store_context(left):
            wallet = Wallet.objects.get(pk=61001)
            lot = PointFundingLot.objects.get(pk=62001)
            freeze = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.CLOSURE_FREEZE,
                amount=-21, balance_before=100, balance_after=79)
            case = ClosureReturnCase.objects.create(account=wallet.account, business_cycle=wallet.account.business_cycle,
                wallet=wallet, principal_units=21, freeze_transaction=freeze, prepared_by=uuid4())
            ClosureReturnLot.objects.create(case=case, source_lot=lot, source_key=lot.source_key,
                source_kind=lot.kind, remaining_units=21, principal_units=21)
            Wallet.objects.filter(pk=wallet.pk).update(frozen_amount=21)
        snapshot = self.audit(left)
        self.assertTrue(snapshot['balances_verified'])
        self.assertEqual(snapshot['frozen_coin_hundredths']['closure_returns'], 210)
        with store_context(left):
            ClosureReturnCase.objects.filter(pk=case.pk).update(business_cycle=case.business_cycle + 1)
        stale_cycle = self.audit(left)
        self.assertFalse(stale_cycle['balances_verified'])
        self.assertEqual(stale_cycle['review_reasons']['CLOSURE_FREEZE_SOURCE_UNKNOWN'], 1)
        self.assertIsNone(stale_cycle['frozen_coin_hundredths']['closure_returns'])
        with store_context(left):
            ClosureReturnCase.objects.filter(pk=case.pk).update(business_cycle=case.business_cycle)
            PointFundingLot.objects.filter(pk=lot.pk).update(source_key='different-cutover-source')
        damaged = self.audit(left)
        self.assertFalse(damaged['balances_verified'])
        self.assertEqual(damaged['review_reasons']['CLOSURE_FREEZE_LOT_UNKNOWN'], 1)
        self.assertIsNone(damaged['frozen_coin_hundredths']['closure_returns'])

    def test_new_wallets_observe_their_physical_stores_currency_version(self):
        from django.contrib.auth import get_user_model
        from django.test import override_settings
        from wallet.models import SystemConfig, get_platform_wallet
        from wallet.services import get_wallet

        left, right = self.stores
        user_model = get_user_model()
        with store_context(left):
            old_account = ClubAccount.objects.create_account(username='preexisting-precision-wallet', password='test-only', account_type='BOSS')
            old = get_wallet(account=old_account)
            SystemConfig.objects.create(key='wallet_coin_units_per_coin', value='100')
            left_account = ClubAccount.objects.create_account(username='new-precision-wallet', password='test-only', account_type='BOSS')
            self.assertEqual(get_wallet(account=left_account).coin_units_per_coin, 100)
            self.assertEqual(get_wallet(account=old_account).coin_units_per_coin, 10)
            person = user_model.objects.create(username='native-signal-precision-wallet', boss_no='XA998001')
            self.assertEqual(Wallet.objects.get(user=person).coin_units_per_coin, 100)
            with override_settings(PLATFORM_SYSTEM_USERNAME='__precision_tenant_test__'):
                self.assertEqual(get_platform_wallet().coin_units_per_coin, 100)
            user_model.objects.bulk_create([user_model(username='__imported_precision_platform__',
                boss_no='XA998003', role=user_model.Role.ADMIN, is_active=False)])
            with override_settings(PLATFORM_SYSTEM_USERNAME='__imported_precision_platform__'):
                self.assertEqual(get_platform_wallet().coin_units_per_coin, 100)

            other = user_model.objects.using(right.database_alias).create(username='legacy-signal-precision-wallet',
                                                                         boss_no='XA998002')
            self.assertFalse(Wallet.objects.filter(user__username=other.username).exists())
        with store_context(right):
            self.assertEqual(Wallet.objects.get(user_id=other.pk).coin_units_per_coin, 10)
            right_account = ClubAccount.objects.create_account(username='new-precision-wallet', password='test-only', account_type='BOSS')
            self.assertEqual(get_wallet(account=right_account).coin_units_per_coin, 10)
        with store_context(left):
            old.refresh_from_db()
            self.assertEqual(old.coin_units_per_coin, 10)
            SystemConfig.objects.filter(key='wallet_coin_units_per_coin').update(value='unknown')
            account = ClubAccount.objects.create_account(username='unknown-precision-wallet', password='test-only', account_type='BOSS')
            with self.assertRaisesMessage(ValueError, '店币金额单位无效'):
                get_wallet(account=account)
            self.assertFalse(Wallet.objects.filter(account=account).exists())


@skipUnless('store_b' in settings.DATABASES, 'Requires two store databases')
class WalletPrecisionAuditTests(TestCase):
    databases = {'default', 'store_b'} & settings.DATABASES.keys()
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')

    @classmethod
    def setUpClass(cls):
        for alias in cls.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        super().setUpClass()

    def make_stores(self):
        if not settings.ISOLATED_CONTROL_PLANE:
            return resolve_store(), xinan_store()
        return [Store.objects.update_or_create(slug=slug, defaults={
            'database_alias': alias,
            'name': name,
            'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })[0] for slug, alias, name in (
            ('shenglang', 'store_a', '声浪电竞'), ('xinan', 'store_b', '兴安电竞'),
        )]

    def seed(self, store, *, legacy_balance, broken=False):
        with store_context(store):
            account = ClubAccount.objects.create_account(username='wallet-precision-audit', password='test-only',
                                                         account_type=ClubAccount.AccountType.BOSS)
            wallet = Wallet.objects.create(pk=50001, account=account, balance=legacy_balance - 3)
            source = PointFundingLot.objects.create(account=account, source_key='wallet-precision-audit',
                kind=PointFundingLot.Kind.RECHARGE, remaining=legacy_balance - 3, gift_remaining=3)
            original = Transaction.objects.create(pk=50001, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=legacy_balance, balance_before=0, balance_after=legacy_balance)
            Transaction.objects.create(pk=50002, wallet=wallet, tx_type=Transaction.TxType.TOPUP, amount=-3,
                balance_before=legacy_balance, balance_after=legacy_balance - (4 if broken else 3), reversal_of=original)
            return wallet, source

    def report(self, store, **options):
        stdout = StringIO()
        call_command('audit_wallet_precision', store=store.slug, wallet_after_id=50000,
                     transaction_after_id=50000, stdout=stdout, **options)
        return json.loads(stdout.getvalue())

    def test_old_units_are_projected_exactly_and_rows_are_never_rewritten(self):
        first, second = self.make_stores()
        left, left_lot = self.seed(first, legacy_balance=2_147_483_647)
        right, _ = self.seed(second, legacy_balance=81, broken=True)

        initial = self.report(first, include_review_ids=True)
        self.assertEqual(initial['source_unit'], 'COIN_TENTHS')
        self.assertEqual(initial['wallets']['balance_coin_hundredths'], 21_474_836_440)
        self.assertEqual(initial['wallets']['known_mixed_gift_coin_hundredths'], 30)
        self.assertEqual(initial['transactions']['success_inflow_coin_hundredths'], 21_474_836_470)
        self.assertEqual(initial['transactions']['success_net_coin_hundredths'], 21_474_836_440)
        self.assertEqual(initial['review'], [])
        observed = self.report(second, include_review_ids=True)
        self.assertEqual(observed['wallets']['balance_coin_hundredths'], 780)
        self.assertEqual(observed['review'], [{'kind': 'TRANSACTION', 'id': 50002, 'reason': 'BALANCE_DELTA'}])
        self.assertEqual(self.report(first, limit=1)['transactions']['next_after_id'], 50001)
        self.assertTrue(self.report(first, limit=1)['transactions']['has_more'])

        with store_context(first):
            left.refresh_from_db()
            left_lot.refresh_from_db()
            value = Transaction.objects.get(pk=50002)
            self.assertEqual((left.balance, left_lot.gift_remaining, value.amount), (2_147_483_644, 3, -3))
        with store_context(second):
            right.refresh_from_db()
            self.assertEqual(right.balance, 78)

    def test_wallet_and_ledger_accept_wider_columns(self):
        store, _ = self.make_stores()
        wallet, _ = self.seed(store, legacy_balance=81)
        previous = wallet.balance
        large_credit = 2_147_483_648
        with store_context(store):
            Wallet.objects.filter(pk=wallet.pk).update(balance=previous + large_credit, total_recharge=large_credit)
            credit = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=large_credit, balance_before=previous, balance_after=previous + large_credit)
            wallet.refresh_from_db()
            credit.refresh_from_db()
            self.assertEqual((wallet.balance, wallet.total_recharge), (previous + large_credit, large_credit))
            self.assertEqual((credit.amount, credit.balance_before, credit.balance_after),
                (large_credit, previous, previous + large_credit))

    def test_cumulative_reversal_check_covers_transactions_outside_the_current_page(self):
        store, _ = self.make_stores()
        wallet, lot = self.seed(store, legacy_balance=81)
        with store_context(store):
            original = Transaction.objects.get(pk=50001)
            Transaction.objects.create(pk=50003, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=22, balance_before=78, balance_after=100)
            Transaction.objects.create(pk=50004, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=-79, balance_before=100, balance_after=21, reversal_of=original)
            Wallet.objects.filter(pk=wallet.pk).update(balance=21)
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=21)

        report = self.report(store, limit=2, include_review_ids=True)
        self.assertTrue(report['transactions']['has_more'])
        self.assertEqual(report['review'], [
            {'kind': 'TRANSACTION', 'id': 50002, 'reason': 'REVERSAL_TOTAL'},
        ])

    def test_reversal_of_legacy_transaction_normalizes_each_posting_before_summing(self):
        store, _ = self.make_stores()
        wallet, lot = self.seed(store, legacy_balance=81)
        with store_context(store):
            original = Transaction.objects.get(pk=50001)
            Transaction.objects.create(pk=50003, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                coin_units_per_coin=100, amount=-780, balance_before=780, balance_after=0, reversal_of=original)
            Wallet.objects.filter(pk=wallet.pk).update(balance=0, coin_units_per_coin=100)
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=0, gift_remaining=0)

        report = self.report(store, include_review_ids=True)
        self.assertEqual(report['source_unit'], 'MIXED')
        self.assertEqual(report['transactions']['success_inflow_coin_hundredths'], 810)
        self.assertEqual(report['transactions']['success_outflow_coin_hundredths'], 810)
        self.assertEqual(report['transactions']['success_net_coin_hundredths'], 0)
        self.assertEqual(report['review'], [])
