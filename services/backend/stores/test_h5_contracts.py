"""Annual H5 contract acceptance through the platform and existing order APIs."""

import hashlib
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, InterfaceError, OperationalError, connections
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointFundingLot
from orders.models import Order
from orders.tests.factories import make_provider, make_service, make_user
from wallet.models import IdempotencyKey, Transaction
from wallet.services import get_wallet

from .context import store_context
from .h5_contracts import entitlement_for_store
from .license_status import status_for_store
from .models import (
    PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store, StoreH5Authorization, StoreH5Contract,
    StoreH5ContractRequest, StoreH5PaymentReceipt, StoreLicenseCode, StoreLicenseContract,
)
from .platform_auth import issue_tokens


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
)
class H5AnnualContractTests(TestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        from engagement.models import ClubOperationConfig
        ClubOperationConfig.objects.get_or_create(pk=1)
        self.now = timezone.now()
        first_alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
        self.first, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '合成声浪', 'entity_prefix': 'SL', 'database_alias': first_alias,
            'status': Store.Status.ACTIVE, 'initialized_at': self.now,
        })
        self.second = Store.objects.create(slug='xinan', name='合成兴安', entity_prefix='XA',
            database_alias='store_b', status=Store.Status.ACTIVE, initialized_at=self.now)
        self.staff = PlatformAccount.objects.create(username='h5-contract-super', phone='13800008301', is_phone_verified=True)
        self.grant = PlatformRoleGrant.objects.create(account=self.staff, role='SUPER_ADMIN', scope_slug='*')
        self.platform = self.platform_client(self.staff)

    def platform_client(self, actor, host='admin.esports.club'):
        token = issue_tokens(actor, 'SMS', actor.phone)[0]
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def base(self, store):
        return f'/api/admin/platform/saas/modules/{store.slug}'

    def quote_body(self, **overrides):
        return {
            'client_request_id': 'qa-h5-quote', 'contract_number': 'QA-H5-001', 'contract_version': 1,
            'amount_due_fen': 10_000, 'starts_at': (self.now - timedelta(days=30)).isoformat(),
            'ends_at': (self.now + timedelta(days=335)).isoformat(), **overrides,
        }

    def quote(self, store, **overrides):
        response = self.platform.post(self.base(store) + '/h5-contracts', self.quote_body(**overrides), format='json')
        return self.data(response, 201)

    def contract_url(self, store, quote):
        return f"{self.base(store)}/h5-contracts/{quote['result']['contract']['id']}"

    def payment(self, key, amount, **overrides):
        return {
            'client_request_id': key, 'amount_fen': amount,
            'received_at': (self.now - timedelta(minutes=1)).isoformat(),
            'evidence_ref': f'qa-clearing:transfer-{key}',
            'evidence_sha256': hashlib.sha256(f'synthetic payment {key}'.encode()).hexdigest(), **overrides,
        }

    def data(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.data['code'], 0)
        return response.data['data']

    def entitlement(self, store):
        return self.data(self.platform.get(self.base(store) + '/h5-entitlement'))

    def read_request(self, store, key):
        return self.data(self.platform.get(self.base(store) + f'/receipts/{key}'))

    def valid_license(self, store):
        contract = StoreLicenseContract.objects.create(store=store, amount_due_fen=100_000,
            created_by=self.staff, updated_by=self.staff)
        starts = self.now - timedelta(days=1)
        StoreLicenseCode.objects.create(store=store, contract=contract, code_digest='a' * 64,
            tier='ULTRA', kind='INITIAL', starts_at=starts, ends_at=starts + timedelta(days=365),
            activated_at=starts, activated_by_id=1, created_by=self.staff)

    def test_list_reads_one_stores_contracts_without_business_writes(self):
        path = self.base(self.first) + '/h5-contracts'
        self.assertEqual(self.data(self.platform.get(path)), {'list': [], 'total': 0, 'page': 1, 'page_size': 10})
        first = self.quote(self.first)
        second = self.quote(self.second)
        renewal = self.quote(self.first, client_request_id='qa-renewal', contract_version=2,
            starts_at=(self.now + timedelta(days=335)).isoformat(),
            ends_at=(self.now + timedelta(days=700)).isoformat())
        first_url = self.contract_url(self.first, first)
        self.data(self.platform.post(first_url + '/receipts', self.payment('qa-part', 3_000), format='json'), 201)
        partial_list = self.data(self.platform.get(path))
        partial = next(row for row in partial_list['list'] if row['id'] == first['result']['contract']['id'])
        self.assertEqual((partial['amount_received_fen'], partial['amount_remaining_fen'], partial['status']),
                         (3_000, 7_000, 'NOT_PURCHASED'))
        self.data(self.platform.post(first_url + '/receipts', self.payment('qa-balance', 7_000), format='json'), 201)
        self.data(self.platform.post(self.contract_url(self.first, renewal) + '/receipts',
                                    self.payment('qa-renewal-full', 10_000), format='json'), 201)
        first_detail = self.data(self.platform.get(first_url))
        self.assertCountEqual([row['amount_fen'] for row in first_detail['receipts']], [3_000, 7_000])
        self.assertEqual(first_detail['contract']['amount_received_fen'], 10_000)

        with ExitStack() as checks:
            queries = checks.enter_context(CaptureQueriesContext(connections['default']))
            for alias in self.databases - {'default'}:
                checks.enter_context(self.assertNumQueries(0, using=alias))
            page = self.data(self.platform.get(path, {'page_size': 1}))
            next_page = self.data(self.platform.get(path, {'page_size': 1, 'page': 2}))
            other = self.data(self.platform.get(self.base(self.second) + '/h5-contracts'))
            missing = self.platform.get('/api/admin/platform/saas/modules/qa-missing/h5-contracts')
            boundary = self.now + timedelta(days=335)
            for instant, statuses in ((boundary - timedelta(microseconds=1), ['SCHEDULED', 'ACTIVE']),
                                      (boundary, ['ACTIVE', 'EXPIRED'])):
                with patch('stores.platform_h5_contracts.timezone.now', return_value=instant):
                    rows = self.data(self.platform.get(path))['list']
                self.assertEqual([(row['id'], row['status'], row['amount_received_fen']) for row in rows],
                                 [(renewal['result']['contract']['id'], statuses[0], 10_000),
                                  (first_detail['contract']['id'], statuses[1], 10_000)])
        self.assertTrue(all(query['sql'].lstrip().upper().startswith(('SELECT', 'SAVEPOINT', 'RELEASE SAVEPOINT'))
                            for query in queries), queries.captured_queries)
        self.assertEqual(page, {'list': [{**renewal['result']['contract'], 'amount_received_fen': 10_000,
            'amount_remaining_fen': 0, 'status': 'SCHEDULED'}], 'total': 2, 'page': 1, 'page_size': 1})
        self.assertEqual(next_page['list'], [{**first_detail['contract'], 'status': 'ACTIVE'}])
        self.assertEqual(other['list'], [{**second['result']['contract'], 'status': 'NOT_PURCHASED'}])
        self.assertEqual((missing.status_code, missing.data['errorCode']), (404, 'STORE_NOT_FOUND'))
        PlatformRoleGrant.objects.filter(pk=self.grant.pk).update(is_active=False)
        self.assertEqual(self.platform.get(path).status_code, 401)

    def test_list_discards_loaded_amounts_after_platform_authority_changes(self):
        from .h5_contracts import contract_summary

        quote = self.quote(self.first)
        path = self.base(self.first) + '/h5-contracts'
        url = self.contract_url(self.first, quote)
        self.data(self.platform.post(url + '/receipts', self.payment('qa-list-changed', 3_000), format='json'), 201)
        PlatformRoleGrant.objects.create(account=self.staff, role='FINANCE', scope_slug=self.first.slug)
        original_page = self.data(self.platform.get(path))

        def revoke_management():
            PlatformRoleGrant.objects.filter(pk=self.grant.pk).update(is_active=False)

        def invalidate_session():
            PlatformAccount.objects.filter(pk=self.staff.pk).update(phone='13800008309')

        for change, status, code in ((revoke_management, 403, 'PLATFORM_FORBIDDEN'),
                                     (invalidate_session, 401, 'PLATFORM_AUTHORITY_CHANGED')):
            with self.subTest(change=change.__name__), ExitStack() as checks:
                PlatformRoleGrant.objects.filter(pk=self.grant.pk).update(is_active=True)
                for alias in self.databases - {'default'}:
                    checks.enter_context(self.assertNumQueries(0, using=alias))

                def summarize_then_change(row, now):
                    summary = contract_summary(row, now)
                    self.assertEqual(summary, original_page['list'][0])
                    change()
                    return summary

                with patch('stores.h5_contracts.contract_summary', side_effect=summarize_then_change) as summary:
                    response = self.platform.get(path)
                summary.assert_called_once()
                self.assertEqual((response.status_code, response.data.get('errorCode')), (status, code))
                self.assertNotIn('data', response.data)
                self.assertEqual(response['Cache-Control'], 'no-store')

        self.staff.refresh_from_db()
        self.assertEqual(self.data(self.platform_client(self.staff).get(path)), original_page)

    def test_list_checks_original_token_expiration_after_loading_amounts(self):
        from rest_framework_simplejwt.tokens import AccessToken
        from rest_framework_simplejwt.utils import datetime_from_epoch

        from .h5_contracts import contract_summary

        quote = self.quote(self.first)
        path = self.base(self.first) + '/h5-contracts'
        url = self.contract_url(self.first, quote)
        self.data(self.platform.post(url + '/receipts', self.payment('qa-list-expiry', 3_000), format='json'), 201)
        original_page = self.data(self.platform.get(path))
        token = AccessToken(self.platform.defaults['HTTP_AUTHORIZATION'].removeprefix('Bearer '))
        expires_at = datetime_from_epoch(token['exp'])
        self.assertLess(token.current_time, expires_at)

        for delivered_at, status in ((expires_at - timedelta(microseconds=1), 200), (expires_at, 401)):
            with self.subTest(delivered_at=delivered_at), ExitStack() as checks:
                for alias in self.databases - {'default'}:
                    checks.enter_context(self.assertNumQueries(0, using=alias))
                response_clock = checks.enter_context(patch('rest_framework_simplejwt.utils.aware_utcnow'))
                response_clock.return_value = token.current_time

                def summarize_then_advance(row, now):
                    summary = contract_summary(row, now)
                    self.assertEqual(summary['amount_received_fen'], 3_000)
                    response_clock.return_value = delivered_at
                    return summary

                with patch('stores.h5_contracts.contract_summary', side_effect=summarize_then_advance) as summary:
                    response = self.platform.get(path)
                summary.assert_called_once()
                self.assertEqual(response.status_code, status, response.data)
                self.assertEqual(response['Cache-Control'], 'no-store')
                if status == 200:
                    self.assertEqual(self.data(response), original_page)
                else:
                    self.assertEqual(response.data['errorCode'], 'PLATFORM_AUTHORITY_CHANGED')
                    self.assertNotIn('data', response.data)
                    self.assertNotIn('total', response.data)

    def test_list_returns_unavailable_if_read_or_final_authority_query_fails(self):
        from .h5_contracts import contract_summary

        quote = self.quote(self.first)
        path = self.base(self.first) + '/h5-contracts'
        url = self.contract_url(self.first, quote)
        self.data(self.platform.post(url + '/receipts', self.payment('qa-list-outage', 3_000), format='json'), 201)
        control = connections['default']
        for target in (StoreH5Contract, PlatformAccount, PlatformRoleGrant):
            for error in (OperationalError, InterfaceError):
                with self.subTest(model=target.__name__, error=error.__name__), ExitStack() as checks:
                    loaded, failures = [], []
                    for alias in self.databases - {'default'}:
                        checks.enter_context(self.assertNumQueries(0, using=alias))

                    def track_summary(row, now):
                        summary = contract_summary(row, now)
                        loaded.append(summary['amount_received_fen'])
                        return summary

                    def fail_control_query(execute, sql, params, many, context):
                        if (target._meta.db_table in sql and (target == StoreH5Contract or loaded)
                                and (target != PlatformRoleGrant or 'SUPER_ADMIN' in (params or ()))):
                            failures.append(True)
                            raise error('isolated control database unavailable')
                        return execute(sql, params, many, context)

                    with (patch('stores.h5_contracts.contract_summary', side_effect=track_summary),
                          control.execute_wrapper(fail_control_query)):
                        response = self.platform.get(path)
                    self.assertEqual((response.status_code, response.data.get('errorCode')),
                                     (503, 'H5_CONTRACT_UNAVAILABLE'))
                    self.assertEqual(failures, [True])
                    self.assertEqual(loaded, [] if target == StoreH5Contract else [3_000])
                    self.assertNotIn('data', response.data)
                    self.assertNotIn('total', response.data)
                    self.assertEqual(response['Cache-Control'], 'no-store')

        self.assertEqual(self.data(self.platform.get(path))['list'][0]['amount_received_fen'], 3_000)

    def test_only_confirmed_total_can_issue_authorization(self):
        self.valid_license(self.first)
        self.assertEqual(status_for_store(self.first)['tier'], 'ULTRA')
        quote = self.quote(self.first)
        url = self.contract_url(self.first, quote)
        self.assertIsNone(quote['result']['authorization'])
        self.assertEqual(self.entitlement(self.first), {
            'status': 'NOT_PURCHASED', 'can_create_order': False, 'can_customize': False,
        })
        missing = self.payment('qa-no-evidence', 10_000, evidence_ref='')
        rejected = self.platform.post(url + '/receipts', missing, format='json')
        self.assertEqual(rejected.status_code, 400, rejected.content)
        self.assertEqual(self.read_request(self.first, missing['client_request_id'])['status'], 'NOT_FOUND')
        self.assertFalse(StoreH5PaymentReceipt.objects.exists())
        self.assertFalse(StoreH5Authorization.objects.exists())

        for key, amount, total in (('qa-part-1', 3_000, 3_000), ('qa-part-2', 2_000, 5_000)):
            result = self.data(self.platform.post(url + '/receipts', self.payment(key, amount), format='json'), 201)['result']
            self.assertEqual(result['contract']['amount_received_fen'], total)
            self.assertIsNone(result['authorization'])
            self.assertFalse(self.entitlement(self.first)['can_create_order'])
        overpaid = self.platform.post(url + '/receipts', self.payment('qa-overpay', 5_001), format='json')
        self.assertEqual((overpaid.status_code, overpaid.data['errorCode']), (409, 'H5_CONTRACT_AMOUNT_EXCEEDED'))
        self.assertEqual(StoreH5PaymentReceipt.objects.count(), 2)
        self.assertFalse(StoreH5Authorization.objects.exists())

        result = self.data(self.platform.post(url + '/receipts', self.payment('qa-final', 5_000), format='json'), 201)['result']
        self.assertEqual(result['contract']['amount_received_fen'], 10_000)
        self.assertEqual(result['authorization']['final_payment_id'], result['receipt']['id'])
        self.assertEqual(result['receipt']['verified_by_id'], str(self.staff.pk))
        self.assertEqual(result['authorization']['issued_at'], result['receipt']['verified_at'])
        detail = self.data(self.platform.get(url))
        self.assertCountEqual([row['amount_fen'] for row in detail['receipts']], [3_000, 2_000, 5_000])
        self.assertEqual(detail['authorization'], result['authorization'])
        audit = PlatformAuditEvent.objects.get(action='h5_contract.authorized', target_store_slug=self.first.slug)
        self.assertEqual((audit.account_id, audit.target_id, audit.detail['amount_received_fen']),
                         (self.staff.pk, result['authorization']['id'], 10_000))
        self.assertTrue(self.entitlement(self.first)['can_create_order'])

    def test_platform_authority_store_scope_and_control_only_schema(self):
        finance = PlatformAccount.objects.create(username='h5-contract-finance', phone='13800008302', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug='*')
        quotes = self.base(self.first) + '/h5-contracts'
        self.assertEqual(self.platform_client(finance).post(quotes, self.quote_body(), format='json').status_code, 403)
        self.assertEqual(self.platform_client(finance).get(quotes).status_code, 403)
        self.assertEqual(self.platform_client(self.staff, host='sl.esports.club').post(
            quotes, self.quote_body(), format='json').status_code, 403)
        self.assertEqual(self.platform_client(self.staff, host='sl.esports.club').get(quotes).status_code, 403)
        self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').post(quotes, self.quote_body(), format='json').status_code, 401)
        self.assertFalse(StoreH5Contract.objects.exists())

        first, second = self.quote(self.first), self.quote(self.second)
        first_url, second_url = self.contract_url(self.first, first), self.contract_url(self.second, second)
        wrong_url = self.contract_url(self.second, first)
        body = self.payment('qa-first-only', 10_000, evidence_ref='QA-Clearing:Transfer-QA-FIRST-ONLY')
        self.assertEqual(self.platform.get(wrong_url).status_code, 404)
        self.assertEqual(self.platform.post(wrong_url + '/receipts', body, format='json').status_code, 404)
        verified = self.data(self.platform.post(first_url + '/receipts', body, format='json'), 201)
        self.assertEqual(verified['result']['receipt']['evidence_ref'], body['evidence_ref'])
        cross = self.platform.post(second_url + '/receipts', body, format='json')
        self.assertEqual((cross.status_code, cross.data['errorCode']), (409, 'H5_PAYMENT_EVIDENCE_CONFLICT'))
        alias = self.platform.post(second_url + '/receipts', {**body, 'evidence_ref': 'other:transfer-same'}, format='json')
        self.assertEqual(alias.status_code, 409)
        recased = self.payment('qa-same-ref', 10_000, evidence_ref=body['evidence_ref'].lower())
        self.assertEqual(self.platform.post(second_url + '/receipts', recased, format='json').status_code, 409)
        self.assertEqual(self.read_request(self.second, body['client_request_id'])['status'], 'NOT_FOUND')
        self.assertFalse(self.entitlement(self.second)['can_create_order'])
        self.assertEqual(StoreH5PaymentReceipt.objects.count(), 1)

        tables = {model._meta.db_table for model in (
            StoreH5Contract, StoreH5PaymentReceipt, StoreH5Authorization, StoreH5ContractRequest,
        )}
        self.assertTrue(tables <= set(connections['default'].introspection.table_names()))
        for alias in self.databases - {'default'}:
            self.assertFalse(tables & set(connections[alias].introspection.table_names()))
        PlatformRoleGrant.objects.filter(pk=self.grant.pk).update(is_active=False)
        self.assertEqual(self.platform.post(first_url + '/receipts', body, format='json').status_code, 401)
        self.assertEqual(self.platform.get(first_url).status_code, 401)

    def test_request_replay_and_original_payment_alias_preserve_results(self):
        quote = self.quote(self.first)
        url = self.contract_url(self.first, quote)
        pay = url + '/receipts'
        part = self.payment('qa-original-part', 2_000)
        final = self.payment('qa-original-full', 8_000)
        first = self.data(self.platform.post(pay, part, format='json'), 201)
        applied = self.data(self.platform.post(pay, final, format='json'), 201)
        self.assertEqual(self.data(self.platform.post(self.base(self.first) + '/h5-contracts',
            self.quote_body(), format='json')), quote)
        self.assertEqual(self.data(self.platform.post(pay, part, format='json')), first)
        self.assertEqual(self.data(self.platform.post(pay, final, format='json')), applied)
        self.assertEqual(self.read_request(self.first, final['client_request_id']), applied)

        new_key = 'qa-recover-original-full'
        alias = self.data(self.platform.post(pay, {**final, 'client_request_id': new_key}, format='json'))
        self.assertEqual(alias, {**applied, 'client_request_id': new_key})
        self.assertEqual(self.read_request(self.first, new_key), alias)
        for key in (new_key, final['client_request_id'], self.quote_body()['client_request_id']):
            changed = self.platform.post(pay, {**final, 'client_request_id': key, 'amount_fen': 7_000}, format='json')
            self.assertEqual((changed.status_code, changed.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        self.assertEqual(StoreH5Contract.objects.count(), 1)
        self.assertEqual(StoreH5PaymentReceipt.objects.count(), 2)
        self.assertEqual(StoreH5Authorization.objects.count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(action__startswith='h5_contract.').count(), 4)

    def test_authorization_and_receipts_roll_back_together_on_failed_audit(self):
        url = self.contract_url(self.first, self.quote(self.first)) + '/receipts'
        body = self.payment('qa-audit-retry', 10_000)
        create_audit = PlatformAuditEvent.objects.create

        def fail_issuance_audit(**kwargs):
            if kwargs['action'] == 'h5_contract.authorized':
                raise DatabaseError('synthetic authorization audit outage')
            return create_audit(**kwargs)

        with patch.object(PlatformAuditEvent.objects, 'create', side_effect=fail_issuance_audit):
            unavailable = self.platform.post(url, body, format='json')
        self.assertEqual(unavailable.status_code, 503, unavailable.content)
        self.assertEqual(self.read_request(self.first, body['client_request_id'])['status'], 'NOT_FOUND')
        self.assertFalse(StoreH5PaymentReceipt.objects.exists())
        self.assertFalse(StoreH5Authorization.objects.exists())
        self.assertFalse(PlatformAuditEvent.objects.filter(action='h5_contract.payment_verified').exists())
        self.assertFalse(self.entitlement(self.first)['can_create_order'])
        retry = self.data(self.platform.post(url, body, format='json'), 201)
        self.assertIsNotNone(retry['result']['authorization'])

    def test_scheduled_start_and_adjacent_terms_use_signed_dates(self):
        starts = self.now + timedelta(days=1)
        ends = starts + timedelta(days=365)
        quote = self.quote(self.first, starts_at=starts.isoformat(), ends_at=ends.isoformat())
        url = self.contract_url(self.first, quote) + '/receipts'
        self.data(self.platform.post(url, self.payment('qa-scheduled', 10_000), format='json'), 201)
        self.assertEqual(self.entitlement(self.first)['status'], 'SCHEDULED')
        self.assertFalse(entitlement_for_store(self.first, now=starts - timedelta(microseconds=1))['can_create_order'])
        self.assertTrue(entitlement_for_store(self.first, now=starts)['can_create_order'])
        self.assertEqual(entitlement_for_store(self.first, now=ends)['status'], 'EXPIRED')
        overlap = self.platform.post(self.base(self.first) + '/h5-contracts', self.quote_body(
            client_request_id='qa-overlap', contract_number='QA-H5-002'), format='json')
        self.assertEqual((overlap.status_code, overlap.data['errorCode']), (409, 'H5_CONTRACT_TERM_CONFLICT'))
        next_term = self.quote(self.first, client_request_id='qa-renewal-quote', contract_number='QA-H5-002',
                               starts_at=ends.isoformat(), ends_at=(ends + timedelta(days=365)).isoformat())
        self.data(self.platform.post(self.contract_url(self.first, next_term) + '/receipts',
            self.payment('qa-renewal-payment', 10_000), format='json'), 201)
        self.assertEqual(entitlement_for_store(self.first, now=ends - timedelta(microseconds=1))['ends_at'], ends.isoformat())
        self.assertEqual(entitlement_for_store(self.first, now=ends)['starts_at'], ends.isoformat())

    def test_expired_h5_leaves_real_paid_order_and_original_request_readable(self):
        self.valid_license(self.second)
        end = self.now + timedelta(minutes=3)
        quote = self.quote(self.second, starts_at=(end - timedelta(days=365)).isoformat(), ends_at=end.isoformat())
        url = self.contract_url(self.second, quote) + '/receipts'
        self.data(self.platform.post(url, self.payment('qa-term-payment', 10_000), format='json'), 201)
        self.assertTrue(self.entitlement(self.second)['can_create_order'])
        with store_context(self.second):
            buyer = make_user(username='qa-contract-order-boss')
            account = get_or_create_account_for_legacy_user(buyer)
            wallet = get_wallet(account=account, user=buyer)
            wallet.balance = 3_000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=account, kind='PREPAID', source_key='qa-contract-order-funds', remaining=3_000)
            player = make_provider(deposit_mode='CASH', deposit_paid=40_000)
            provider = get_or_create_account_for_legacy_user(player)
            profile = player.escort_profile
            profile.account = provider
            profile.save(update_fields=['account'])
            service = make_service(name='合成场次', price=1_000)
            token = issue_account_tokens(account)[0]

        boss = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        self.assertEqual(boss.get(url, HTTP_HOST='admin.esports.club').status_code, 401)
        order_request = {'client_request_id': 'qa-paid-order-before-h5-expiry', 'service_id': service.pk,
                         'provider_id': provider.pk, 'expected_amount': 1_000, 'coin_units_per_coin': 10}
        create_path = '/api/orders/create/'
        order = self.data(boss.post(create_path, order_request, format='json'))
        self.assertEqual(order['payment_status'], 'PAID')

        with patch('django.utils.timezone.now', return_value=end):
            self.assertEqual(status_for_store(self.second)['tier'], 'ULTRA')
            self.assertEqual(self.entitlement(self.second), {
                'status': 'EXPIRED', 'starts_at': (end - timedelta(days=365)).isoformat(), 'ends_at': end.isoformat(),
                'can_create_order': False, 'can_customize': False,
            })
            self.assertEqual(self.read_request(self.second, 'qa-term-payment')['status'], 'APPLIED')
            with patch.object(StoreH5Contract.objects, 'filter', side_effect=DatabaseError('synthetic H5 read outage')):
                unavailable = self.platform.get(self.base(self.second) + '/h5-entitlement')
                self.assertEqual((unavailable.status_code, unavailable.data['errorCode']), (503, 'H5_ENTITLEMENT_UNAVAILABLE'))
                detail = self.data(boss.get(f"/api/orders/orders/{order['id']}/"))
                self.assertEqual((detail['id'], detail['payment_status']), (order['id'], 'PAID'))
                resolved = self.data(boss.post(create_path + 'resolve/', {
                    'client_request_id': order_request['client_request_id'], 'payload': order_request,
                }, format='json'))
                self.assertEqual(resolved['status'], 'COMMITTED')
                self.assertEqual(resolved['fundResult']['data']['id'], order['id'])

        with store_context(self.second):
            self.assertEqual(Order.objects.filter(customer_account=account).count(), 1)
            self.assertEqual(IdempotencyKey.objects.filter(account=account, scope='order.create').count(), 1)
            self.assertEqual(list(Transaction.objects.filter(wallet=wallet, tx_type='PAY')
                .values_list('amount', 'balance_before', 'balance_after')), [(-1_000, 3_000, 2_000)])
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 2_000)
