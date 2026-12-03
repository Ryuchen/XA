from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from stores.context import store_context
from stores.db import transaction
from stores.license_status import status_for_store
from stores.models import PlatformAccount, Store, StoreLicenseCode, StoreLicenseContract
from wallet.models import BossCard, PrepaidCardProduct, StoreCardReceipt
from wallet.recharge_receipts import receipt_key
from wallet.store_card_owner_read import list_owned_store_cards, read_owned_store_card


class StoreCardOwnerReadTest(TestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def setUp(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
            self.enterContext(patch('wallet.store_card_owner_read.read_wallet_book', side_effect=transaction.atomic))
        self.store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
            'database_alias': 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default',
        })
        with store_context(self.store):
            self.boss, self.token = self.make_account('card-owner', pk=74001)
            self.clerk = ClubAccount.objects.create(username='card-clerk', account_no='card-clerk', account_type='STAFF')

    def make_account(self, name, *, pk=None, account_type='BOSS'):
        account = ClubAccount.objects.create(pk=pk, username=name, account_no=name, account_type=account_type)
        return account, AccessToken(issue_account_tokens(account)[0])

    def make_card(self, boss, *, principal=15_019, status='ACTIVE'):
        product = PrepaidCardProduct.objects.create(name='原卡档', opening_fen=1_200, minimum_renewal_fen=300,
            principal_ceiling_fen=5_000, version=1, price_rate=99, eligible_service_ids=[31],
            review='APPROVED', enabled=True)
        return BossCard.objects.create(pk=74002, boss=boss, product=product, status=status,
            principal_hundredths=principal, opening_version=1, opening_price_rate=99, opening_service_ids=[31])

    def record(self, card, kind, amount, *, operator=None):
        trade_no = f'Legacy-Card-{kind}'
        return StoreCardReceipt.objects.create(card=card, operator=operator or self.clerk, kind=kind,
            trade_no=trade_no, paid_fen=amount, receipt_key=receipt_key(trade_no))

    def test_reads_original_card_and_receipts_without_writes(self):
        with store_context(self.store):
            card = self.make_card(self.boss)
            opening = self.record(card, 'OPENING', 1_200)
            renewal = self.record(card, 'RENEWAL', 300)
            PrepaidCardProduct.objects.filter(pk=card.product_id).update(
                version=2, price_rate=95, eligible_service_ids=[33], review='PENDING', enabled=False,
            )
            before_card = BossCard.objects.values().get(pk=card.pk)
            before_receipts = list(card.receipts.order_by('pk').values())
            with CaptureQueriesContext(connections[self.store.database_alias]) as queries:
                detail = read_owned_store_card(self.token, card.pk)
                self.assertEqual(list_owned_store_cards(self.token), [
                    {key: value for key, value in detail.items() if key != 'receipts'},
                ])
            self.assertTrue(queries.captured_queries)
            self.assertTrue(all(query['sql'].lstrip().upper().startswith((
                                    'SELECT ', 'SAVEPOINT ', 'RELEASE SAVEPOINT '))
                                for query in queries.captured_queries))
            self.assertEqual((detail['store_slug'], detail['principal_hundredths'], detail['principal_coins']),
                             ('shenglang', 15_019, 150))
            self.assertEqual(detail['opening_terms'], {'tier_id': card.product_id, 'tier_version': 1,
                                                       'price_rate': 99, 'eligible_service_ids': [31]})
            self.assertEqual(detail['receipts'], [
                {'kind': row.kind, 'received_fen': None}
                for row in (opening, renewal)
            ])
            self.assertEqual(BossCard.objects.values().get(pk=card.pk), before_card)
            self.assertEqual(list(card.receipts.order_by('pk').values()), before_receipts)

    def test_closed_card_zero_balance_does_not_infer_missing_amounts(self):
        with store_context(self.store):
            card = self.make_card(self.boss, principal=0, status='CLOSED')
            detail = read_owned_store_card(self.token, card.pk)
        self.assertEqual((detail['principal_hundredths'], detail['principal_coins']), (0, 0))
        self.assertEqual(detail['receipts'], [])
        self.assertIsNone(detail['consumed_hundredths'])
        self.assertIsNone(detail['refunded_hundredths'])

    def test_rejects_another_boss_and_revoked_identity(self):
        with store_context(self.store):
            card = self.make_card(self.boss)
            _, other_token = self.make_account('another-boss')
            _, staff_token = self.make_account('staff-reader', account_type='STAFF')
            self.assertEqual(list_owned_store_cards(other_token), [])
            with self.assertRaises(BossCard.DoesNotExist):
                read_owned_store_card(other_token, card.pk)
            with self.assertRaises(PermissionDenied):
                list_owned_store_cards(staff_token)
            ClubAccount.objects.filter(pk=self.boss.pk).update(business_cycle=self.boss.business_cycle + 1)
            with self.assertRaises(PermissionDenied):
                read_owned_store_card(self.token, card.pk)
            self.boss.refresh_from_db()
            current_token = AccessToken(issue_account_tokens(self.boss)[0])
            self.assertEqual(list_owned_store_cards(current_token)[0]['card_id'], card.pk)
            ClubAccount.objects.filter(pk=self.boss.pk).update(can_login=False)
            with self.assertRaises(PermissionDenied):
                list_owned_store_cards(current_token)
        with store_context(None), self.assertRaises(PermissionDenied):
            list_owned_store_cards(self.token)

    def test_retains_earned_card_read_on_downgrade_and_disable(self):
        actor = PlatformAccount.objects.create(username='card-license-fixture')
        contract = StoreLicenseContract.objects.create(store=self.store, amount_due_fen=0,
                                                       created_by=actor, updated_by=actor)
        now = timezone.now()
        grants = dict(store=self.store, contract=contract, created_by=actor, activated_by_id=self.clerk.pk,
                      ends_at=now + timedelta(days=30))
        initial = now - timedelta(days=2)
        StoreLicenseCode.objects.create(**grants, code_digest='a' * 64, starts_at=initial,
                                        activated_at=initial, tier='PRO', kind='INITIAL')
        self.assertEqual(status_for_store(self.store, now=now)['tier'], 'PRO')
        with store_context(self.store):
            card = self.make_card(self.boss)
            self.record(card, 'OPENING', 1_200)
            before = read_owned_store_card(self.token, card.pk)
            downgrade = now - timedelta(days=1)
            StoreLicenseCode.objects.create(**grants, code_digest='b' * 64, starts_at=downgrade,
                                            activated_at=downgrade, tier='BASIC', kind='CHANGE')
            self.assertEqual(status_for_store(self.store, now=now)['tier'], 'BASIC')
            self.assertEqual(read_owned_store_card(self.token, card.pk), before)
            PrepaidCardProduct.objects.filter(pk=card.product_id).update(enabled=False)
            self.store.status = Store.Status.DISABLED
            self.store.save(update_fields=['status'])
            self.assertEqual(read_owned_store_card(self.token, card.pk), before)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_same_account_card_and_trade_numbers_do_not_cross_stores(self):
        other = Store.objects.create(slug='xinan', name='兴安', database_alias='store_b',
                                     status=Store.Status.ACTIVE, initialized_at=timezone.now())
        with store_context(self.store):
            first = self.make_card(self.boss)
            first_receipt = self.record(first, 'OPENING', 1_200)
        with store_context(other):
            boss, token = self.make_account('other-store-boss', pk=self.boss.pk)
            clerk = ClubAccount.objects.create(username='other-clerk', account_no='other-clerk', account_type='STAFF')
            second = self.make_card(boss, principal=9_000)
            self.assertEqual(first.pk, second.pk)
            second_receipt = self.record(second, 'OPENING', 900, operator=clerk)
            self.assertEqual(first_receipt.trade_no, second_receipt.trade_no)
            with self.assertRaises(PermissionDenied):
                list_owned_store_cards(self.token)
            with self.assertRaises(PermissionDenied):
                read_owned_store_card(self.token, second.pk)
            second_detail = read_owned_store_card(token, second.pk)
            self.assertEqual(second_detail['principal_hundredths'], 9_000)
            self.assertEqual(second_detail['receipts'], [{'kind': 'OPENING', 'received_fen': None}])
        with store_context(self.store):
            first_detail = read_owned_store_card(self.token, first.pk)
            self.assertEqual(first_detail['principal_hundredths'], 15_019)
            self.assertEqual(first_detail['receipts'], [{'kind': 'OPENING', 'received_fen': None}])
            with self.assertRaises(PermissionDenied):
                read_owned_store_card(token, first.pk)
