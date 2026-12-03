"""Project-specific H5 approval, receipt, and publication through real platform APIs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.db import DatabaseError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from .models import (PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store, StoreH5CustomizationEvent,
                     StoreH5CustomizationProject, StoreH5PaymentReceipt, StoreRegistryLock)
from .platform_auth import issue_tokens


H5_API_SETTINGS = dict(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
)


class H5CustomizationFixtures:
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        self.now = timezone.now()
        self.end = self.now + timedelta(minutes=3)
        alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
        self.first, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '合成声浪', 'entity_prefix': 'SL', 'database_alias': alias,
            'status': Store.Status.ACTIVE, 'initialized_at': self.now,
        })
        self.second = Store.objects.create(slug='xinan', name='合成兴安', entity_prefix='XA',
            database_alias='store_b', status=Store.Status.ACTIVE, initialized_at=self.now)
        self.reviewer, self.grant, self.platform = self.actor('qa-customization-reviewer', 'SUPER_ADMIN', '13800008331')

    def actor(self, name, role, phone):
        account = PlatformAccount.objects.create(username=name, phone=phone, is_phone_verified=True)
        grant = PlatformRoleGrant.objects.create(account=account, role=role, scope_slug='*')
        token = issue_tokens(account, 'SMS', account.phone)[0]
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        return account, grant, client

    def path(self, store):
        return f'/api/admin/platform/saas/modules/{store.slug}'

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.data.get('errorCode'), code)

    def request_receipt(self, store, key):
        return self.ok(self.platform.get(self.path(store) + f'/receipts/{key}'))

    def quote(self, key='qa-project-quote', **override):
        return {'client_request_id': key, 'contract_number': 'QA-H5-LAYOUT-PROJECT', 'contract_version': 1,
                'scope': '老板端首页布局调整，保留原服务入口', 'amount_due_fen': 24_000,
                'delivery_due_on': (self.now + timedelta(days=14)).date().isoformat(), **override}

    def create(self, store, **overrides):
        base = self.path(store) + '/h5-customization-projects'
        quoted = self.ok(self.platform.post(base, self.quote(**overrides), format='json'), 201)
        row = quoted['result']['project']
        return f"{base}/{row['id']}"

    def proof(self, ref):
        return {'evidence_ref': ref, 'evidence_sha256': sha256(f'isolated original {ref}'.encode()).hexdigest()}

    def cash(self, key, amount, evidence_ref):
        return {'client_request_id': key, 'amount_fen': amount, 'received_at': self.now.isoformat(),
                **self.proof(evidence_ref)}

    def annual(self, store):
        base = self.path(store) + '/h5-contracts'
        quote = self.ok(self.platform.post(base, {'client_request_id': 'qa-annual-quote',
            'contract_number': 'QA-H5-ANNUAL', 'contract_version': 1, 'amount_due_fen': 10_000,
            'starts_at': (self.end - timedelta(days=365)).isoformat(), 'ends_at': self.end.isoformat(),
        }, format='json'), 201)
        contract = f"{base}/{quote['result']['contract']['id']}"
        cash = self.cash('qa-annual-payment', 10_000, f'qa-clearing:annual-{store.slug}')
        paid = self.ok(self.platform.post(contract + '/receipts', cash, format='json'), 201)
        self.assertIsNotNone(paid['result']['authorization'])
        return contract, cash

    def approve(self, url, key='qa-project-approval', ref='qa-contract:project-signed'):
        body = {'client_request_id': key, 'signed_at': self.now.isoformat(), **self.proof(ref)}
        return self.ok(self.platform.post(url + '/approve', body, format='json'), 201)['result']['event']

    def delivery_payload(self, version):
        reference = f'qa-artifact:boss-home-v{version}'
        return {'client_request_id': f'qa-delivery-v{version}', 'version': version, 'artifact_ref': reference,
                'artifact_sha256': sha256(reference.encode()).hexdigest(), 'delivered_at': self.now.isoformat()}

    def deliver(self, url, version):
        response = self.platform.post(url + '/deliver', self.delivery_payload(version), format='json')
        return self.ok(response, 201)['result']['event']

    def acceptance_payload(self, delivery, *, ref=None):
        version = delivery['version']
        return {'client_request_id': f'qa-accept-v{version}', 'version': version, 'delivery_id': delivery['id'],
                'artifact_sha256': delivery['artifact_sha256'], 'accepted_at': self.now.isoformat(),
                **self.proof(ref or f'qa-acceptance:boss-home-v{version}')}

    def accept(self, url, delivery, *, ref=None):
        response = self.platform.post(url + '/accept', self.acceptance_payload(delivery, ref=ref), format='json')
        return self.ok(response, 201)['result']['event']

    def release_payload(self, version, acceptance_id, expected=0):
        return {'client_request_id': f'qa-publish-v{version}', 'version': version,
                'expected_published_version': expected, 'acceptance_id': acceptance_id}


@override_settings(**H5_API_SETTINGS)
class H5CustomizationTests(H5CustomizationFixtures, TestCase):
    def test_quote_retains_scope_and_requires_current_platform_authority(self):
        _, _, finance = self.actor('qa-customization-finance', 'FINANCE', '13800008332')
        base = self.path(self.first) + '/h5-customization-projects'
        self.error(finance.post(base, self.quote(), format='json'), 403, 'PLATFORM_FORBIDDEN')
        self.assertFalse(StoreH5CustomizationProject.objects.exists())
        self.annual(self.first)
        self.error(self.platform.post(base, self.quote(contract_number='QA-H5-ANNUAL'), format='json'),
                   409, 'H5_CUSTOMIZATION_SEPARATE_CONTRACT_REQUIRED')
        self.assertEqual(self.platform.post(base, self.quote(css='body{}'), format='json').status_code, 400)
        url = self.create(self.first)
        detail = self.ok(self.platform.get(url))
        terms = detail['project']
        self.assertEqual(terms['store_slug'], self.first.slug)
        self.assertEqual(terms['surface'], 'BOSS_H5_HOME_LAYOUT')
        self.assertEqual(terms['scope'], self.quote()['scope'])
        self.assertEqual(terms['delivery_due_on'], self.quote()['delivery_due_on'])
        self.assertEqual((terms['amount_due_fen'], terms['amount_received_fen']), (24_000, 0))
        self.assertEqual(detail['events'], [])
        self.assertIsNone(detail['current_publication'])
        quote = self.ok(self.platform.post(base, self.quote(), format='json'))
        self.assertEqual(self.request_receipt(self.first, self.quote()['client_request_id']), quote)
        self.assertEqual(self.platform.post(base, self.quote(amount_due_fen=25_000), format='json').status_code, 409)
        wrong_url = url.replace('/shenglang/', '/xinan/')
        self.assertEqual(self.platform.get(wrong_url).status_code, 404)
        approval = {'client_request_id': 'qa-not-approved', 'signed_at': self.now.isoformat(),
                    **self.proof('qa-contract:wrong-project')}
        self.assertEqual(self.platform.post(wrong_url + '/approve', approval, format='json').status_code, 404)
        self.error(finance.post(url + '/approve', approval, format='json'), 403, 'PLATFORM_FORBIDDEN')
        PlatformRoleGrant.objects.filter(pk=self.grant.pk).update(is_active=False)
        self.assertEqual(self.platform.post(url + '/approve', approval, format='json').status_code, 401)
        self.assertFalse(StoreH5CustomizationEvent.objects.exists())

    def test_offline_project_cash_is_independent_but_original_proof_is_unique(self):
        annual_url, annual_cash = self.annual(self.first)
        url = self.create(self.first)
        verified = self.approve(url)
        self.assertEqual((verified['kind'], verified['actor_id']), ('APPROVED', str(self.reviewer.pk)))
        first = self.cash('qa-project-cash-part', 7_000, 'QA-Clearing:Project-Original-Part')
        no_proof = {**first, 'evidence_ref': ''}
        self.assertEqual(self.platform.post(url + '/receipts', no_proof, format='json').status_code, 400)
        reused_annual = {**annual_cash, 'client_request_id': 'qa-copy-annual'}
        self.error(self.platform.post(url + '/receipts', reused_annual, format='json'), 409, 'H5_PAYMENT_EVIDENCE_CONFLICT')
        part = self.ok(self.platform.post(url + '/receipts', first, format='json'), 201)
        self.assertEqual(self.ok(self.platform.post(url + '/receipts', first, format='json')), part)
        self.assertEqual(part['result']['receipt']['evidence_ref'], first['evidence_ref'])
        self.assertEqual(part['result']['amount_received_fen'], 7_000)
        overpaid = self.cash('qa-project-cash-over', 17_001, 'qa-clearing:project-over')
        self.error(self.platform.post(url + '/receipts', overpaid, format='json'), 409, 'H5_CONTRACT_AMOUNT_EXCEEDED')
        final = self.cash('qa-project-cash-final', 17_000, 'qa-clearing:project-remainder')
        self.ok(self.platform.post(url + '/receipts', final, format='json'), 201)
        alternate = self.ok(self.platform.post(url + '/receipts', {**first, 'client_request_id': 'qa-project-alias'}, format='json'))
        self.assertEqual(alternate['result'], part['result'])
        self.assertEqual(self.request_receipt(self.first, 'qa-project-alias'), alternate)
        reused_project = {**first, 'client_request_id': 'qa-copy-project'}
        self.error(self.platform.post(annual_url + '/receipts', reused_project, format='json'), 409, 'H5_PAYMENT_EVIDENCE_CONFLICT')
        state = self.ok(self.platform.get(url))
        self.assertEqual((state['project']['amount_received_fen'], state['project']['amount_remaining_fen']), (24_000, 0))
        self.assertEqual(len(state['receipts']), 2)
        self.assertEqual(StoreH5PaymentReceipt.objects.filter(project__isnull=False, contract__isnull=True).count(), 2)
        self.assertEqual(StoreH5PaymentReceipt.objects.filter(project__isnull=True, contract__isnull=False).count(), 1)
        self.assertIsNone(state['current_publication'])

    def test_annual_entitlement_and_standard_brand_cannot_supply_project_acceptance(self):
        _, annual_cash = self.annual(self.first)
        brand = {'display_name': '声浪客户中心', 'primary_color': '#325FA9', 'welcome': '欢迎预约本店服务',
                 'support_label': '本店客服', 'density': 'compact'}
        publication = self.ok(self.platform.post(self.path(self.first) + '/branding', {
            'client_request_id': 'qa-standard-brand', 'expected_version': '0', 'branding': brand,
        }, format='json'))
        self.assertTrue(publication['h5']['can_customize'])
        url = self.create(self.first)
        release = self.release_payload(1, str(uuid4()))
        self.error(self.platform.post(url + '/publish', release, format='json'), 409, 'H5_CUSTOMIZATION_APPROVAL_REQUIRED')
        self.approve(url)
        delivery = self.deliver(url, 1)
        self.error(self.platform.post(url + '/publish', release, format='json'), 409, 'H5_CUSTOMIZATION_ACCEPTANCE_REQUIRED')
        acceptance = self.acceptance_payload(delivery)
        altered = {**acceptance, 'artifact_sha256': 'a' * 64}
        self.error(self.platform.post(url + '/accept', altered, format='json'), 409, 'H5_CUSTOMIZATION_DELIVERY_MISMATCH')
        fake_acceptance = {**acceptance, 'evidence_ref': annual_cash['evidence_ref'],
                           'evidence_sha256': annual_cash['evidence_sha256']}
        self.error(self.platform.post(url + '/accept', fake_acceptance, format='json'), 409, 'H5_CUSTOMIZATION_EVIDENCE_CONFLICT')

        other = self.create(self.second)
        self.approve(other, ref='qa-contract:other-project-signed')
        other_delivery = self.deliver(other, 1)
        other_accept = self.accept(other, other_delivery, ref='qa-acceptance:other-project-v1')
        wrong = self.release_payload(1, other_accept['id'])
        self.error(self.platform.post(url + '/publish', wrong, format='json'), 409, 'H5_CUSTOMIZATION_ACCEPTANCE_REQUIRED')
        self.assertEqual(self.request_receipt(self.first, release['client_request_id'])['status'], 'NOT_FOUND')
        self.assertIsNone(self.ok(self.platform.get(url))['current_publication'])
        current = self.ok(APIClient(HTTP_HOST='sl.esports.club').get('/api/stores/current/'))
        self.assertEqual(current['boss_h5']['branding'], brand)
        self.assertFalse(StoreH5CustomizationEvent.objects.filter(kind='PUBLISHED').exists())

    def test_new_version_updates_publication_only_after_exact_acceptance(self):
        self.annual(self.first)
        url = self.create(self.first)
        self.approve(url)
        paid = self.cash('qa-release-project-payment', 24_000, 'qa-clearing:project-release')
        self.ok(self.platform.post(url + '/receipts', paid, format='json'), 201)
        accepted = self.accept(url, self.deliver(url, 1))
        first = self.release_payload(1, accepted['id'])
        v1 = self.ok(self.platform.post(url + '/publish', first, format='json'), 201)
        self.assertEqual(v1['result']['event']['basis_id'], accepted['id'])
        self.assertEqual(v1['result']['event']['artifact_sha256'], self.delivery_payload(1)['artifact_sha256'])
        newer = self.deliver(url, 2)
        second = self.release_payload(2, accepted['id'], expected=1)
        self.error(self.platform.post(url + '/publish', second, format='json'), 409, 'H5_CUSTOMIZATION_ACCEPTANCE_REQUIRED')
        self.assertEqual(self.ok(self.platform.get(url))['current_publication'], v1['result']['event'])
        accepted_v2 = self.accept(url, newer)
        second['acceptance_id'] = accepted_v2['id']
        outdated = {**second, 'expected_published_version': 0}
        self.error(self.platform.post(url + '/publish', outdated, format='json'), 409, 'H5_CUSTOMIZATION_VERSION_CONFLICT')
        with patch('django.utils.timezone.now', return_value=self.end):
            self.error(self.platform.post(url + '/publish', second, format='json'), 403, 'H5_CUSTOMIZATION_NOT_ALLOWED')
            self.assertEqual(self.ok(self.platform.get(url))['current_publication'], v1['result']['event'])

        create_audit = PlatformAuditEvent.objects.create

        def fail_publication_audit(**kwargs):
            if kwargs['action'] == 'h5_contract.customization_published':
                raise DatabaseError('synthetic publication audit outage')
            return create_audit(**kwargs)

        with patch.object(PlatformAuditEvent.objects, 'create', side_effect=fail_publication_audit):
            self.error(self.platform.post(url + '/publish', second, format='json'), 503, 'H5_CONTRACT_UNAVAILABLE')
        self.assertEqual(self.request_receipt(self.first, second['client_request_id'])['status'], 'NOT_FOUND')
        self.assertEqual(self.ok(self.platform.get(url))['current_publication'], v1['result']['event'])
        v2 = self.ok(self.platform.post(url + '/publish', second, format='json'), 201)
        self.assertEqual(self.ok(self.platform.post(url + '/publish', first, format='json')), v1)
        self.assertEqual(self.request_receipt(self.first, first['client_request_id']), v1)
        self.assertEqual(self.request_receipt(self.first, second['client_request_id']), v2)
        wrong_url = url.replace('/shenglang/', '/xinan/')
        self.error(self.platform.post(wrong_url + '/publish', first, format='json'),
                   404, 'H5_CUSTOMIZATION_NOT_FOUND')
        self.assertEqual(self.request_receipt(self.second, first['client_request_id'])['status'], 'NOT_FOUND')
        state = self.ok(self.platform.get(url))
        self.assertEqual(state['project']['amount_received_fen'], 24_000)
        self.assertEqual(state['current_publication'], v2['result']['event'])
        self.assertCountEqual([row for row in state['events'] if row['kind'] == 'PUBLISHED'],
                              [v1['result']['event'], v2['result']['event']])
        self.assertEqual(PlatformAuditEvent.objects.filter(action='h5_contract.customization_published').count(), 2)


@skipUnless(
    connection.vendor == 'mysql' and settings.ISOLATED_CONTROL_PLANE
    and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
    'Requires a disposable MySQL control database and two store databases',
)
@override_settings(**H5_API_SETTINGS)
class H5CustomizationReceiptConcurrencyTests(H5CustomizationFixtures, TransactionTestCase):
    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        super().setUp()

    def test_concurrent_same_original_proof_creates_one_receipt(self):
        url = self.create(self.first)
        self.approve(url)
        other_url = self.create(self.second)
        self.approve(other_url, ref='qa-contract:other-project-signed')
        left = self.cash('qa-project-race-a', 7_000, 'qa-clearing:project-race')
        right = {**left, 'client_request_id': 'qa-project-race-b'}
        client_defaults = self.platform.defaults.copy()

        def verify(body):
            try:
                return APIClient(**client_defaults).post(url + '/receipts', body, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic(using='default'):
                StoreRegistryLock.objects.select_for_update().get(pk=1)
                pending = [pool.submit(verify, body) for body in (left, right)]
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    waiting = mysql_locking_sessions(connection, StoreRegistryLock._meta.db_table, row_id=1)
                    if len(waiting) == 2:
                        break
                    sleep(0.04)
                else:
                    self.fail('Both receipt requests must reach the held control-database row lock')
            responses = [future.result(timeout=30) for future in pending]

        self.assertCountEqual([response.status_code for response in responses], [201, 200],
                              [response.data for response in responses])
        created, recovered = sorted(responses, key=lambda response: response.status_code, reverse=True)
        original = self.ok(created, 201)
        replay = self.ok(recovered)
        self.assertEqual(replay['result'], original['result'])
        receipt = original['result']['receipt']
        self.assertEqual(receipt['client_request_id'], original['client_request_id'])
        for body, response in zip((left, right), responses, strict=True):
            self.assertEqual(self.request_receipt(self.first, body['client_request_id']), response.data['data'])

        self.error(self.platform.post(other_url + '/receipts', left, format='json'),
                   409, 'H5_PAYMENT_EVIDENCE_CONFLICT')
        self.assertEqual(self.request_receipt(self.second, left['client_request_id'])['status'], 'NOT_FOUND')
        other = self.ok(self.platform.get(other_url))
        self.assertEqual(other['receipts'], [])
        self.assertEqual(other['project']['amount_received_fen'], 0)
        state = self.ok(self.platform.get(url))
        self.assertEqual(state['receipts'], [receipt])
        self.assertEqual(state['project']['amount_received_fen'], 7_000)
        audits = PlatformAuditEvent.objects.filter(action='h5_contract.customization_payment_verified')
        self.assertEqual(list(audits.values_list('target_store_slug', 'target_id')), [(self.first.slug, receipt['id'])])
