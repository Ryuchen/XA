import calendar
from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.db import DatabaseError, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from console.dictionary_models import BusinessDictionaryItem
from console.payroll_calculation import fingerprint
from console.payroll_models import OperatingCost, PayrollRun
from engagement.models import OrderFundingAllocation
from orders.models import Order, PlatformServiceFeeAccrual
from orders.tests import test_provider_aftersale_status as sale_fixture
from orders.tests.factories import make_order, make_user
from orders.tests import test_platform_service_fee as fee_fixture
from wallet.models import Transaction
from wallet.services import get_wallet
from .context import current_store, resolve_store, store_context
from .models import (PlatformAccount, PlatformAuditEvent, PlatformRoleGrant,
                     PlatformSalaryConfirmation, PlatformSalaryPlan, Store)
from .platform_auth import issue_tokens
from .tests_hosts import xinan_store


@override_settings(PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class PlatformSalaryTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    reset_sequences = True

    def make_actor(self, username, role, scope='*'):
        actor = PlatformAccount(username=username, phone='13800001111', is_phone_verified=True)
        actor.set_password('Synthetic-Password-2026!')
        actor.save()
        PlatformRoleGrant.objects.create(account=actor, role=role, scope_slug=scope)
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return actor, APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def setUp(self):
        self.first, self.second = resolve_store(), xinan_store()
        self.owner, self.admin = self.make_actor('pay-owner', 'SUPER_ADMIN')
        self.finance, self.client = self.make_actor('pay-finance', 'FINANCE')
        self.scoped, self.scoped_client = self.make_actor('pay-scoped', 'FINANCE', 'xinan')
        self.month = '2026-11'

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                       REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                       CELERY_TASK_ALWAYS_EAGER=False)
    def test_fee_and_operating_scans_stop_on_finance_revocation_after_cross_month_refund(self):
        from django.utils import timezone

        from console.payroll_calculation import operating_roi
        from orders.platform_service_fee_period import fee_period
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests

        self.first.initialized_at = timezone.now()
        self.first.save(update_fields=['initialized_at'])
        flow = PlatformServiceFeeTests(
            methodName='test_late_legacy_refund_with_original_case_reverses_only_the_retained_fee',
        )
        self.addCleanup(flow.doCleanups)
        flow.store = self.first
        flow.client = APIClient(HTTP_HOST='sl.esports.club')
        with store_context(self.first):
            flow.setUp()
            fee, charge_month, refund_month = flow.exercise_late_legacy_refund(partial_only=True)
            refund = fee.order.refund_records.get()
            reversal = fee.reversals.get(order_refund=refund)
        platform_fees = '/api/admin/platform/service-fees'
        report_month = {'month': refund_month.strftime('%Y-%m')}
        global_grant = PlatformRoleGrant.objects.filter(account=self.finance, scope_slug='*')
        store_grant = PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=self.first.slug)

        cases = (
            (platform_fees, 'stores.platform_service_fee_ledger.fee_period', fee_period),
            ('/api/admin/platform/ledger', 'console.payroll_calculation.operating_roi', operating_roi),
            ('/api/admin/platform/ledger', 'stores.platform_service_fee_ledger.fee_period', fee_period),
        )
        for path, target, read_store in cases:
            with self.subTest(path=path, read=read_store.__name__):
                global_grant.update(is_active=True)
                scanned = []

                def read_then_revoke(*args):
                    scanned.append(current_store().slug)
                    result = read_store(*args)
                    if len(scanned) == 1:
                        global_grant.update(is_active=False)
                    return result

                with patch(target, side_effect=read_then_revoke):
                    response = self.client.get(path, report_month)
                self.assertEqual(response.status_code, 403, response.data)
                self.assertNotIn('data', response.data)
                self.assertEqual(scanned, [self.first.slug])

        for month, accrued, reversed_fee in ((charge_month, 1010, 0), (refund_month, 0, 400)):
            report = flow.ok(self.client.get(platform_fees, {'month': month.strftime('%Y-%m')}))
            self.assertEqual([row['slug'] for row in report['stores']], [self.first.slug])
            self.assertEqual((report['status'], report['accrued_coin_hundredths'],
                              report['reversed_coin_hundredths'], report['net_coin_hundredths']),
                             ('VERIFIED', accrued, reversed_fee, accrued - reversed_fee))

        PlatformRoleGrant.objects.create(account=self.finance, role='ORDER_VIEWER', scope_slug=self.second.slug)

        def revoke_last_fee_scope(month):
            self.assertEqual(current_store().slug, self.first.slug)
            result = fee_period(month)
            PlatformRoleGrant.objects.filter(pk=store_grant.pk).update(is_active=False)
            return result

        with patch('stores.platform_service_fee_ledger.fee_period', side_effect=revoke_last_fee_scope) as read:
            response = self.client.get(platform_fees, report_month)
        read.assert_called_once()
        self.assertEqual(response.status_code, 403, response.data)
        self.assertNotIn('data', response.data)

        with store_context(self.first):
            role = flow.staff.admin_membership.roles.get()
            role.permissions = [*role.permissions, 'roi:view']
            role.save(update_fields=['permissions'])
            flow.login(flow.staff)
            day = timezone.localdate(reversal.refunded_at).isoformat()
            data = flow.ok(flow.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
            self.assertEqual(data['operating']['platform_service_fee']['cost_fen'], -40)
            self.assertEqual(list(fee.order.refund_records.values_list('pk', 'customer_transaction_id')),
                             [(refund.pk, refund.customer_transaction_id)])
            self.assertEqual(list(fee.reversals.values_list('pk', 'refund_transaction_id', 'retained_fee_coin_hundredths')),
                             [(reversal.pk, refund.customer_transaction_id, 610)])

    def setup_store_roi(self, store, cost):
        with store_context(store):
            account = ClubAccount.objects.create_account(username='shop-operator', password='test-password', account_type='STAFF')
            category, _ = BusinessDictionaryItem.objects.get_or_create(type='COST_CATEGORY', code='AD_SPEND',
                                                                       defaults={'name': '投流'})
            for day in range(1, calendar.monthrange(2026, 11)[1] + 1):
                OperatingCost.objects.create(day=date(2026, 11, day), category=category,
                    amount_fen=cost if day == 1 else 0, created_by=account)
            snapshot = {'month': self.month, 'can_confirm': True,
                        'lines': [{'account': account.pk, 'total_fen': 0}], 'totals': {'total_fen': 0}}
            snapshot['fingerprint'] = fingerprint(snapshot)
            PayrollRun.objects.create(month=date(2026, 11, 1), fingerprint=snapshot['fingerprint'],
                                      snapshot=snapshot, confirmed_by=account)

    def test_control_read_failure_stops_platform_fee_and_operating_reads(self):
        from django.db import InterfaceError, OperationalError, connections

        from console.payroll_calculation import operating_roi
        from orders.platform_service_fee_period import fee_period
        from .platform_auth import PlatformAuthenticationUnavailable, account_for_token
        from .platform_permissions import platform_may

        self.client.raise_request_exception = False
        month = {'month': self.month}
        fee_path = '/api/admin/platform/service-fees'
        ledger_path = '/api/admin/platform/ledger'
        first = self.first.slug
        second = self.second.slug
        cases = (
            (fee_path, [('fee', first)]),
            (ledger_path, [('operating', first)]),
            (ledger_path, [('operating', first), ('operating', second), ('fee', first)]),
        )
        controls = (
            ('stores.platform_auth.account_for_token', account_for_token),
            ('stores.platform_permissions.platform_may', platform_may),
        )
        for path, prior in cases:
            for target, read_control in controls:
                for error in (OperationalError, InterfaceError):
                    with self.subTest(path=path, prior=prior, control=target, error=error.__name__):
                        reads, faults, later_store_sql = [], [], []

                        def read_fee(*args):
                            reads.append(('fee', current_store().slug))
                            return fee_period(*args)

                        def read_operating(*args):
                            reads.append(('operating', current_store().slug))
                            return operating_roi(*args)

                        def fail_control_once(*args, **kwargs):
                            if reads == prior and not faults:
                                faults.append(True)
                                raise error('isolated control read unavailable')
                            return read_control(*args, **kwargs)

                        def observe_other_store(execute, sql, params, many, context):
                            if faults:
                                later_store_sql.append(sql)
                            return execute(sql, params, many, context)

                        with (patch(target, side_effect=fail_control_once),
                              patch('stores.platform_service_fee_ledger.fee_period', side_effect=read_fee),
                              patch('console.payroll_calculation.operating_roi', side_effect=read_operating),
                              connections['store_b'].execute_wrapper(observe_other_store)):
                            response = self.client.get(path, month)
                        self.assertEqual(len(faults), 1)
                        self.assertEqual(response.status_code, 503, getattr(response, 'data', None))
                        self.assertEqual(response.data['msg'], PlatformAuthenticationUnavailable.default_detail)
                        self.assertNotIn('data', response.data)
                        self.assertEqual(reads, prior)
                        self.assertEqual(later_store_sql, [])

        def disconnected_store(*args):
            raise OperationalError('isolated store database unavailable')

        with connections['store_b'].execute_wrapper(disconnected_store):
            for path in (fee_path, ledger_path):
                response = self.client.get(path, month)
                self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
                report = response.data['data']
                fees = report['platform_service_fee'] if path == ledger_path else report
                self.assertEqual((fees['status'], fees['net_coin_hundredths']), ('REVIEW', None))
                self.assertEqual({row['slug']: row['status'] for row in fees['stores']},
                                 {first: 'VERIFIED', second: 'UNAVAILABLE'})
                if path == ledger_path:
                    row = next(row for row in report['stores'] if row['slug'] == second)
                    self.assertEqual((row['status'], row['operating']), ('UNAVAILABLE', None))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_control_read_failure_stops_pending_fee_evidence_reads(self):
        from django.db import InterfaceError, OperationalError

        from .platform_auth import PlatformAuthenticationUnavailable, account_for_token
        from .platform_salary import _fee_review_blocks_profit

        for store, cost, host in ((self.first, 100, 'sl.esports.club'), (self.second, 200, 'xa.esports.club')):
            self.setup_store_roi(store, cost)
            self.settle_wallet_order(store, host, with_fee=False)
        month = self.close_platform_salary()
        path = '/api/admin/platform/ledger'
        report = self.client.get(path, month).data['data']
        self.assertTrue(report['complete'])
        self.assertEqual([row['status'] for row in report['platform_service_fee']['stores']], ['REVIEW', 'REVIEW'])
        self.client.raise_request_exception = False
        for error in (OperationalError, InterfaceError):
            with self.subTest(error=error.__name__):
                evidence_reads, faults = [], []

                def read_context(store):
                    evidence_reads.append(store.slug)
                    return store_context(store)

                def fail_before_second_store(token):
                    if evidence_reads and not faults:
                        faults.append(True)
                        raise error('isolated control read unavailable')
                    return account_for_token(token)

                def read_evidence(*args):
                    with (patch('stores.platform_auth.account_for_token', side_effect=fail_before_second_store),
                          patch('stores.platform_salary.store_context', side_effect=read_context)):
                        return _fee_review_blocks_profit(*args)

                with patch('stores.platform_salary._fee_review_blocks_profit', side_effect=read_evidence) as read:
                    response = self.client.get(path, month)
                read.assert_called_once()
                self.assertEqual(len(faults), 1)
                self.assertEqual(response.status_code, 503, getattr(response, 'data', None))
                self.assertEqual(response.data['msg'], PlatformAuthenticationUnavailable.default_detail)
                self.assertNotIn('data', response.data)
                self.assertEqual(evidence_reads, [self.first.slug])

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_current_formal_fee_review_keeps_combined_profit_unknown(self):
        for store, cost in ((self.first, 100), (self.second, 200)):
            self.setup_store_roi(store, cost)
        key = self.close_platform_salary()

        ledger = '/api/admin/platform/ledger'
        earlier = timezone.make_aware(datetime(2026, 10, 31, 12))
        with store_context(self.first):
            buyer = make_user()
            account = get_or_create_account_for_legacy_user(buyer)
            wallet = get_wallet(account=account, user=buyer)
            order = make_order(buyer, customer_account=account, status='COMPLETED', payment_status='PAID',
                               settled_at=earlier, completed_at=earlier)
            debit = Transaction.objects.create(order=order, wallet=wallet, tx_type='PAY',
                                                amount=-order.amount, balance_before=order.amount, balance_after=0)
            Transaction.objects.filter(pk=debit.pk).update(created_at=earlier)
            fee = PlatformServiceFeeAccrual.objects.create(order=order, payment=debit, status='REVIEW',
                policy_version='synthetic-original', rate_bps=100, settled_at=earlier, review_reason='LICENSE_UNCONFIRMED')
        clean = self.client.get(ledger, key).data['data']
        self.assertTrue(clean['complete'], clean)
        self.assertEqual((clean['total_cost_fen'], clean['profit_fen']), (350, -350))

        with store_context(self.first):
            PlatformServiceFeeAccrual.objects.filter(pk=fee.pk).update(settled_at=earlier + timedelta(days=1))
        pending = self.client.get(ledger, key).data['data']
        self.assertEqual(pending['platform_service_fee']['status'], 'REVIEW')
        self.assertEqual([row['status'] for row in pending['stores']], ['OK', 'OK'])
        self.assertFalse(pending['complete'])
        self.assertIsNone(pending['total_cost_fen'])
        self.assertIsNone(pending['profit_fen'])
        self.assertIsNone(pending['roi'])

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_fee_off_legacy_store_keeps_profit_alongside_verified_neighbor_fee(self):
        for store, cost in ((self.first, 100), (self.second, 200)):
            self.setup_store_roi(store, cost)
        key = self.close_platform_salary()
        legacy_id = self.settle_wallet_order(self.first, 'sl.esports.club', with_fee=False)
        fee_id = self.settle_wallet_order(self.second, 'xa.esports.club', with_fee=True)
        self.assertEqual(legacy_id, fee_id)
        ledger = '/api/admin/platform/ledger'
        self.assertEqual(self.scoped_client.get(ledger, key).status_code, 403)
        report = self.client.get(ledger, key).data['data']
        fee_stores = {row['slug']: row for row in report['platform_service_fee']['stores']}
        self.assertEqual(fee_stores[self.first.slug]['fees']['pending_accrual_order_ids'], [legacy_id])
        self.assertEqual(fee_stores[self.second.slug]['status'], 'VERIFIED')
        self.assertEqual(fee_stores[self.second.slug]['fees']['net_coin_hundredths'], 1000)
        shops = {row['slug']: row['operating'] for row in report['stores']}
        self.assertEqual((shops[self.first.slug]['profit_fen'], shops[self.second.slug]['profit_fen']), (1900, 1800))
        self.assertTrue(report['complete'], report)
        self.assertEqual((report['total_cost_fen'], report['profit_fen']), (16350, 3650))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_unavailable_fee_read_is_unknown_even_without_visible_formal_rows(self):
        from orders.platform_service_fee_period import fee_period

        for store, cost in ((self.first, 100), (self.second, 200)):
            self.setup_store_roi(store, cost)
        key = self.close_platform_salary()
        self.settle_wallet_order(self.first, 'sl.esports.club', with_fee=False)
        with store_context(self.first):
            self.assertFalse(PlatformServiceFeeAccrual.objects.exists())

        def unavailable(when):
            if current_store().slug == self.first.slug:
                raise DatabaseError('isolated fee read failure')
            return fee_period(when)

        with patch('stores.platform_service_fee_ledger.fee_period', side_effect=unavailable):
            report = self.client.get('/api/admin/platform/ledger', key).data['data']
        self.assertEqual(report['platform_service_fee']['stores'][0]['status'], 'UNAVAILABLE')
        self.assertEqual([row['status'] for row in report['stores']], ['OK', 'OK'])
        self.assertFalse(report['complete'])
        self.assertIsNone(report['total_cost_fen'])
        self.assertIsNone(report['profit_fen'])
        self.assertIsNone(report['roi'])

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_combined_totals_require_same_store_identities_after_operating_scan(self):
        from .platform_service_fee_ledger import platform_fee_period

        for store, cost in ((self.first, 100), (self.second, 200)):
            self.setup_store_roi(store, cost)
        key = self.close_platform_salary()
        self.settle_wallet_order(self.second, 'xa.esports.club', with_fee=True)
        path = '/api/admin/platform/ledger'
        self.assertTrue(self.client.get(path, key).data['data']['complete'])

        def add_uninitialized_store():
            Store.objects.create(slug='new-fee-store', name='新店', database_alias='store_new')

        def change_initialization():
            Store.objects.filter(pk=self.second.pk).update(initialized_at=timezone.now() + timedelta(seconds=1))

        for change, before_fees in ((add_uninitialized_store, True), (change_initialization, True),
                                    (add_uninitialized_store, False)):
            with self.subTest(change=change.__name__, before_fees=before_fees), transaction.atomic():
                def read_fees(actor, token, month, **kwargs):
                    if before_fees:
                        change()
                    result = platform_fee_period(actor, token, month, **kwargs)
                    if not before_fees:
                        change()
                    return result

                with patch('stores.platform_service_fee_ledger.platform_fee_period', side_effect=read_fees):
                    response = self.client.get(path, key)
                self.assertEqual(response.status_code, 200, response.data)
                report = response.data['data']
                operating = {self.first.slug: 'OK'}
                if change is not change_initialization:
                    operating[self.second.slug] = 'OK'
                self.assertEqual({row['slug']: row['status'] for row in report['stores']}, operating)
                fees = report['platform_service_fee']
                by_store = {row['slug']: row for row in fees['stores']}
                self.assertEqual(by_store[self.second.slug]['fees']['net_coin_hundredths'], 1000)
                if change is add_uninitialized_store and before_fees:
                    self.assertEqual(by_store['new-fee-store']['status'], 'NOT_INITIALIZED')
                self.assertEqual((report['complete'], report['total_cost_fen'], report['profit_fen'], report['roi']),
                                 (False, None, None, None))
                self.assertEqual((fees['status'], fees['net_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_fee_directory_change_inside_scan_retains_only_current_proof_for_global_ledger(self):
        from orders.platform_service_fee_period import fee_period

        for store, cost, host in ((self.first, 100, 'sl.esports.club'), (self.second, 200, 'xa.esports.club')):
            self.setup_store_roi(store, cost)
            self.settle_wallet_order(store, host, with_fee=True)
            PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=store.slug)
        key = self.close_platform_salary()
        ledger = '/api/admin/platform/ledger'
        standalone = '/api/admin/platform/service-fees'
        self.assertTrue(self.client.get(ledger, key).data['data']['complete'])

        def add_store():
            Store.objects.create(slug='new-fee-store', name='新店', database_alias='store_new')

        def replace_store_identity():
            Store.objects.filter(pk=self.second.pk).update(initialized_at=timezone.now() + timedelta(seconds=1))

        def revoke_global_grant():
            PlatformRoleGrant.objects.filter(account=self.finance, scope_slug='*').update(is_active=False)

        def change_phone():
            PlatformAccount.objects.filter(pk=self.finance.pk).update(phone='13800001118')

        scenarios = ((add_store, ledger, 200), (replace_store_identity, ledger, 200),
                     (add_store, standalone, 403), (replace_store_identity, standalone, 403),
                     (revoke_global_grant, ledger, 403), (change_phone, ledger, 403))
        for change, path, status in scenarios:
            with self.subTest(change=change.__name__, path=path), transaction.atomic():
                scanned = []

                def read_then_change(month):
                    report = fee_period(month)
                    slug = current_store().slug
                    scanned.append(slug)
                    if slug == self.second.slug:
                        change()
                    return report

                with patch('stores.platform_service_fee_ledger.fee_period', side_effect=read_then_change):
                    response = self.client.get(path, key)
                self.assertEqual(scanned, [self.first.slug, self.second.slug])
                self.assertEqual(response.status_code, status, response.data)
                if status == 403:
                    self.assertNotIn('data', response.data)
                else:
                    report = response.data['data']
                    fees = report['platform_service_fee']
                    self.assertEqual((report['complete'], report['total_cost_fen'], report['profit_fen'], report['roi']),
                                     (False, None, None, None))
                    self.assertEqual((fees['status'], fees['net_coin_hundredths']), ('REVIEW', None))
                    expected = {self.first.slug: 1000}
                    if change is add_store:
                        expected[self.second.slug] = 1000
                    self.assertEqual({row['slug']: row['fees']['net_coin_hundredths'] for row in fees['stores']},
                                     expected)
                    self.assertEqual({row['slug'] for row in report['stores']}, set(expected))
                transaction.set_rollback(True)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_both_ledger_views_drop_store_changed_between_final_scope_reads(self):
        from .platform_permissions import platform_stores_for
        from .platform_service_fee_ledger import FEE_ACTION

        for store, cost, host in ((self.first, 100, 'sl.esports.club'), (self.second, 200, 'xa.esports.club')):
            self.setup_store_roi(store, cost)
            self.settle_wallet_order(store, host, with_fee=True)
        key = self.close_platform_salary()
        path = '/api/admin/platform/ledger'
        baseline = self.client.get(path, key).data['data']
        self.assertTrue(baseline['complete'])
        self.assertEqual(len(baseline['stores']), 2)
        self.assertEqual(len(baseline['platform_service_fee']['stores']), 2)
        checked = []

        def recheck(actor, action):
            checked.append(action)
            if action == FEE_ACTION:
                self.assertEqual(Store.objects.filter(pk=self.second.pk, slug=self.second.slug).update(
                    initialized_at=self.second.initialized_at + timedelta(seconds=1)), 1)
            return platform_stores_for(actor, action)

        with patch('stores.platform_salary.platform_stores_for', side_effect=recheck):
            response = self.client.get(path, key)
        self.assertEqual(checked, ['salary:view', 'salary:view', FEE_ACTION])
        self.assertEqual(response.status_code, 200, response.data)
        report = response.data['data']
        fees = report['platform_service_fee']
        self.assertEqual(report['stores'], [row for row in baseline['stores'] if row['slug'] == self.first.slug])
        self.assertEqual(fees['stores'],
                         [row for row in baseline['platform_service_fee']['stores'] if row['slug'] == self.first.slug])
        self.assertEqual((report['complete'], report['total_cost_fen'], report['profit_fen'], report['roi']),
                         (False, None, None, None))
        self.assertEqual((fees['status'], fees['accrued_coin_hundredths'], fees['reversed_coin_hundredths'],
                          fees['net_coin_hundredths']), ('REVIEW', None, None, None))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_combined_ledger_rechecks_original_token_after_tenant_fee_evidence_reads(self):
        from .platform_salary import _fee_review_blocks_profit

        for store, cost in ((self.first, 100), (self.second, 200)):
            self.setup_store_roi(store, cost)
        key = self.close_platform_salary()
        self.settle_wallet_order(self.first, 'sl.esports.club', with_fee=False)
        path = '/api/admin/platform/ledger'

        for reason in ('password', 'phone', 'global_grant'):
            with self.subTest(credential=reason):
                actor, client = self.make_actor(f'fee-read-{reason}', 'FINANCE')
                if reason == 'global_grant':
                    PlatformRoleGrant.objects.create(account=actor, role='FINANCE', scope_slug=self.first.slug)

                def check_then_change(*args):
                    blocks = _fee_review_blocks_profit(*args)
                    if reason == 'password':
                        actor.set_password('New-Synthetic-Password-2026!')
                        actor.save(update_fields=['password', 'security_version'])
                    elif reason == 'phone':
                        actor.phone = '13800001118'
                        actor.save(update_fields=['phone'])
                    else:
                        PlatformRoleGrant.objects.filter(account=actor, scope_slug='*').update(is_active=False)
                    return blocks

                self.assertTrue(client.get(path, key).data['data']['complete'])
                with patch('stores.platform_salary._fee_review_blocks_profit', side_effect=check_then_change) as checked:
                    response = client.get(path, key)
                checked.assert_called_once()
                self.assertEqual(response.status_code, 403, response.data)
                self.assertNotIn('data', response.data)

    def close_platform_salary(self):
        url = '/api/admin/platform/salaries/'
        key = {'month': self.month}
        roster = {'account_ids': [str(self.finance.pk)]}
        self.assertEqual(self.admin.put(url + 'roster', key | roster | {'scope_confirmed': True},
                                        format='json').status_code, 200)
        self.assertEqual(self.admin.put(url + str(self.finance.pk), key | {'base_fen': 50, 'performance_fen': 0},
                                        format='json').status_code, 200)
        self.assertEqual(self.client.post(url + str(self.finance.pk) + '/confirm', key,
                                          format='json').status_code, 200)
        self.assertEqual(self.admin.post(url + 'close', key | roster | {'roster_confirmed': True},
                                          format='json').status_code, 200)
        return key

    def settle_wallet_order(self, store, host, *, with_fee):
        flow = fee_fixture.PlatformServiceFeeTests(methodName='test_real_settlement_records_fee_precision_without_reducing_wallet_credits')
        self.addCleanup(flow.doCleanups)
        flow.store = store
        flow.client = APIClient(HTTP_HOST=host)
        paid_at = timezone.make_aware(datetime(2026, 11, 12, 12))
        with store_context(store), patch('django.utils.timezone.now', return_value=paid_at), self.settings(
            ORDER_PLATFORM_SERVICE_FEE_ENABLED=with_fee, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            REQUIRE_ORDER_EVIDENCE_IMAGES=True, BOSS_FUNDING_SELECTION_ENABLED=False,
            ORDINARY_SERVICE_FUNDING_ENABLED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
        ):
            sale_fixture.ProviderAfterSaleStatusTest.setUp(flow)
            if with_fee:
                flow.authorize_store()
            order_id, _ = flow.prepare()
            flow.settle(order_id)
            order = Order.objects.get(pk=order_id)
            self.assertIsNotNone(order.settled_at)
            self.assertEqual(order.platform_service_fees.exists(), with_fee)
            # Model the historical ROI source using the checkout's original allocation.
            allocation = order.point_allocations.get()
            self.assertEqual((allocation.lot.kind, allocation.amount), ('PREPAID', order.amount))
            OrderFundingAllocation.objects.create(order=order, lot=allocation.lot,
                                                  kind='PREPAID', amount=allocation.amount)
        return order_id

    def test_explicit_roster_confirmation_once_and_real_store_aggregation(self):
        for store, cost in ((self.first, 100), (self.second, 200)):
            self.setup_store_roi(store, cost)
        url = f'/api/admin/platform/salaries/{self.finance.pk}'
        self.assertEqual(self.scoped_client.put(url, {'month': self.month, 'base_fen': 100, 'performance_fen': 0}, format='json').status_code, 403)
        self.assertEqual(self.admin.put(f'/api/admin/platform/salaries/{self.scoped.pk}', {
            'month': self.month, 'base_fen': 100, 'performance_fen': 0}, format='json').status_code, 400)
        roster_url = '/api/admin/platform/salaries/roster'
        self.assertEqual(self.admin.put(roster_url, {'month': self.month,
            'account_ids': [str(self.scoped.pk)], 'scope_confirmed': True}, format='json').status_code, 400)
        self.assertEqual(self.admin.put(roster_url, {'month': self.month, 'account_ids': [str(self.finance.pk)],
                                                   'scope_confirmed': True}, format='json').status_code, 200)
        pending = self.client.get('/api/admin/platform/salaries', {'month': self.month}).data['data']
        self.assertEqual(pending['missing_plans'], [str(self.finance.pk)])
        unclosed = self.client.get('/api/admin/platform/ledger', {'month': self.month}).data['data']
        self.assertFalse(unclosed['complete'])
        self.assertIsNone(unclosed['profit_fen'])
        data = {'month': self.month, 'base_fen': 360000, 'performance_fen': 240000}
        self.assertEqual(self.admin.put(url, data, format='json').status_code, 200)
        self.assertEqual(self.client.post(url + '/confirm', {'month': self.month}, format='json').status_code, 200)
        self.assertEqual(self.client.post(url + '/confirm', {'month': self.month}, format='json').status_code, 200)
        self.assertEqual(PlatformSalaryConfirmation.objects.filter(account=self.finance).count(), 1)
        self.assertEqual(self.admin.put(url, data, format='json').status_code, 409)
        close = '/api/admin/platform/salaries/close'
        self.assertEqual(self.admin.post(close, {'month': self.month, 'account_ids': [], 'roster_confirmed': True}, format='json').status_code, 409)
        payload = {'month': self.month, 'account_ids': [str(self.finance.pk)], 'roster_confirmed': True}
        late_finance, _ = self.make_actor('late-finance', 'FINANCE')
        with patch('stores.platform_salary.timezone.localdate', return_value=date(2026, 11, 1)):
            self.assertEqual(self.admin.post(close, payload, format='json').status_code, 409)
        PlatformRoleGrant.objects.filter(account=late_finance).update(is_active=False)
        self.assertEqual(self.admin.post(close, payload, format='json').status_code, 200)
        self.assertEqual(self.admin.post(close, payload, format='json').status_code, 200)
        report = self.client.get('/api/admin/platform/ledger', {'month': self.month}).data['data']
        self.assertTrue(report['complete'], report)
        self.assertEqual(report['platform_salary_confirmed_fen'], 600000)
        self.assertEqual(report['total_cost_fen'], 600300)
        self.assertEqual(report['profit_fen'], -600300)
        self.assertEqual(len(report['stores']), 2)
        self.assertEqual(PlatformAuditEvent.objects.filter(action='platform_salary.confirm').count(), 1)
        self.assertEqual(PlatformSalaryPlan.objects.filter(month=date(2026, 11, 1)).count(), 1)
        from console.payroll_calculation import operating_roi
        def unavailable(first, last):
            if current_store().slug == 'xinan':
                raise DatabaseError('isolated failure')
            return operating_roi(first, last)
        with patch('console.payroll_calculation.operating_roi', side_effect=unavailable):
            incomplete = self.client.get('/api/admin/platform/ledger', {'month': self.month}).data['data']
        self.assertFalse(incomplete['complete'])
        self.assertIsNone(incomplete['profit_fen'])
        self.assertEqual([row['status'] for row in incomplete['stores']], ['OK', 'UNAVAILABLE'])

    def test_missing_pay_cannot_close_and_unknown_roi_cannot_become_zero(self):
        self.setup_store_roi(self.first, 100)
        missing_finance, _ = self.make_actor('missing-finance', 'FINANCE')
        roster = [str(self.finance.pk), str(missing_finance.pk)]
        self.assertEqual(self.admin.put('/api/admin/platform/salaries/roster', {'month': self.month,
            'account_ids': roster, 'scope_confirmed': True}, format='json').status_code, 200)
        url = f'/api/admin/platform/salaries/{self.finance.pk}'
        self.assertEqual(self.client.put(url, {'month': self.month, 'base_fen': 100, 'performance_fen': 0}, format='json').status_code, 200)
        close = self.admin.post('/api/admin/platform/salaries/close', {
            'month': self.month, 'account_ids': [str(self.finance.pk)], 'roster_confirmed': True}, format='json')
        self.assertEqual(close.status_code, 409)
        report = self.client.get('/api/admin/platform/ledger', {'month': self.month}).data['data']
        self.assertFalse(report['complete'])
        self.assertIsNone(report['total_cost_fen'])
        self.assertEqual(report['platform_salary_missing_plans'], [str(missing_finance.pk)])
        self.assertEqual(set(report['platform_salary_unconfirmed_accounts']), set(roster))
