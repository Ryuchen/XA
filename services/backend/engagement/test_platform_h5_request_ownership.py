"""Platform brand and contract actions share the target store's receipt number."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from stores.context import store_context
from stores.models import (
    PlatformAccount, PlatformRoleGrant, Store, StoreH5Authorization, StoreH5Contract,
    StoreH5ContractRequest, StoreH5PaymentReceipt, StoreRegistryLock,
)
from stores.platform_auth import issue_tokens
from stores.test_h5_customization import H5_API_SETTINGS, H5CustomizationFixtures

from .models import H5BrandChange
from .test_h5_branding import H5ModulesAPITestCase


class PlatformH5RequestOwnershipTests(H5ModulesAPITestCase):
    def quote_body(self, key, *, renewal=False):
        start = self.end if renewal else self.end - timedelta(days=365)
        return {'client_request_id': key, 'contract_number': 'QA-' + key, 'contract_version': 1,
                'amount_due_fen': 10_000, 'starts_at': start.isoformat(),
                'ends_at': (start + timedelta(days=365)).isoformat()}

    def payment_body(self, key):
        proof = f'qa-clearing:transfer-{key}'
        return {'client_request_id': key, 'amount_fen': 10_000, 'received_at': self.now.isoformat(),
                'evidence_ref': proof, 'evidence_sha256': sha256(proof.encode()).hexdigest()}

    def original(self, store, key, client=None):
        return (client or self.platform).get(f'{self.platform_path(store)}/receipts/{key}')

    def other_operator(self):
        actor = PlatformAccount.objects.create(username='qa-h5-other-super', phone='13800008322', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role='SUPER_ADMIN', scope_slug='*')
        token = issue_tokens(actor, 'SMS', actor.phone)[0]
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def assert_conflict(self, response):
        self.assertEqual((response.status_code, response.data.get('errorCode')),
                         (409, 'REQUEST_ID_CONFLICT'), response.content)

    def test_brand_first_blocks_quote_payment_and_payment_alias(self):
        initial = self.open(self.first)
        path = self.platform_path(self.first)
        key = 'qa-brand-owns-platform-number'
        body = self.body(key)
        self.ok(self.platform.post(path + '/branding', body, format='json'))
        saved = self.ok(self.original(self.first, key))
        self.assertEqual(saved['result']['branding'], body['branding'])

        quote = self.quote_body(key.upper(), renewal=True)
        self.assert_conflict(self.platform.post(path + '/h5-contracts', quote, format='json'))
        self.assertEqual(StoreH5Contract.objects.count(), 1)
        project = H5CustomizationFixtures.quote(self, key)
        self.assert_conflict(self.platform.post(path + '/h5-customization-projects', project, format='json'))
        quoted = self.ok(self.platform.post(path + '/h5-contracts', self.quote_body('qa-new-term', renewal=True),
                                            format='json'), 201)
        contract_id = quoted['result']['contract']['id']
        other = self.other_operator()
        self.assert_conflict(other.post(path + '/branding', body, format='json'))
        for client in (self.platform, other):
            self.assert_conflict(client.post(f'{path}/h5-contracts/{contract_id}/receipts',
                                             self.payment_body(key), format='json'))

        receipt = initial['result']['receipt']
        alias = {field: receipt[field] for field in ('amount_fen', 'received_at', 'evidence_ref', 'evidence_sha256')}
        initial_contract = initial['result']['contract']['id']
        self.assert_conflict(self.platform.post(f'{path}/h5-contracts/{initial_contract}/receipts',
                                                {**alias, 'client_request_id': key}, format='json'))
        self.assertEqual(StoreH5PaymentReceipt.objects.count(), 1)
        self.assertEqual(StoreH5Authorization.objects.count(), 1)
        self.assertFalse(StoreH5ContractRequest.objects.filter(store=self.first, client_request_id=key).exists())
        self.assertEqual(self.ok(self.original(self.first, key)), saved)

    def test_quote_and_payment_first_block_new_brand_across_platform_operators(self):
        self.open(self.first)
        path = self.platform_path(self.first)
        quote_body = self.quote_body('qa-platform-quote-before-brand', renewal=True)
        quote = self.ok(self.platform.post(path + '/h5-contracts', quote_body, format='json'), 201)
        pay_body = self.payment_body('qa-platform-payment-before-brand')
        contract_id = quote['result']['contract']['id']
        pay_path = f'{path}/h5-contracts/{contract_id}/receipts'
        paid = self.ok(self.platform.post(pay_path, pay_body, format='json'), 201)
        other = self.other_operator()

        for saved in (quote, paid):
            key = saved['client_request_id']
            for client in (self.platform, other):
                self.assert_conflict(client.post(path + '/branding', self.body(key), format='json'))
                self.assertEqual(self.ok(self.original(self.first, key, client)), saved)

        self.assertEqual(self.ok(other.post(path + '/h5-contracts', quote_body, format='json')), quote)
        self.assertEqual(self.ok(other.post(pay_path, pay_body, format='json')), paid)
        self.assertEqual(StoreH5PaymentReceipt.objects.filter(contract_id=contract_id).count(), 1)
        self.assertEqual(StoreH5Authorization.objects.filter(contract_id=contract_id).count(), 1)
        with store_context(self.first):
            self.assertFalse(H5BrandChange.objects.exists())

    def test_same_number_in_another_store_has_a_separate_receipt(self):
        self.open(self.first)
        key = 'qa-two-stores-same-platform-number'
        body = self.body(key)
        self.ok(self.platform.post(self.platform_path(self.first) + '/branding', body, format='json'))
        quote = self.ok(self.platform.post(self.platform_path(self.second) + '/h5-contracts',
                                           self.quote_body(key), format='json'), 201)
        self.assertEqual(self.ok(self.original(self.first, key))['result']['branding'], body['branding'])
        self.assertEqual(self.ok(self.original(self.second, key)), quote)

    def test_historical_collision_stays_ambiguous_and_keeps_each_original(self):
        self.open(self.first)
        path = self.platform_path(self.first)
        key = 'qa-legacy-brand-and-quote-number'
        brand_body = self.body(key)
        published = self.ok(self.platform.post(path + '/branding', brand_body, format='json'))
        quote_body = self.quote_body('qa-legacy-quote-basis', renewal=True)
        quote = self.ok(self.platform.post(path + '/h5-contracts', quote_body, format='json'), 201)
        basis = StoreH5ContractRequest.objects.get(store=self.first, client_request_id=quote['client_request_id'])
        legacy = StoreH5ContractRequest.objects.create(store=self.first, client_request_id=key, actor=basis.actor,
                                                       fingerprint=basis.fingerprint, result=basis.result)
        self.assert_conflict(self.original(self.first, key))

        retried = self.ok(self.platform.post(path + '/branding', brand_body, format='json'))
        self.assertEqual((retried['version'], retried['branding']), (published['version'], published['branding']))
        self.assertEqual(self.ok(self.platform.post(path + '/h5-contracts',
                                                    {**quote_body, 'client_request_id': key}, format='json')),
                         {**quote, 'client_request_id': key})
        self.assert_conflict(self.original(self.first, key))
        self.assertEqual(StoreH5ContractRequest.objects.get(store=self.first, client_request_id=key).pk, legacy.pk)
        self.assertEqual(StoreH5Contract.objects.count(), 2)
        with store_context(self.first):
            self.assertEqual(H5BrandChange.objects.get(client_request_id=key).version, 1)
            self.assertEqual(H5BrandChange.objects.count(), 1)

    def test_store_database_unavailable_preserves_existing_contract_replay(self):
        path = self.platform_path(self.first)
        body = self.quote_body('qa-quote-before-brand-read-outage')
        original = self.ok(self.platform.post(path + '/h5-contracts', body, format='json'), 201)
        new_body = self.quote_body('qa-brand-read-unavailable', renewal=True)
        with patch('engagement.h5_branding.read_receipt', side_effect=DatabaseError('synthetic store read outage')):
            new = self.platform.post(path + '/h5-contracts', new_body, format='json')
            self.assertEqual((new.status_code, new.data['errorCode']), (503, 'H5_BRAND_UNAVAILABLE'))
            self.assertEqual(self.ok(self.platform.post(path + '/h5-contracts', body, format='json')), original)
            self.assertEqual(self.ok(self.original(self.first, body['client_request_id'])), original)
        self.assertEqual(StoreH5Contract.objects.count(), 1)

    def test_first_quote_and_payment_can_precede_store_database_initialization(self):
        store = Store.objects.create(slug='new-h5-store', name='合成待初始化', database_alias='unprepared_h5_store')
        path = self.platform_path(store)
        quote = self.ok(self.platform.post(path + '/h5-contracts', self.quote_body('qa-uninitialized-quote'),
                                           format='json'), 201)
        contract_id = quote['result']['contract']['id']
        pay_body = self.payment_body('qa-uninitialized-payment')
        paid = self.ok(self.platform.post(f'{path}/h5-contracts/{contract_id}/receipts', pay_body, format='json'), 201)
        self.assertIsNotNone(paid['result']['authorization'])
        self.assertEqual(self.ok(self.original(store, pay_body['client_request_id'])), paid)


@skipUnless(
    connection.vendor == 'mysql' and settings.ISOLATED_CONTROL_PLANE
    and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
    'Requires a disposable MySQL control database and two store databases',
)
@override_settings(**H5_API_SETTINGS)
class PlatformH5RequestOwnershipConcurrencyTests(H5CustomizationFixtures, TransactionTestCase):
    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        super().setUp()

    def test_brand_and_annual_quote_cannot_both_claim_one_request_number(self):
        self.annual(self.first)
        path = self.path(self.first)
        key = 'qa-platform-h5-concurrent-number'
        brand = {'display_name': '合成客户中心', 'primary_color': '#325FA9', 'welcome': '欢迎预约',
                 'support_label': '本店客服', 'density': 'compact'}
        brand_body = {'client_request_id': key, 'expected_version': '0', 'branding': brand}
        quote_body = {'client_request_id': key, 'contract_number': 'QA-H5-NEXT-ANNUAL', 'contract_version': 1,
                      'amount_due_fen': 10_000, 'starts_at': self.end.isoformat(),
                      'ends_at': (self.end + timedelta(days=365)).isoformat()}
        client_defaults = self.platform.defaults.copy()

        def submit(suffix, body):
            try:
                return APIClient(**client_defaults).post(path + suffix, body, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic(using='default'):
                Store.objects.select_for_update().get(pk=self.first.pk)
                pending = [pool.submit(submit, '/branding', brand_body),
                           pool.submit(submit, '/h5-contracts', quote_body)]
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    store_waiters = mysql_locking_sessions(connection, Store._meta.db_table)
                    registry_waiters = mysql_locking_sessions(connection, StoreRegistryLock._meta.db_table, row_id=1)
                    if store_waiters and registry_waiters:
                        break
                    sleep(0.04)
                else:
                    self.fail('Competing platform actions did not reach the control database locks')
            brand_result, quote_result = [future.result(timeout=30) for future in pending]

        if brand_result.status_code == 200:
            self.error(quote_result, 409, 'REQUEST_ID_CONFLICT')
            self.assertEqual(self.request_receipt(self.first, key)['result']['branding'], brand)
            self.assertEqual(StoreH5Contract.objects.filter(store=self.first).count(), 1)
        else:
            self.error(brand_result, 409, 'REQUEST_ID_CONFLICT')
            self.assertEqual(self.request_receipt(self.first, key), self.ok(quote_result, 201))
            with store_context(self.first):
                self.assertFalse(H5BrandChange.objects.filter(client_request_id=key).exists())
