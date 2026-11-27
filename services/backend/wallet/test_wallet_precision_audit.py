import json
from io import StringIO
from unittest import skipUnless

from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.test import TestCase
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from stores.context import resolve_store, store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.models import Transaction, Wallet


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
