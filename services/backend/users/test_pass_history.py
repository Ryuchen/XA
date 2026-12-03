from contextlib import ExitStack
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, LegacyAccountMap
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointLedger
from orders.tests.factories import make_provider
from stores.context import store_context
from stores.models import Store
from users.models import ProviderPassPointRedemption, ProviderPassPurchase, ProviderPassRefund
from users.pass_history import pass_purchase_data
from wallet.models import IdempotencyKey, Transaction, get_platform_wallet
from wallet.services import get_wallet


ALIASES = {'default', 'store_a', 'store_b'}


class PassHistoryFixtures:
    @classmethod
    def seed_history(cls):
        cls.now = timezone.now()
        cls.old = cls.now - timedelta(days=31)
        cls.first = cls.store('shenglang', 'store_a', 'SL')
        cls.second = cls.store('xinan', 'store_b', 'XA')
        with store_context(cls.first):
            cls.wallet, cls.token = cls.provider(8010)
            cls.refunded = cls.purchase(cls.wallet, cls.old, pk=8020, tx_id=8030, paid=180, discount=20,
                                        starts_at=cls.old + timedelta(hours=2))
            cls.record_refund(cls.wallet, cls.refunded)
            # The oldest two purchases have the same timestamp and split across the pages.
            cls.other_rows = [
                cls.purchase(cls.wallet, cls.old + timedelta(days=index), units=100)
                for index in range(20)
            ]
            sibling_wallet, cls.sibling_token = cls.provider()
            cls.sibling = cls.purchase(sibling_wallet, cls.now - timedelta(days=1), paid=300)
        with store_context(cls.second):
            cls.neighbor_wallet, cls.neighbor_token = cls.provider(8010)
            cls.neighbor = cls.purchase(cls.neighbor_wallet, cls.old, pk=8020, tx_id=8030, paid=400)

    @classmethod
    def store(cls, slug, alias, prefix):
        return Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'entity_prefix': prefix, 'database_alias': alias,
            'status': Store.Status.ACTIVE, 'initialized_at': cls.now,
        })[0]

    @staticmethod
    def provider(account_id=None):
        provider = make_provider()
        account = ClubAccount.objects.create(
            pk=account_id, username=provider.username, account_type=ClubAccount.AccountType.PROVIDER,
            account_no=provider.boss_no,
        )
        LegacyAccountMap.objects.create(account=account, legacy_user_id=provider.pk, legacy_role=provider.role)
        profile = provider.escort_profile
        profile.account = account
        profile.save(update_fields=['account'])
        wallet = get_wallet(account=account, user=provider)
        wallet.balance = 20_000
        wallet.coin_units_per_coin = 100
        wallet.save(update_fields=['balance', 'coin_units_per_coin'])
        return wallet, issue_account_tokens(account)[0]

    @staticmethod
    def purchase(wallet, created_at, *, pk=None, tx_id=None, units=10, paid=200, discount=0, starts_at=None):
        amount = paid * (units // 10)
        payment = Transaction.objects.create(
            pk=tx_id, wallet=wallet, tx_type=Transaction.TxType.PASS_PURCHASE, coin_units_per_coin=units,
            amount=-amount, balance_before=20_000 + amount, balance_after=20_000,
        )
        starts_at = starts_at or created_at
        purchase = ProviderPassPurchase.objects.create(
            pk=pk, provider=wallet.user, account=wallet.account, business_cycle=wallet.account.business_cycle,
            tier='BRONZE', days=1, daily_price=paid + discount, original_amount=paid + discount,
            paid_amount=paid, point_discount_amount=discount, transaction=payment,
            starts_at=starts_at, expires_at=starts_at + timedelta(days=1),
        )
        ProviderPassPurchase.objects.filter(pk=purchase.pk).update(created_at=created_at)
        purchase.created_at = created_at
        return purchase

    @staticmethod
    def record_refund(wallet, purchase):
        points = PointLedger.objects.create(
            account=wallet.account, event_key=f'pass:{purchase.pk}:points', kind='PASS_POINTS',
            amount=-20_000, balance_after=10_000,
        )
        ProviderPassPointRedemption.objects.create(
            purchase=purchase, ledger=points, points_hundredths=20_000, discount_units=20,
            group_points_hundredths=10_000, group_coin_units=10, max_ratio_basis_points=5_000,
            config_version=1, groups=2,
        )
        returned = PointLedger.objects.create(
            account=wallet.account, event_key=f'pass:{purchase.pk}:points-refund', kind='PASS_POINTS_RETURN',
            amount=20_000, balance_after=30_000,
        )
        credit = Transaction.objects.create(
            wallet=wallet, tx_type=Transaction.TxType.PASS_PURCHASE, coin_units_per_coin=100,
            amount=1_800, balance_before=18_200, balance_after=20_000, reversal_of=purchase.transaction,
        )
        refund = ProviderPassRefund.objects.create(
            purchase=purchase, account=wallet.account, amount=180, funded_amount=0, shortfall_amount=180,
            points_returned=20_000, points_return_ledger=returned, provider_transaction=credit,
            original_starts_at=purchase.starts_at, original_expires_at=purchase.expires_at,
        )
        ProviderPassRefund.objects.filter(pk=refund.pk).update(created_at=purchase.created_at + timedelta(hours=1))


@skipUnless(settings.ISOLATED_CONTROL_PLANE and ALIASES <= settings.DATABASES.keys(), '需要独立控制库和两个店库')
@override_settings(ALLOWED_HOSTS=['*'], LOGIN_OTP_REQUIRED=False, LEGACY_FORCE_AUTH_COMPAT=False,
                   STORE_HOST_BINDINGS={'sl.pass.test': 'shenglang', 'xa.pass.test': 'xinan'})
class ProviderPassHistoryTests(PassHistoryFixtures, TestCase):
    databases = ALIASES & settings.DATABASES.keys()
    url = '/api/users/provider-pass/purchases/'

    @classmethod
    def setUpTestData(cls):
        cls.seed_history()

    def get(self, *, token=None, host='sl.pass.test', **params):
        return self.client.get(self.url, params, HTTP_HOST=host,
                               HTTP_AUTHORIZATION='Bearer ' + (self.token if token is None else token))

    def data(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response.data['code'], 0)
        return response.json()['data']

    def resolve(self, payload, *, token=None, host='sl.pass.test', operation='purchase', **fields):
        return APIClient().post('/api/users/provider-pass/resolve/', {
            'client_request_id': payload['client_request_id'], 'payload': payload, 'operation': operation, **fields,
        }, format='json', HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + (token or self.token))

    def test_exact_purchase_receipt_is_read_only_scoped_and_never_restores_the_old_wallet_snapshot(self):
        payload = {'client_request_id': 'pass-recover-original', 'tier': 'BRONZE', 'days': 1,
                   'expected_daily_price': 2000, 'coin_units_per_coin': 100}
        with store_context(self.first):
            shop = get_platform_wallet()
            shop.coin_units_per_coin = 100
            shop.save(update_fields=['coin_units_per_coin'])
        bought = APIClient().post('/api/users/provider-pass/', payload, format='json',
                                  HTTP_HOST='sl.pass.test', HTTP_AUTHORIZATION='Bearer ' + self.token)
        self.assertEqual(bought.data['code'], 0, bought.data)
        purchase_id = bought.data['data']['history'][0]['id']
        with ExitStack() as stack:
            reads = {alias: stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in ALIASES}
            result = self.data(self.resolve(payload))
            self.assertEqual(result, {'operation': 'purchase', 'client_request_id': payload['client_request_id'],
                                      'status': 'COMMITTED', 'purchase_id': purchase_id})
            self.assertEqual(self.data(self.resolve(payload)), result)
            self.assertEqual(self.data(self.resolve({**payload, 'client_request_id': payload['client_request_id'].upper()}))['status'],
                             'UNKNOWN')
            for changed in ({'expected_daily_price': 200}, {'coin_units_per_coin': 10}, {'points_quote_token': 'other'}):
                self.assertEqual(self.resolve({**payload, **changed}).status_code, 409)
            self.assertEqual(self.resolve(payload, operation='refund', purchase_id=purchase_id).status_code, 409)
            for other in (self.resolve(payload, token=self.sibling_token),
                          self.resolve(payload, token=self.neighbor_token, host='xa.pass.test')):
                self.assertEqual(self.data(other)['status'], 'UNKNOWN')
            self.assertEqual(self.resolve(payload, host='xa.pass.test').status_code, 401)
            self.assertEqual(self.data(self.resolve({**payload, 'client_request_id': 'never-sent'}))['status'], 'UNKNOWN')
        for alias, captured in reads.items():
            self.assertLessEqual({q['sql'].split()[0].upper() for q in captured},
                                 {'SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK'}, alias)
        with store_context(self.first):
            self.wallet.refresh_from_db()
            self.assertEqual(self.wallet.balance, 18_000)
            self.assertEqual(IdempotencyKey.objects.filter(account=self.wallet.account).count(), 1)
            account = self.wallet.account
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=2)
            account.refresh_from_db()
            next_login = issue_account_tokens(account)[0]
        self.assertEqual(self.resolve(payload).status_code, 401)
        self.assertEqual(self.data(self.resolve(payload, token=next_login))['status'], 'UNKNOWN')

    def test_incomplete_legacy_receipt_and_malformed_lookups_do_not_claim_a_key(self):
        payload = {'client_request_id': 'original-without-response', 'tier': 'BRONZE'}
        with store_context(self.first):
            IdempotencyKey.objects.create(scope='provider.pass', account=self.wallet.account, request_id=payload['client_request_id'])
        self.assertEqual(self.data(self.resolve(payload))['status'], 'UNKNOWN')
        for request_id in ('', ' ', 'auto:test', 'x' * 65):
            self.assertEqual(self.resolve({**payload, 'client_request_id': request_id}).status_code, 400)
        malformed = APIClient().post('/api/users/provider-pass/resolve/', {
            'client_request_id': 'different', 'operation': 'purchase', 'payload': payload,
        }, format='json', HTTP_HOST='sl.pass.test', HTTP_AUTHORIZATION='Bearer ' + self.token)
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(self.resolve(payload, operation='refund', purchase_id=True).status_code, 400)
        self.assertEqual(self.resolve(payload, operation='withdraw').status_code, 400)
        with store_context(self.first):
            self.assertEqual(IdempotencyKey.objects.filter(account=self.wallet.account).count(), 1)

    def test_reads_21_purchases_in_order_with_original_units_and_no_writes(self):
        # History reads need no writable wallet book.
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), ExitStack() as stack:
            queries = {alias: stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in ALIASES}
            page = self.data(self.get())
            expected = [row.pk for row in reversed(self.other_rows)]
            self.assertEqual([row['id'] for row in page['items']], expected)
            self.assertEqual(page['next_before_id'], expected[-1])
            self.assertEqual((page['items'][0]['paid_amount'], page['items'][0]['coin_units_per_coin']), (2_000, 100))

            last = self.data(self.get(before_id=page['next_before_id']))
            self.assertEqual(len(last['items']), 1)
            self.assertIsNone(last['next_before_id'])
            row = last['items'][0]
            self.assertEqual(row['id'], self.refunded.pk)
            self.assertEqual((row['paid_amount'], row['coin_units_per_coin'], row['point_discount_amount']),
                             (180, 10, 20))
            self.assertEqual((row['points_hundredths'], row['points_returned']), (20_000, 20_000))
            self.assertTrue(row['refunded'])
            self.assertFalse(row['refundable'])
            self.assertEqual(self.data(self.get(before_id=row['id'])), {'items': [], 'next_before_id': None})

        for alias, captured in queries.items():
            verbs = {query['sql'].split(None, 1)[0].upper() for query in captured.captured_queries}
            self.assertLessEqual(verbs, {'SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK'}, alias)
        self.assertEqual(len(queries['store_b']), 0)
        self.assertGreater(len(queries['store_a']), 0)

    def test_original_preview_still_adds_pending_purchases_and_uses_wallet_units(self):
        with store_context(self.first):
            ProviderPassPurchase.objects.filter(pk=self.refunded.pk).update(created_at=self.old - timedelta(seconds=1))
            pending = self.purchase(self.wallet, self.old - timedelta(days=1),
                                    starts_at=self.now + timedelta(days=1), paid=210)
        response = self.client.get('/api/users/provider-pass/', HTTP_HOST='sl.pass.test',
                                   HTTP_AUTHORIZATION='Bearer ' + self.token)
        self.assertEqual(response.status_code, 200, response.data)
        preview = response.json()['data']
        self.assertEqual(preview['coin_units_per_coin'], 100)
        self.assertCountEqual([row['id'] for row in preview['history']],
                              [row.pk for row in self.other_rows] + [pending.pk])
        extra = preview['history'][-1]
        self.assertEqual((extra['id'], extra['paid_amount'], extra['refundable']), (pending.pk, 2_100, True))
        self.assertNotIn('coin_units_per_coin', extra)

    def test_rejects_bad_cursors_and_cross_account_or_store_reads(self):
        self.assertEqual(APIClient(HTTP_HOST='sl.pass.test').get(self.url).status_code, 401)
        for value in ('0', '-1', '１', '9223372036854775808', str(self.sibling.pk), '999999999'):
            with self.subTest(before_id=value):
                rejected = self.get(before_id=value)
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertNotIn('data', rejected.data)
        sibling = self.data(self.get(token=self.sibling_token, account_id=self.wallet.account_id))
        self.assertEqual([row['id'] for row in sibling['items']], [self.sibling.pk])
        self.assertEqual(self.get(token=self.sibling_token, before_id=self.refunded.pk).status_code, 400)
        wrong_host = self.get(host='xa.pass.test')
        self.assertEqual(wrong_host.status_code, 401)
        self.assertNotIn('data', wrong_host.data)
        neighbor = self.data(self.get(token=self.neighbor_token, host='xa.pass.test'))
        self.assertEqual(len(neighbor['items']), 1)
        self.assertEqual((neighbor['items'][0]['id'], neighbor['items'][0]['paid_amount'],
                          neighbor['items'][0]['refunded']), (self.refunded.pk, 400, False))
        self.assertEqual(self.neighbor.transaction_id, self.refunded.transaction_id)
        with store_context(self.first):
            boss = ClubAccount.objects.create(username='qa-history-boss', account_type='BOSS', account_no='QA-PASS-BOSS')
            boss_token = issue_account_tokens(boss)[0]
        self.assertEqual(self.get(token=boss_token).status_code, 403)
        refused = self.client.post(self.url, {}, HTTP_HOST='sl.pass.test', HTTP_AUTHORIZATION='Bearer ' + self.token)
        self.assertEqual(refused.status_code, 405)

    def test_known_legacy_owner_is_visible_but_unknown_and_prior_cycles_are_excluded(self):
        with store_context(self.first):
            wallet = self.wallet
            known = self.purchase(wallet, self.now)
            unknown = self.purchase(wallet, self.now)
            ProviderPassPurchase.objects.filter(pk=known.pk).update(account_id=None)
            ProviderPassPurchase.objects.filter(pk=unknown.pk).update(account_id=None, business_cycle=None)
        page = self.data(self.get())
        self.assertEqual(page['items'][0]['id'], known.pk)
        self.assertNotIn(unknown.pk, [row['id'] for row in page['items']])
        self.assertEqual(self.get(before_id=unknown.pk).status_code, 400)

        with store_context(self.first):
            account = self.wallet.account
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=2)
            account.refresh_from_db()
            new_token = issue_account_tokens(account)[0]
        self.assertEqual(self.get().status_code, 401)
        self.assertEqual(self.get(token=new_token, before_id=known.pk).status_code, 400)
        self.assertEqual(self.data(self.get(token=new_token)), {'items': [], 'next_before_id': None})
        with store_context(self.first):
            current = self.purchase(self.wallet, self.now)
        page = self.data(self.get(token=new_token))
        self.assertEqual([row['id'] for row in page['items']], [current.pk])

    def test_does_not_return_the_page_if_the_account_changes_during_read(self):
        def change_cycle(purchase, **kwargs):
            if purchase.pk == self.other_rows[-1].pk:
                ClubAccount.objects.filter(pk=self.wallet.account_id).update(business_cycle=2)
            return pass_purchase_data(purchase, **kwargs)

        with patch('users.pass_history.pass_purchase_data', side_effect=change_cycle) as build:
            response = self.get()
        self.assertTrue(build.called)
        self.assertEqual(response.status_code, 401, response.data)
        self.assertNotIn('data', response.data)
