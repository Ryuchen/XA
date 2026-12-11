from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from common.mysql_test_support import require_disposable_mysql
from console import test_payroll_late_activity as salary_fixture
from console.payroll_models import (
    PayrollEventBarrier, PayrollPerformanceSeparationWaiver, PayrollRefundPerformanceApplication,
    PayrollRun, PayrollSeparationSettlement,
)
from console.payroll_refund_performance import verify_refund_wallet_event
from console.tasks import recover_separation_performance_waivers
from orders.models import Order
from orders.tests import test_service_funding_api as funding_fixture
from orders.tests.test_addon_configuration import staff_client
from stores.context import store_context
from stores.models import Store, StoreDomain
from wallet.models import Transaction


@skipUnless(
    connection.vendor == 'mysql' and settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
    'Requires two registered isolated MySQL stores and the payroll event barrier',
)
@override_settings(
    PAYROLL_REFUND_ACCOUNTING_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
    BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
    ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class PayrollRetirementJourneyMySQLTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    closeout_url = '/api/admin/payroll/separation-settlements/'

    def setUp(self):
        from engagement.models import ClubOperationConfig
        ClubOperationConfig.objects.get_or_create(pk=1)
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        self.first, self.second = [
            Store.objects.update_or_create(slug=slug, defaults={'name': name, 'entity_prefix': prefix,
                'database_alias': alias, 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now()})[0]
            for slug, name, prefix, alias in (
                ('shenglang', '声浪', 'SL', 'store_a'), ('xinan', '兴安', 'XA', 'store_b'),
            )
        ]
        for store, hostname in ((self.first, 'sl.esports.club'), (self.second, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                PayrollEventBarrier.objects.get_or_create(pk=1)

    def data(self, response, status=200):
        self.assertEqual((response.status_code, response.data.get('code')), (status, 0), response.data)
        return response.data['data']

    def paid_order(self, flow, request_id):
        placed = self.data(flow.boss.post('/api/orders/create/', flow.payload(client_request_id=request_id), format='json'))
        order = Order.objects.get(pk=placed['id'])
        debit = order.transactions.get(tx_type=Transaction.TxType.PAY)
        self.assertEqual((debit.amount, debit.coin_units_per_coin), (-500, 10))
        return order, debit

    def test_refund_of_prior_month_order_after_final_month_closeout_only_waives_performance(self):
        with store_context(self.first):
            salary = salary_fixture.LateActivityPayrollTest(
                methodName='test_confirmed_month_late_exam_and_aftersale_paid_once_using_original_terms')
            salary.setUp()
            salary.plan.base_fen, salary.plan.performance_fen, salary.plan.target_fen = 1000, 500, 1000
            salary.plan.target_scope = 'STORE'
            salary.plan.save(update_fields=['base_fen', 'performance_fen', 'target_fen', 'target_scope'])
            membership_operator = staff_client(['admin:view', 'admin:edit'])
            membership_url = f'/api/admin/admins/{salary.worker.admin_membership.pk}/'
            flow = funding_fixture.ServiceFundingApiTest(methodName='test_real_quote_payment_and_full_refund_restore_sources')
            flow.setUp()
            flow.boss.defaults['HTTP_HOST'] = 'sl.esports.club'
            flow.admin.defaults['HTTP_HOST'] = 'admin.esports.club'
            flow.service.price = 500
            flow.service.save(update_fields=['price'])

            salary.assign(salary.original_text)
            with patch('django.utils.timezone.now', return_value=salary.original_time):
                original_order, original_debit = self.paid_order(flow, 'retirement-prior-month-pay')
            original = salary.confirm(salary.original_text)

            salary.assign(salary.current_text)
            final_order, final_debit = self.paid_order(flow, 'retirement-final-month-pay')
            final = salary.confirm(salary.current_text)
            self.assertEqual(timezone.localdate(original_debit.created_at).replace(day=1), salary.original)
            self.assertEqual(timezone.localdate(final_debit.created_at).replace(day=1), salary.current)
            for run in (original, final):
                line, = run['lines']
                self.assertEqual((line['performance_basis_fen'], line['performance_fen'], line['total_fen']),
                                 (500, 250, 1250))
            confirmed = dict(PayrollRun.objects.values_list('pk', 'snapshot'))

            closeout_payload = {'run_id': final['run_id'], 'account_id': salary.worker.pk, 'settled_fen': 1250,
                                'all_wages_settled': True, 'reference': 'isolated-retirement-offline-proof',
                                'note': '已核对两期工资结清凭证'}
            still_active = salary.client.post(self.closeout_url, closeout_payload, format='json')
            self.assertEqual(still_active.status_code, 400, still_active.data)
            self.assertIn('仍在职', str(still_active.data))
            self.assertEqual(salary.client.patch(membership_url, {'is_active': False}, format='json').status_code, 403)
            disabled = self.data(membership_operator.patch(membership_url, {'is_active': False}, format='json'))
            self.assertFalse(disabled['is_active'])
            self.assertEqual(membership_operator.post(self.closeout_url, closeout_payload, format='json').status_code, 403)
            unsigned = salary.client.post(self.closeout_url, {**closeout_payload, 'all_wages_settled': False}, format='json')
            self.assertEqual(unsigned.status_code, 400, unsigned.data)
            self.assertIn('此前工资已结清', str(unsigned.data))
            self.assertFalse(PayrollSeparationSettlement.objects.exists())
            closed = self.data(salary.client.post(self.closeout_url, closeout_payload, format='json'))
            self.assertEqual((closed['final_run_id'], closed['settled_fen']), (final['run_id'], 1250))
            self.assertEqual(self.data(salary.client.post(self.closeout_url, closeout_payload, format='json')), closed)
            settlement = PayrollSeparationSettlement.objects.select_related('final_run').get(pk=closed['id'])
            self.assertEqual(settlement.confirmed_by_id, settlement.final_run.confirmed_by_id)
            self.assertEqual(settlement.reference, closeout_payload['reference'])

            refund_path = f'/api/admin/orders/{original_order.pk}/refund'
            preview = self.data(flow.admin.get(f'{refund_path}-preview/'))
            self.assertTrue(preview['eligible'])
            refund_payload = {'reason': '离职结清后原单全退', 'plan_token': preview['plan_token'],
                              'client_request_id': 'retirement-prior-month-refund'}
            for _ in range(2):
                self.data(flow.admin.post(f'{refund_path}/', refund_payload, format='json'))
            refund = original_order.refund_records.get()
            credit = verify_refund_wallet_event(refund)
            self.assertEqual((credit.amount, credit.coin_units_per_coin), (500, 10))
            self.assertGreater(credit.created_at, settlement.confirmed_at)
            self.assertEqual(timezone.localdate(credit.created_at).replace(day=1), salary.current)
            self.assertEqual((credit.wallet_id, credit.balance_before, credit.balance_after),
                             (original_debit.wallet_id, 700, 1200))
            self.assertEqual(original_order.transactions.filter(tx_type=Transaction.TxType.REFUND).count(), 1)
            flow.wallet.refresh_from_db()
            self.assertEqual(flow.wallet.balance, 1200)
            self.assertFalse(final_order.refund_records.exists())

            self.assertEqual(recover_separation_performance_waivers.run(), 1)
            self.assertEqual(recover_separation_performance_waivers.run(), 0)
            waiver = PayrollPerformanceSeparationWaiver.objects.select_related('adjustment').get()
            self.assertEqual((waiver.settlement_id, waiver.adjustment.original_run_id, waiver.adjustment.refund_id,
                              waiver.adjustment.before_fen, waiver.adjustment.after_fen, waiver.amount_fen),
                             (closed['id'], final['run_id'], refund.pk, 250, 0, 250))
            self.assertFalse(PayrollRefundPerformanceApplication.objects.exists())

            for run, month in ((original, salary.original_text), (final, salary.current_text)):
                replay = self.data(salary.client.post('/api/admin/payroll/confirm/', {
                    'month': month, 'fingerprint': run['fingerprint'],
                }, format='json'))
                self.assertEqual(replay['run_id'], run['run_id'])
                self.assertEqual(replay['lines'], run['lines'])
            self.assertEqual(dict(PayrollRun.objects.values_list('pk', 'snapshot')), confirmed)
            self.assertEqual(PayrollSeparationSettlement.objects.count(), 1)

            query = {'settlement_id': closed['id']}
            own = salary.client.get(self.closeout_url, query)
            self.assertEqual(own['X-Store-Slug'], 'shenglang')
            self.assertEqual([row['id'] for row in self.data(own)['list']], [waiver.pk])
            self.assertEqual(salary.client.get(self.closeout_url, query, HTTP_X_STORE_SLUG='xinan').status_code, 400)

        with store_context(self.second):
            other = staff_client(['salary:view']).get(self.closeout_url, query)
            self.assertEqual(other['X-Store-Slug'], 'xinan')
            self.assertEqual(self.data(other)['list'], [])
