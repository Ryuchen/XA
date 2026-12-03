from contextlib import ExitStack
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.db.models.functions import Collate
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, LegacyAccountMap
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointLedger
from orders.tests.factories import make_provider
from stores.context import store_context
from stores.db import transaction
from stores.models import Store
from users.models import ProviderPassPointRedemption, ProviderPassPurchase, ProviderPassRefund
from users.pass_history import pass_purchase_data
from wallet.models import IdempotencyKey, Transaction, WalletBookWriteGate, get_platform_wallet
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
        Transaction.objects.create(
            wallet=get_platform_wallet(), tx_type=Transaction.TxType.PASS_INCOME, coin_units_per_coin=units,
            amount=amount, balance_before=0, balance_after=amount, external_tx_id=payment.tx_no,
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
    def record_points(wallet, purchase):
        points = PointLedger.objects.create(
            account=wallet.account, event_key=f'pass:{purchase.pk}:points', kind='PASS_POINTS',
            amount=-20_000, balance_after=10_000,
        )
        ProviderPassPointRedemption.objects.create(
            purchase=purchase, ledger=points, points_hundredths=20_000, discount_units=20,
            group_points_hundredths=10_000, group_coin_units=10, max_ratio_basis_points=5_000,
            config_version=1, groups=2,
        )

    @classmethod
    def record_refund(cls, wallet, purchase):
        cls.record_points(wallet, purchase)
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

    def preview(self, *, token=None, host='sl.pass.test'):
        response = self.client.get('/api/users/provider-pass/', HTTP_HOST=host,
                                   HTTP_AUTHORIZATION='Bearer ' + (self.token if token is None else token))
        self.assertEqual(response.status_code, 200, response.data)
        return response.json()['data']['history']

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
            receipt = IdempotencyKey.objects.get(request_id=payload['client_request_id'])
            body = {**receipt.response, 'data': dict(receipt.response['data'])}
            body['data']['history'][0]['paid_amount'] -= 1
            IdempotencyKey.objects.filter(pk=receipt.pk).update(response=body)
        self.assertEqual(self.data(self.resolve(payload))['status'], 'UNKNOWN')
        self.assertEqual(self.data(self.get())['items'][0]['paid_amount'], 2000)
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

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False)
    def test_pending_purchase_with_reversed_shop_income_needs_review_only_in_its_store(self):
        payload = {'client_request_id': 'pass-original-shop-return', 'tier': 'BRONZE', 'days': 1,
                   'expected_daily_price': 2000, 'coin_units_per_coin': 100}
        route = '/api/users/provider-pass/'
        target = (self.first, 'sl.pass.test', self.token)
        neighbor = (self.second, 'xa.pass.test', self.neighbor_token)
        purchase_id = 8090
        create_purchase = ProviderPassPurchase.objects.create

        for store, host, token in (target, neighbor):
            with store_context(store):
                shop = get_platform_wallet()
                shop.coin_units_per_coin = 100
                shop.save(update_fields=['coin_units_per_coin'])
            client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)
            with patch.object(ProviderPassPurchase.objects, 'create',
                              side_effect=lambda **fields: create_purchase(id=purchase_id, **fields)):
                response = client.post(route, payload, format='json')
            self.assertEqual(response.data['code'], 0, response.data)
            with store_context(store):
                start = timezone.now() + timedelta(hours=2)
                purchase = ProviderPassPurchase.objects.get(pk=purchase_id)
                purchase.starts_at, purchase.expires_at = start, start + timedelta(days=1)
                purchase.save(update_fields=['starts_at', 'expires_at'])
                profile = purchase.provider.escort_profile
                profile.pass_expires_at = purchase.expires_at
                profile.save(update_fields=['pass_expires_at'])

        def verify(store, expected_status, paid_amount, refundable, receipt_status):
            _, host, token = store
            for rows in (self.data(self.get(host=host, token=token))['items'], self.preview(host=host, token=token)):
                row = next(item for item in rows if item['id'] == purchase_id)
                self.assertEqual((row['status'], row['paid_amount'], row['refundable'], row['refunded']),
                                 (expected_status, paid_amount, refundable, False))
            receipt = self.data(self.resolve(payload, host=host, token=token))
            self.assertEqual((receipt['status'], receipt.get('purchase_id')),
                             (receipt_status, purchase_id if receipt_status == 'COMMITTED' else None))

        with store_context(self.first):
            purchase = ProviderPassPurchase.objects.get(pk=purchase_id)
            original_income = Transaction.objects.get(
                tx_type=Transaction.TxType.PASS_INCOME, external_tx_id=purchase.transaction.tx_no,
            )
            reversal = Transaction.objects.create(
                wallet_id=original_income.wallet_id, tx_type=Transaction.TxType.PASS_INCOME,
                coin_units_per_coin=100, amount=-original_income.amount, reversal_of=original_income,
                balance_before=original_income.balance_after, balance_after=original_income.balance_before,
                status=Transaction.Status.FAILED,
            )
        refund_payload = {'client_request_id': 'pass-failed-shop-reversal-refund'}
        failed_refund = APIClient(HTTP_HOST=target[1], HTTP_AUTHORIZATION='Bearer ' + target[2]).post(
            f'{route}{purchase_id}/refund/', refund_payload, format='json',
        )
        self.assertEqual((failed_refund.status_code, failed_refund.data['msg']),
                         (409, '通行证原门店收入待核对'))
        with store_context(self.first):
            self.assertFalse(ProviderPassRefund.objects.filter(purchase_id=purchase_id).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=refund_payload['client_request_id']).exists())
        verify(target, 'PENDING', 2000, False, 'COMMITTED')
        with store_context(self.first):
            Transaction.objects.filter(pk=reversal.pk).update(status=Transaction.Status.SUCCESS)
            self.assertFalse(ProviderPassRefund.objects.filter(purchase_id=purchase_id).exists())
        with ExitStack() as stack:
            reads = {alias: stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in ALIASES}
            verify(target, 'REVIEW', None, False, 'UNKNOWN')
            verify(neighbor, 'PENDING', 2000, True, 'COMMITTED')
        for alias, captured in reads.items():
            self.assertLessEqual({q['sql'].split()[0].upper() for q in captured},
                                 {'SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK'}, alias)

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False)
    def test_refund_history_and_paused_receipt_require_original_credit_in_each_store(self):
        buy_payload = {'client_request_id': 'pass-recover-buy', 'tier': 'BRONZE', 'days': 1,
                       'expected_daily_price': 2000, 'coin_units_per_coin': 100}
        refund_payload = {'client_request_id': 'pass-recover-refund'}
        purchase_id, refund_id = 8090, 8091
        route = '/api/users/provider-pass/'
        target = (self.first, 'sl.pass.test', self.token, 1999)
        neighbor = (self.second, 'xa.pass.test', self.neighbor_token, 0)
        original_transactions = {}
        create_purchase, create_refund = ProviderPassPurchase.objects.create, ProviderPassRefund.objects.create

        for store, host, token, funded in (target, neighbor):
            with store_context(store):
                shop = get_platform_wallet()
                shop.coin_units_per_coin = 100
                shop.save(update_fields=['coin_units_per_coin'])
            client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)
            with patch.object(ProviderPassPurchase.objects, 'create',
                              side_effect=lambda **fields: create_purchase(id=purchase_id, **fields)):
                bought = client.post(route, buy_payload, format='json')
            self.assertEqual(bought.data['code'], 0, bought.data)
            with store_context(store):
                purchase = ProviderPassPurchase.objects.get(pk=purchase_id)
                start = timezone.now() + timedelta(hours=2)
                ProviderPassPurchase.objects.filter(pk=purchase_id).update(
                    starts_at=start, expires_at=start + timedelta(days=1), created_at=self.old - timedelta(days=1),
                )
                profile = purchase.provider.escort_profile
                profile.pass_expires_at = start + timedelta(days=1)
                profile.save(update_fields=['pass_expires_at'])
                shop.balance = funded
                shop.save(update_fields=['balance'])
            with patch.object(ProviderPassRefund.objects, 'create',
                              side_effect=lambda **fields: create_refund(id=refund_id, **fields)):
                refunded = client.post(f'{route}{purchase_id}/refund/', refund_payload, format='json')
            self.assertEqual(refunded.data['code'], 0, refunded.data)
            with store_context(store):
                refund = ProviderPassRefund.objects.get(pk=refund_id)
                self.assertEqual(
                    (refund.provider_transaction.amount,
                     refund.shop_transaction.amount if refund.shop_transaction_id else None,
                     refund.shortfall_coin_hundredths),
                    (2000, -funded if funded else None, 2000 - funded),
                )
                original_transactions[store.pk] = (purchase.transaction, refund.provider_transaction)
                WalletBookWriteGate.objects.update_or_create(
                    pk=1, defaults={'paused': True, 'pause_request_id': 'pass-read-proof'},
                )

        cursor = self.data(self.get())['next_before_id']
        self.assertIsNotNone(cursor)

        def read_history(host, token, before_id=None):
            page = self.data(self.get(host=host, token=token, **({'before_id': before_id} if before_id else {})))
            return next(row for row in page['items'] if row['id'] == purchase_id)

        def read_refund(host, token):
            return self.data(self.resolve(refund_payload, host=host, token=token,
                                          operation='refund', purchase_id=purchase_id))

        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            valid = read_history(target[1], target[2], cursor)
            neighbor_before = read_history(neighbor[1], neighbor[2])
            self.assertEqual((valid['paid_amount'], valid['refunded_amount'], valid['coin_units_per_coin'],
                              valid['status']), (2000, 2000, 100, 'REFUNDED'))
            for _, host, token, _ in (target, neighbor):
                self.assertEqual(read_refund(host, token), {
                    'status': 'COMMITTED', 'operation': 'refund',
                    'client_request_id': refund_payload['client_request_id'], 'purchase_id': purchase_id,
                })

        payment, credit = original_transactions[self.first.pk]
        with store_context(self.first):
            Transaction.objects.filter(pk=credit.pk).update(amount=1999, balance_after=credit.balance_before + 1999)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), ExitStack() as stack:
            reads = {alias: stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in ALIASES}
            review = read_history(target[1], target[2], cursor)
            self.assertEqual(
                (review['paid_amount'], review['refunded_amount'], review['coin_units_per_coin'], review['status'],
                 review['refunded'], review['refundable'], review['points_returned']),
                (2000, None, 100, 'REVIEW', False, False, None),
            )
            self.assertEqual(read_refund(target[1], target[2]), {
                'status': 'UNKNOWN', 'operation': 'refund', 'client_request_id': refund_payload['client_request_id'],
            })
            self.assertEqual(read_history(neighbor[1], neighbor[2]), neighbor_before)
            self.assertEqual(read_refund(neighbor[1], neighbor[2])['status'], 'COMMITTED')
            self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'UNKNOWN')
        for alias, captured in reads.items():
            self.assertLessEqual({q['sql'].split()[0].upper() for q in captured},
                                 {'SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK'}, alias)

        with store_context(self.first), transaction.atomic():
            ProviderPassPurchase.objects.filter(pk=purchase_id).update(created_at=timezone.now())
            preview = next(row for row in self.preview() if row['id'] == purchase_id)
            self.assertEqual((preview['status'], preview['paid_amount'], preview['refunded_amount']),
                             ('REVIEW', 2000, None))
            transaction.set_rollback(True)

        with store_context(self.first), transaction.atomic():
            original_debit = ProviderPassRefund.objects.get(pk=refund_id).shop_transaction
            Transaction.objects.create(wallet_id=original_debit.wallet_id, tx_type=Transaction.TxType.PASS_INCOME,
                coin_units_per_coin=100, amount=-1, balance_before=1, balance_after=0,
                external_tx_id=credit.tx_no)
            review = read_history(target[1], target[2], cursor)
            self.assertEqual((review['status'], review['paid_amount'], review['refunded_amount']), ('REVIEW', None, None))
            transaction.set_rollback(True)

        with store_context(self.first):
            Transaction.objects.filter(pk=credit.pk).update(amount=credit.amount, balance_after=credit.balance_after)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertEqual(read_history(target[1], target[2], cursor), valid)
            self.assertEqual(read_refund(target[1], target[2])['status'], 'COMMITTED')
            self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'COMMITTED')

        with store_context(self.first), transaction.atomic():
            Transaction.objects.filter(pk=credit.pk).update(balance_after=credit.balance_after - 1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                review = read_history(target[1], target[2], cursor)
                self.assertEqual((review['status'], review['paid_amount'], review['refunded_amount']),
                                 ('REVIEW', 2000, None))
                self.assertEqual(read_refund(target[1], target[2])['status'], 'UNKNOWN')
                self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'UNKNOWN')
            ProviderPassPurchase.objects.filter(pk=purchase_id).update(created_at=timezone.now())
            preview = next(row for row in self.preview() if row['id'] == purchase_id)
            self.assertEqual((preview['status'], preview['paid_amount'], preview['refunded_amount']),
                             ('REVIEW', 2000, None))
            transaction.set_rollback(True)

        with store_context(self.first), transaction.atomic(), ExitStack() as stack:
            income_rows = Transaction.objects.filter(external_tx_id=payment.tx_no, tx_type=Transaction.TxType.PASS_INCOME)
            income_rows.update(external_tx_id=payment.tx_no.lower())
            self.assertNotEqual(payment.tx_no, payment.tx_no.lower())
            if connections[self.first.database_alias].vendor == 'sqlite':
                # Exercise the case-insensitive candidate selection used by the registered MySQL store.
                def case_insensitive_income(original):
                    return Transaction.objects.alias(receipt_key=Collate('external_tx_id', 'nocase')).filter(
                        receipt_key=original.tx_no, tx_type=Transaction.TxType.PASS_INCOME).order_by('pk')

                stack.enter_context(patch('users.pass_history._original_shop_income_rows', side_effect=case_insensitive_income))
                income_rows = case_insensitive_income(payment)
            self.assertEqual(income_rows.count(), 1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                review = read_history(target[1], target[2], cursor)
                self.assertEqual((review['status'], review['paid_amount'], review['refunded_amount']),
                                 ('REVIEW', None, None))
                self.assertEqual(read_refund(target[1], target[2])['status'], 'UNKNOWN')
            transaction.set_rollback(True)

        with store_context(self.second):
            neighbor_payment, _ = original_transactions[self.second.pk]
            neighbor_income = Transaction.objects.get(
                external_tx_id=neighbor_payment.tx_no, tx_type=Transaction.TxType.PASS_INCOME,
            )
            Transaction.objects.filter(pk=neighbor_income.pk).update(status=Transaction.Status.FAILED)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            review = read_history(neighbor[1], neighbor[2])
            self.assertEqual((review['status'], review['paid_amount'], review['refunded_amount']), ('REVIEW', None, None))
            self.assertEqual(read_refund(neighbor[1], neighbor[2])['status'], 'UNKNOWN')
            self.assertEqual(read_refund(target[1], target[2])['status'], 'COMMITTED')
        with store_context(self.second):
            Transaction.objects.filter(pk=neighbor_income.pk).update(status=neighbor_income.status)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertEqual(read_history(neighbor[1], neighbor[2]), neighbor_before)
            self.assertEqual(read_refund(neighbor[1], neighbor[2])['status'], 'COMMITTED')
        with store_context(self.first):
            income = Transaction.objects.get(external_tx_id=payment.tx_no, tx_type=Transaction.TxType.PASS_INCOME)
            original_debit = ProviderPassRefund.objects.get(pk=refund_id).shop_transaction
            self.assertEqual(original_debit.reversal_of_id, income.pk)
            unlinked_debit = Transaction.objects.create(
                wallet_id=income.wallet_id, tx_type=Transaction.TxType.PASS_INCOME, coin_units_per_coin=100,
                amount=-1, balance_before=1, balance_after=0, reversal_of=income,
            )
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'UNKNOWN')
            self.assertEqual(read_refund(target[1], target[2])['status'], 'UNKNOWN')
            review = read_history(target[1], target[2], cursor)
            self.assertEqual((review['status'], review['paid_amount'], review['refunded_amount']), ('REVIEW', None, None))
            self.assertEqual(read_refund(neighbor[1], neighbor[2])['status'], 'COMMITTED')
        with store_context(self.first):
            Transaction.objects.filter(pk=unlinked_debit.pk).update(status=Transaction.Status.FAILED)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'COMMITTED')
            self.assertEqual(read_refund(target[1], target[2])['status'], 'COMMITTED')
            self.assertEqual(read_history(target[1], target[2], cursor), valid)

        with store_context(self.first):
            foreign_income = Transaction.objects.get(external_tx_id=self.refunded.transaction.tx_no,
                                                     tx_type=Transaction.TxType.PASS_INCOME)
            Transaction.objects.filter(pk=original_debit.pk).update(reversal_of=foreign_income)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'UNKNOWN')
            self.assertEqual(read_refund(target[1], target[2])['status'], 'UNKNOWN')
            self.assertEqual(read_refund(neighbor[1], neighbor[2])['status'], 'COMMITTED')
            review = read_history(target[1], target[2], cursor)
            self.assertEqual((review['status'], review['paid_amount'], review['refunded_amount']), ('REVIEW', None, None))
        with store_context(self.first):
            Transaction.objects.filter(pk=original_debit.pk).update(reversal_of=income)

        for posting in (payment, income):
            with self.subTest(posting=posting.tx_type):
                with store_context(self.first):
                    Transaction.objects.filter(pk=posting.pk).update(status=Transaction.Status.FAILED)
                with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                    self.assertEqual(self.data(self.resolve(buy_payload))['status'], 'UNKNOWN')
                    self.assertIsNone(read_history(target[1], target[2], cursor)['paid_amount'])
                    self.assertEqual(
                        self.data(self.resolve(buy_payload, host=neighbor[1], token=neighbor[2]))['status'], 'COMMITTED',
                    )
                with store_context(self.first):
                    Transaction.objects.filter(pk=posting.pk).update(status=posting.status)

    def test_legacy_history_needs_original_points_return_to_report_refunded(self):
        cursor = self.data(self.get())['next_before_id']
        with store_context(self.first):
            ledger_id = ProviderPassRefund.objects.get(purchase=self.refunded).points_return_ledger_id
            PointLedger.objects.filter(pk=ledger_id).update(amount=10_000)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            row, = self.data(self.get(before_id=cursor))['items']
        self.assertEqual((row['id'], row['coin_units_per_coin']), (self.refunded.pk, 10))
        self.assertEqual((row['status'], row['refunded_amount'], row['points_returned'], row['refundable']),
                         ('REVIEW', None, None, False))
        self.assertEqual((row['paid_amount'], row['points_hundredths'], row['point_discount_amount']),
                         (180, 20_000, 20))

    @override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False)
    def test_legacy_refund_receipt_keeps_original_units_and_checks_recorded_fields(self):
        buy_payload = {'client_request_id': 'pass-tenths-buy', 'tier': 'BRONZE', 'days': 1}
        refund_payload = {'client_request_id': 'pass-tenths-refund'}
        route = '/api/users/provider-pass/'
        client = APIClient(HTTP_HOST='sl.pass.test', HTTP_AUTHORIZATION='Bearer ' + self.token)
        with store_context(self.first):
            type(self.wallet).objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=10)
        bought = client.post(route, buy_payload, format='json')
        self.assertEqual(bought.data['code'], 0, bought.data)
        purchase_id = bought.data['data']['history'][0]['id']
        with store_context(self.first):
            start = timezone.now() + timedelta(hours=2)
            purchase = ProviderPassPurchase.objects.get(pk=purchase_id)
            purchase.starts_at, purchase.expires_at = start, start + timedelta(days=1)
            purchase.save(update_fields=['starts_at', 'expires_at'])
            profile = purchase.provider.escort_profile
            profile.pass_expires_at = purchase.expires_at
            profile.save(update_fields=['pass_expires_at'])
        refunded = client.post(f'{route}{purchase_id}/refund/', refund_payload, format='json')
        self.assertEqual(refunded.data['code'], 0, refunded.data)
        with store_context(self.first):
            refund = ProviderPassRefund.objects.get(purchase_id=purchase_id)
            self.assertEqual((refund.provider_transaction.amount, refund.shop_transaction.amount), (200, -200))
            self.assertIsNone(refund.shop_transaction.reversal_of_id)
            income = Transaction.objects.get(external_tx_id=purchase.transaction.tx_no, tx_type=Transaction.TxType.PASS_INCOME)
            receipt = IdempotencyKey.objects.get(request_id=refund_payload['client_request_id'])
            body = {**receipt.response, 'data': dict(receipt.response['data'])}
            body['data'].pop('points_returned')
            self.assertNotIn('coin_units_per_coin', body['data'])
            IdempotencyKey.objects.filter(pk=receipt.pk).update(response=body)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
            row = self.data(self.get())['items'][0]
            self.assertEqual((row['id'], row['paid_amount'], row['refunded_amount'], row['coin_units_per_coin'],
                              row['points_returned'], row['status']), (purchase_id, 200, 200, 10, 0, 'REFUNDED'))
            lookup = self.data(self.resolve(refund_payload, operation='refund', purchase_id=purchase_id))
            self.assertEqual(lookup['status'], 'COMMITTED')
        complete = ('REFUNDED', 200, 200, 'COMMITTED')
        unverified = ('REVIEW', None, None, 'UNKNOWN')

        def read_original():
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                row = self.data(self.get())['items'][0]
                lookup = self.data(self.resolve(refund_payload, operation='refund', purchase_id=purchase_id))
            return (row['status'], row['paid_amount'], row['refunded_amount'], lookup['status'])

        for missing, expected in ((True, complete), (False, unverified)):
            with self.subTest(missing_original_income=missing), store_context(self.first), transaction.atomic():
                income_rows = Transaction.objects.filter(pk=income.pk)
                if missing:
                    income_rows.delete()
                else:
                    income_rows.update(status=Transaction.Status.FAILED)
                result = read_original()
                transaction.set_rollback(True)
                self.assertEqual(result, expected)
        for original in (income, refund.shop_transaction):
            for attempt_status, expected in ((Transaction.Status.FAILED, complete), (Transaction.Status.SUCCESS, unverified)):
                with (self.subTest(duplicate_of=original.pk, attempt_status=attempt_status),
                      store_context(self.first), transaction.atomic()):
                    Transaction.objects.create(wallet_id=original.wallet_id, tx_type=Transaction.TxType.PASS_INCOME,
                        amount=original.amount, coin_units_per_coin=10, external_tx_id=original.external_tx_id,
                        balance_before=original.balance_before, status=attempt_status,
                        balance_after=original.balance_after if attempt_status == 'SUCCESS' else original.balance_before)
                    result = read_original()
                    transaction.set_rollback(True)
                    self.assertEqual(result, expected)
        for field, value in (('refunded_amount', 201), ('coin_units_per_coin', 100), ('points_returned', 1)):
            with self.subTest(field=field):
                with store_context(self.first):
                    altered = {**body, 'data': {**body['data'], field: value}}
                    IdempotencyKey.objects.filter(pk=receipt.pk).update(response=altered)
                with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                    self.assertEqual(
                        self.data(self.resolve(refund_payload, operation='refund', purchase_id=purchase_id))['status'],
                        'UNKNOWN',
                    )

    def test_unverified_pending_purchase_cannot_advertise_payment_or_refund(self):
        with store_context(self.first):
            purchase = self.purchase(self.wallet, self.now, paid=180, discount=20, units=100,
                                     starts_at=self.now + timedelta(hours=2))
            self.record_points(self.wallet, purchase)
            ledger_id = purchase.point_redemption.ledger_id
            payment = purchase.transaction
            income = Transaction.objects.get(external_tx_id=payment.tx_no, tx_type=Transaction.TxType.PASS_INCOME)
            other = self.other_rows[0]

        def verify(expected):
            for rows in (self.data(self.get())['items'], self.preview()):
                row = next(item for item in rows if item['id'] == purchase.pk)
                self.assertEqual((row['status'], row['paid_amount'], row['refundable']), expected)

        verify(('PENDING', 1800, True))
        for model, pk, damaged, original in (
            (Transaction, payment.pk, {'status': 'FAILED'}, {'status': 'SUCCESS'}),
            (Transaction, income.pk, {'status': 'FAILED'}, {'status': 'SUCCESS'}),
            (PointLedger, ledger_id, {'amount': -19_000}, {'amount': -20_000}),
            (ProviderPassPurchase, other.pk, {'transaction_id': payment.pk}, {'transaction_id': other.transaction_id}),
        ):
            with self.subTest(model=model.__name__, pk=pk):
                with store_context(self.first):
                    model.objects.filter(pk=pk).update(**damaged)
                verify(('REVIEW', None, False))
                with store_context(self.first):
                    model.objects.filter(pk=pk).update(**original)
        verify(('PENDING', 1800, True))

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
            known = self.purchase(wallet, self.now, starts_at=self.now + timedelta(hours=2))
            unknown = self.purchase(wallet, self.now, starts_at=self.now + timedelta(hours=3))
            wrong_profile = self.purchase(wallet, self.now)
            ProviderPassPurchase.objects.filter(pk=known.pk).update(account_id=None)
            ProviderPassPurchase.objects.filter(pk=unknown.pk).update(account_id=None, business_cycle=None)
            ProviderPassPurchase.objects.filter(pk=wrong_profile.pk).update(provider_id=self.sibling.provider_id)
        page = self.data(self.get())
        self.assertEqual(page['items'][0]['id'], known.pk)
        for rows in (page['items'], self.preview()):
            ids = {row['id'] for row in rows}
            self.assertIn(known.pk, ids)
            self.assertFalse(ids.intersection({unknown.pk, wrong_profile.pk}))
        self.assertEqual(self.get(before_id=unknown.pk).status_code, 400)

        with store_context(self.first):
            account = self.wallet.account
            ClubAccount.objects.filter(pk=account.pk).update(business_cycle=2)
            account.refresh_from_db()
            new_token = issue_account_tokens(account)[0]
        self.assertEqual(self.get().status_code, 401)
        self.assertEqual(self.get(token=new_token, before_id=known.pk).status_code, 400)
        self.assertEqual(self.data(self.get(token=new_token)), {'items': [], 'next_before_id': None})
        self.assertEqual(self.preview(token=new_token), [])
        with store_context(self.first):
            current = self.purchase(self.wallet, self.now)
        page = self.data(self.get(token=new_token))
        self.assertEqual([row['id'] for row in page['items']], [current.pk])
        self.assertEqual([row['id'] for row in self.preview(token=new_token)], [current.pk])

    def test_preview_reads_existing_wallet_without_binding_it(self):
        with store_context(self.first):
            type(self.wallet).objects.filter(pk=self.wallet.pk).update(account_id=None)
        with ExitStack() as stack:
            reads = {alias: stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in ALIASES}
            self.assertEqual(len(self.preview()), 20)
        for alias, captured in reads.items():
            self.assertLessEqual({q['sql'].split()[0].upper() for q in captured},
                                 {'SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK'}, alias)
        with store_context(self.first):
            self.wallet.refresh_from_db()
            self.assertIsNone(self.wallet.account_id)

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
