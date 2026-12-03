from datetime import datetime, time, timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.mysql_test_support import require_disposable_mysql
from console.dictionary_models import BusinessDictionaryItem
from console.payroll_models import PayrollEventBarrier, PayrollRun, SalaryActivity, SalaryPlan
from orders.models import Order
from orders.tests import test_dispatch_real_workflow as dispatch_fixture
from stores.context import store_context
from stores.models import Store, StoreDomain
from wallet.models import Wallet


@override_settings(
    PAYROLL_REFUND_ACCOUNTING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
    LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
    ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
    PRESTART_SCOPE_SNAPSHOT_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
)
class LateDispatchPrecisionTest(TransactionTestCase):
    databases = {'default', 'store_a'} if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES else {'default'}
    activity_url = '/api/admin/salary-activities/'

    def setUp(self):
        self.live_confirmation = connection.vendor == 'mysql'
        if self.live_confirmation:
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        domain_index = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=self.live_confirmation,
                                            STORE_DOMAIN_INDEX_DIR=domain_index))
        store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'entity_prefix': 'SL', 'status': Store.Status.ACTIVE,
            'database_alias': 'store_a' if 'store_a' in self.databases else 'default', 'initialized_at': timezone.now(),
        })
        StoreDomain.objects.update_or_create(hostname='sl.esports.club', defaults={'store': store, 'active': True})
        self.enterContext(store_context(store))
        if self.live_confirmation:
            PayrollEventBarrier.objects.get_or_create(pk=1)

        self.dispatch = dispatch_fixture.DispatchRealWorkflowTest(methodName='test_quote_then_dispatch_to_lobby_debits_once')
        self.client = self.dispatch.client = APIClient(HTTP_HOST='admin.esports.club')
        self.dispatch.setUp()
        self.employee = self.dispatch.staff_account
        role = self.dispatch.staff.admin_membership.roles.get()
        role.permissions += ['salary:view', 'salary:edit', 'salary:confirm']
        role.save(update_fields=['permissions'])
        Wallet.objects.filter(user=self.dispatch.boss).update(
            account=self.dispatch.boss_account, coin_units_per_coin=100, balance=1000000)
        position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='D68_PRECISION', name='客服')
        self.plan = SalaryPlan.objects.create(position=position, name='原派单方案', base_fen=1200,
                                              dispatch_day_bps=1000, dispatch_night_bps=1000)

    def data(self, response, status=200):
        self.assertEqual((response.status_code, response.data.get('code')), (status, 0), response.data)
        return response.data['data']

    def assign(self, month):
        return self.data(self.client.post('/api/admin/salary-assignments/', {
            'month': month, 'account': self.employee.pk, 'plan': self.plan.pk,
        }, format='json'), 201)

    def preview(self, month):
        return self.data(self.client.get('/api/admin/payroll/preview/', {'month': month}))

    def confirm(self, month, fingerprint):
        return self.data(self.client.post('/api/admin/payroll/confirm/', {
            'month': month, 'fingerprint': fingerprint,
        }, format='json'))

    def close(self, month):
        month_text = month.strftime('%Y-%m')
        self.assign(month_text)
        preview = self.preview(month_text)
        self.assertEqual(preview['totals']['late_adjustments_fen'], 0)
        if self.live_confirmation:
            return PayrollRun.objects.get(pk=self.confirm(month_text, preview['fingerprint'])['run_id'])
        # SQLite can read confirmed periods but cannot run the MySQL confirmation barrier.
        self.assertFalse(preview['can_confirm'])
        with override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True):
            preview = self.preview(month_text)
        self.assertTrue(preview['can_confirm'], preview['warnings'])
        return PayrollRun.objects.create(month=month, confirmed_by=self.employee,
                                        fingerprint=preview['fingerprint'], snapshot=preview)

    @staticmethod
    def on(day):
        return patch('django.utils.timezone.now',
                     return_value=timezone.make_aware(datetime.combine(day, time(12))))

    def exercise(self):
        current = timezone.localdate().replace(day=1)
        original = (current - timedelta(days=1)).replace(day=1)
        recognition = (current.replace(day=28) + timedelta(days=4)).replace(day=1).strftime('%Y-%m')
        with self.on(original.replace(day=25)):
            original_run = self.close(original)
        with self.on(original.replace(day=26)):
            quote = self.dispatch.quote()
            self.assertEqual((quote['amount'], quote['coin_units_per_coin']), (100000, 100))
            placed = self.data(self.client.post('/api/admin/orders/dispatch/', {
                **self.dispatch.payload(quote['amount']), 'coin_units_per_coin': 100,
                'client_request_id': 'd68-precision-staff-order',
            }, format='json'))
        order = Order.objects.get(pk=placed['id'])
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((order.amount, payment.amount, payment.coin_units_per_coin), (10000, -100000, 100))
        self.assertEqual(timezone.localdate(payment.created_at).replace(day=1), original)
        self.assertGreater(payment.created_at, original_run.confirmed_at)

        self.data(self.client.patch(f'/api/admin/salary-plans/{self.plan.pk}/', {
            'revision': self.plan.revision, 'dispatch_day_bps': 2000, 'dispatch_night_bps': 2000,
        }, format='json'))
        current_run = self.close(current)
        payload = {'kind': 'DISPATCH', 'account': self.employee.pk, 'source_id': order.pk,
                   'reason': '补核上期客服派单', 'client_request_id': 'd68-precision-late-dispatch'}
        activity = self.data(self.client.post(self.activity_url, payload, format='json'), 201)
        terms = activity['source_snapshot']['late_compensation']
        self.assertEqual(activity['source_key'], f'ORDER:{order.pk}')
        self.assertEqual((terms['original_run_id'], terms['recognition_month'], terms['rate_bps']),
                         (original_run.pk, recognition, 1000))
        self.assertEqual((activity['source_amount_fen'], terms['commission_basis_fen'], terms['amount_fen']),
                         (10000, 10000, 1000))

        sources = self.data(self.client.get('/api/admin/payroll/sources/', {'kind': 'DISPATCH', 'source_id': order.pk}))
        source, = sources['list']
        self.assertEqual((source['id'], source['source_amount_fen'], source['attributed']), (order.pk, 10000, True))
        assignment = self.assign(recognition)
        self.assertEqual(assignment['plan_snapshot']['dispatch_day_bps'], 2000)
        preview = self.preview(recognition)
        line, = preview['lines']
        self.assertEqual((line['late_adjustments_fen'], line['total_fen']), (1000, 2200))
        self.assertEqual([row['activity_id'] for row in line['late_adjustments']], [activity['id']])
        if self.live_confirmation:
            final = self.confirm(recognition, preview['fingerprint'])
            self.assertEqual(final['lines'], preview['lines'])
            self.assertEqual(self.confirm(recognition, preview['fingerprint'])['run_id'], final['run_id'])

        self.assertEqual(self.data(self.client.post(self.activity_url, payload, format='json')), activity)
        duplicate = self.client.post(self.activity_url, {**payload, 'client_request_id': 'd68-duplicate'}, format='json')
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        self.assertEqual(SalaryActivity.objects.filter(order=order).count(), 1)
        self.assertEqual(list(order.transactions.values_list('pk', flat=True)), [payment.pk])

        for run in (original_run, current_run):
            month = run.month.strftime('%Y-%m')
            replay = self.confirm(month, run.fingerprint) if self.live_confirmation else self.preview(month)
            self.assertEqual((replay['run_id'], replay['fingerprint'], replay['lines']),
                             (run.pk, run.fingerprint, run.snapshot['lines']))
            persisted = PayrollRun.objects.get(pk=run.pk)
            self.assertEqual((persisted.fingerprint, persisted.snapshot), (run.fingerprint, run.snapshot))

    @skipUnless(connection.vendor == 'sqlite', 'SQLite only exercises the write and preview against historical runs')
    def test_precise_dispatch_registration_and_preview(self):
        self.exercise()

    @skipUnless(connection.vendor == 'mysql', 'Real payroll confirmation requires the MySQL payroll event barrier')
    def test_precise_dispatch_and_confirmed_period_replay(self):
        self.exercise()
