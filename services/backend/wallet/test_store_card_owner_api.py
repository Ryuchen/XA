from contextlib import ExitStack, contextmanager
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from stores.context import store_context
from stores.db import transaction
from stores.license_status import status_for_store
from stores.models import PlatformAccount, Store, StoreLicenseCode, StoreLicenseContract
from wallet.models import BossCard, PrepaidCardProduct, StoreCardReceipt, Wallet
from wallet.recharge_receipts import receipt_key


LIST_URL = '/api/wallet/store-cards/'
DETAIL_URL = f'{LIST_URL}74002/'
LEFT_HOST = 'sl.esports.club'
RIGHT_HOST = 'xa.esports.club'
READ_SQL = ('SELECT ', 'SAVEPOINT ', 'RELEASE SAVEPOINT ')


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class StoreCardOwnerApiTest(APITestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def setUp(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
            # Keep these fixtures within their rollback transaction. The separate
            # card-order concurrency test uses the real MySQL snapshot.
            self.enterContext(patch('wallet.store_card_owner_read.read_wallet_book', side_effect=transaction.atomic))
        self.store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
            'database_alias': 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default',
        })
        self.boss, self.card, self.token = self.make_card(self.store)
        self.owner = self.client_for(self.token)

    def make_card(self, store, balance=15_019):
        with store_context(store):
            boss = ClubAccount.objects.create(pk=74001, username='card-api-owner', account_no='card-api-owner',
                                              account_type=ClubAccount.AccountType.BOSS)
            clerk = ClubAccount.objects.create(username='card-private-operator', account_no='private-operator',
                                               account_type=ClubAccount.AccountType.STAFF)
            product = PrepaidCardProduct.objects.create(
                name='原卡档', opening_fen=1_200, minimum_renewal_fen=300, principal_ceiling_fen=5_000,
                version=1, price_rate=99, eligible_service_ids=[31], review='APPROVED', enabled=True,
            )
            card = BossCard.objects.create(pk=74002, boss=boss, product=product, status=BossCard.Status.ACTIVE,
                                           principal_hundredths=balance, opening_version=1,
                                           opening_price_rate=99, opening_service_ids=[31])
            for kind, amount in (('OPENING', 1_200), ('RENEWAL', 300)):
                trade = f'private-card-reference-{kind}'
                StoreCardReceipt.objects.create(card=card, kind=kind, paid_fen=amount, operator=clerk,
                                                trade_no=trade, receipt_key=receipt_key(trade))
            token = issue_account_tokens(boss)[0]
        return boss, card, token

    def client_for(self, token, host=LEFT_HOST):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def read_with_sql(self):
        statements = []

        def capture(execute, sql, params, many, context):
            normalized = sql.lstrip().upper().replace('"', '').replace('`', '')
            routing_write = normalized.startswith((
                'INSERT INTO CLUB_ACCOUNTS_STOREROUTINGSNAPSHOT ', 'UPDATE CLUB_ACCOUNTS_STOREROUTINGSNAPSHOT ',
            )) or (normalized.startswith('INSERT INTO IDENTIFIERS_ENTITYNUMBER ')
                   and tuple(params[1:3]) == ('club_accounts.storeroutingsnapshot', '1'))
            statements.append((context['connection'].alias, normalized, routing_write))
            return execute(sql, params, many, context)

        with ExitStack() as stack:
            for alias in self.databases:
                stack.enter_context(connections[alias].execute_wrapper(capture))
            stack.enter_context(self.captureOnCommitCallbacks(execute=True))
            listing = self.owner.get(LIST_URL)
            detail = self.owner.get(DETAIL_URL)
        return listing, detail, statements

    def test_reads_original_terms_and_projected_cash_without_business_writes(self):
        with store_context(self.store):
            PrepaidCardProduct.objects.filter(pk=self.card.product_id).update(
                version=2, price_rate=95, eligible_service_ids=[33], review='PENDING', enabled=False,
            )
            before_card = BossCard.objects.values().get(pk=self.card.pk)
            before_receipts = list(self.card.receipts.order_by('pk').values())

        # The shared router may publish its first snapshot and assign it an entity number.
        _, _, cold_sql = self.read_with_sql()
        cold_writes = [(alias, sql, routing_write) for alias, sql, routing_write in cold_sql
                       if not sql.startswith(READ_SQL)]
        self.assertTrue(all(alias == self.store.database_alias and routing_write
                            for alias, _, routing_write in cold_writes), cold_writes)
        listing, detail, warm_sql = self.read_with_sql()
        self.assertTrue(any('WALLET_BOSSCARD' in sql for _, sql, _ in warm_sql))
        self.assertEqual([sql for _, sql, _ in warm_sql if not sql.startswith(READ_SQL)], [])

        card_data = {
            'card_id': self.card.pk, 'status': 'ACTIVE', 'balance': 15_019, 'coin_units_per_coin': 100,
            'opening_terms': {'tier_id': self.card.product_id, 'tier_version': 1, 'price_rate': 99,
                              'eligible_service_ids': [31]},
            'consumed_amount': None, 'refunded_amount': None, 'received_fen': None,
            'payment_verification_status': 'UNVERIFIED',
        }
        for response in (listing, detail):
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(listing.json(), {'code': 0, 'data': [card_data]})
        self.assertEqual(detail.json(), {'code': 0, 'data': {**card_data, 'payments': [
            {'kind': 'OPENING', 'received_fen': None}, {'kind': 'RENEWAL', 'received_fen': None},
        ]}})
        self.assertEqual(self.owner.head(DETAIL_URL).status_code, 200)
        self.assertEqual(self.owner.post(DETAIL_URL, {}, format='json').status_code, 405)
        self.assertEqual(self.owner.post(LIST_URL, {}, format='json').status_code, 405)

        with store_context(self.store):
            self.assertEqual(BossCard.objects.values().get(pk=self.card.pk), before_card)
            self.assertEqual(list(self.card.receipts.order_by('pk').values()), before_receipts)
            self.assertFalse(Wallet.objects.filter(account=self.boss).exists())

    def test_revocation_committed_after_snapshot_refuses_history(self):
        from wallet.store_card_owner_read import _owner_snapshot

        @contextmanager
        def revoke_on_snapshot_close():
            with _owner_snapshot():
                yield
            ClubAccount.objects.filter(pk=self.boss.pk).update(can_login=False)

        with patch('wallet.store_card_owner_read._owner_snapshot', side_effect=revoke_on_snapshot_close) as read:
            response = self.owner.get(DETAIL_URL)
        read.assert_called_once()
        self.assertEqual(response.status_code, 403, response.data)
        self.assertNotIn('data', response.data)
        self.assertEqual(self.owner.get(DETAIL_URL).status_code, 401)

    def test_zero_balance_and_no_receipts_preserve_unknown_cash(self):
        with store_context(self.store):
            closed = BossCard.objects.create(
                boss=self.boss, product_id=self.card.product_id, status=BossCard.Status.CLOSED,
                principal_hundredths=0, opening_version=1, opening_price_rate=99, opening_service_ids=[31],
            )
        response = self.owner.get(f'{LIST_URL}{closed.pk}/')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual((data['status'], data['balance'], data['payments']), ('CLOSED', 0, []))
        self.assertEqual(data['payment_verification_status'], 'UNVERIFIED')
        self.assertIsNone(data['received_fen'])
        self.assertIsNone(data['consumed_amount'])
        self.assertIsNone(data['refunded_amount'])

    def test_same_store_owner_scope_and_current_identity(self):
        self.assertEqual(APIClient(HTTP_HOST=LEFT_HOST).get(LIST_URL).status_code, 401)
        with store_context(self.store):
            other = ClubAccount.objects.create(username='card-api-other', account_no='card-api-other',
                                               account_type=ClubAccount.AccountType.BOSS)
            other_client = self.client_for(issue_account_tokens(other)[0])
        self.assertEqual(other_client.get(LIST_URL).json(), {'code': 0, 'data': []})
        foreign = other_client.get(DETAIL_URL)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(foreign.json(), other_client.get(f'{LIST_URL}74003/').json())

        with store_context(self.store):
            ClubAccount.objects.filter(pk=self.boss.pk).update(business_cycle=self.boss.business_cycle + 1)
            self.boss.refresh_from_db()
            current_client = self.client_for(issue_account_tokens(self.boss)[0])
        for url in (LIST_URL, DETAIL_URL):
            self.assertEqual(self.owner.get(url).status_code, 401)
            self.assertEqual(current_client.get(url).status_code, 200)

        with store_context(self.store):
            ClubAccount.objects.filter(pk=self.boss.pk).update(account_type=ClubAccount.AccountType.STAFF)
            self.boss.refresh_from_db()
            staff_client = self.client_for(issue_account_tokens(self.boss)[0])
        for url in (LIST_URL, DETAIL_URL):
            self.assertEqual(current_client.get(url).status_code, 401)
            self.assertEqual(staff_client.get(url).status_code, 403)

    def test_existing_card_after_downgrade_and_tier_disable(self):
        now = timezone.now()
        actor = PlatformAccount.objects.create(username='card-api-license-fixture')
        contract = StoreLicenseContract.objects.create(store=self.store, amount_due_fen=0,
                                                       created_by=actor, updated_by=actor)
        with store_context(self.store):
            clerk_id = self.card.receipts.get(kind='OPENING').operator_id
        grant = dict(store=self.store, contract=contract, created_by=actor, activated_by_id=clerk_id,
                     ends_at=now + timedelta(days=30))
        initial = now - timedelta(days=2)
        StoreLicenseCode.objects.create(**grant, code_digest='a' * 64, starts_at=initial,
                                        activated_at=initial, tier='PRO', kind='INITIAL')
        self.assertEqual(status_for_store(self.store, now=now)['tier'], 'PRO')
        original = self.owner.get(DETAIL_URL)
        self.assertEqual(original.status_code, 200, original.content)

        downgrade = now - timedelta(days=1)
        StoreLicenseCode.objects.create(**grant, code_digest='b' * 64, starts_at=downgrade,
                                        activated_at=downgrade, tier='BASIC', kind='CHANGE')
        self.assertEqual(status_for_store(self.store, now=now)['tier'], 'BASIC')
        with store_context(self.store):
            PrepaidCardProduct.objects.filter(pk=self.card.product_id).update(enabled=False)
        self.assertEqual(self.owner.get(DETAIL_URL).json(), original.json())
        self.assertEqual(self.owner.get(LIST_URL).json()['data'][0]['card_id'], self.card.pk)

        self.store.status = Store.Status.DISABLED
        self.store.save(update_fields=['status'])
        for url in (LIST_URL, DETAIL_URL):
            self.assertEqual(self.owner.get(url).status_code, 403)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_same_number_at_two_hosts(self):
        second = Store.objects.create(slug='xinan', name='兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        boss, card, token = self.make_card(second, balance=9_000)
        self.assertEqual((boss.pk, card.pk), (self.boss.pk, self.card.pk))
        neighbor = self.client_for(token, RIGHT_HOST)
        for url, collection in ((LIST_URL, True), (DETAIL_URL, False)):
            for client, balance in ((self.owner, 15_019), (neighbor, 9_000)):
                response = client.get(url)
                self.assertEqual(response.status_code, 200, response.content)
                data = response.json()['data']
                self.assertEqual((data[0] if collection else data)['balance'], balance)
            self.assertEqual(self.client_for(self.token, RIGHT_HOST).get(url).status_code, 401)
            self.assertEqual(self.client_for(token, LEFT_HOST).get(url).status_code, 401)
            self.assertEqual(self.owner.get(url, HTTP_X_STORE_SLUG='xinan').status_code, 400)
            self.assertEqual(self.owner.get(url, {'store': 'xinan'}).status_code, 400)
