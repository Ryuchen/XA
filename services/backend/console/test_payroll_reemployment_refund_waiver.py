from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.db.models import F
from django.test import TestCase, override_settings
from django.utils import timezone

from club_accounts.services import get_or_create_account_for_legacy_user
from console.dictionary_models import BusinessDictionaryItem
from console.payroll_calculation import fingerprint, plan_snapshot
from console.payroll_models import (
    PayrollReemployment, PayrollReemploymentPlan, PayrollReemploymentRefundWaiver, PayrollRun,
    PayrollSeparationSettlement, SalaryPlan,
)
from console.payroll_reemployment_performance import derive_reemployment_performance
from console.payroll_reemployment_refund_waiver import capture_reemployment_refund_waivers
from console.payroll_refund_performance import verify_refund_wallet_event
from engagement.models import PointFundingLot
from orders.models import Order
from orders.tests import test_service_funding_api as funding_fixture
from orders.tests.factories import make_console_user
from orders.tests.test_addon_configuration import staff_client
from stores.context import store_context
from stores.db import transaction
from stores.tests_hosts import xinan_store
from wallet.models import SystemConfig, Transaction, WALLET_COIN_UNITS_KEY, Wallet, get_platform_wallet
from wallet.services import get_wallet


@override_settings(
    BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
    PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', LEGACY_FORCE_AUTH_COMPAT=False,
    STORE_DATABASE_ALIASES=('store_b',), KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class PayrollReemploymentRefundWaiverTest(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def at(day):
        return patch('django.utils.timezone.now',
                     return_value=timezone.make_aware(datetime.combine(day, time(12))))

    def test_precise_payment_refunded_after_closeout_is_traced_once_in_its_store(self):
        other_store = xinan_store()
        flow = funding_fixture.ServiceFundingApiTest(methodName='test_real_quote_payment_and_full_refund_restore_sources')
        flow.setUp()
        salary_reader = staff_client(['salary:view'])
        employee = get_or_create_account_for_legacy_user(make_console_user())
        operator = get_or_create_account_for_legacy_user(make_console_user(['salary:confirm']))
        position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='WAIVER_TEST', name='店长')
        plan = SalaryPlan.objects.create(position=position, name='重入门店方案', target_scope='STORE',
                                         target_fen=1000, performance_fen=400)
        version = plan_snapshot(plan)

        # Only the historical payroll confirmations and employment records are fixtures.
        refund_month = timezone.localdate().replace(day=1)
        recognition_month = (refund_month - timedelta(days=1)).replace(day=1)
        original_month = (recognition_month - timedelta(days=1)).replace(day=1)
        original_snapshot = {'lines': [{'account': employee.pk, 'plan_snapshot': version,
                                        'performance_basis_fen': 0, 'total_fen': 0}], 'activity_ids': []}
        with self.at(original_month.replace(day=6)):
            original = PayrollRun.objects.create(month=original_month, confirmed_by=operator,
                fingerprint=fingerprint(original_snapshot), snapshot=original_snapshot)
            first = PayrollSeparationSettlement.objects.create(account=employee, final_run=original,
                                                              settled_fen=0, confirmed_by=operator)
        with self.at(original_month.replace(day=8)):
            reentry = PayrollReemployment.objects.create(account=employee, separation=first,
                                                          registered_by=operator, reason='重新入职')
            reentry_plan = PayrollReemploymentPlan.objects.create(reemployment=reentry, plan=plan,
                plan_revision=plan.revision, plan_snapshot=version, registered_by=operator)

        SystemConfig.objects.create(key=WALLET_COIN_UNITS_KEY, value='100')
        provider_wallet = get_wallet(account=flow.provider, user=flow.provider_user)
        Wallet.objects.filter(pk__in=[flow.wallet.pk, provider_wallet.pk, get_platform_wallet().pk]).update(
            coin_units_per_coin=100, balance=F('balance') * 10)
        PointFundingLot.objects.filter(account=flow.account).update(
            coin_units_per_coin=100, remaining=F('remaining') * 10)
        with self.at(original_month.replace(day=28)):
            response = flow.boss.post('/api/orders/create/', flow.payload(
                coin_units_per_coin=100, expected_amount=10000), format='json')
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        debit = order.transactions.get(tx_type=Transaction.TxType.PAY)
        self.assertEqual((debit.amount, debit.coin_units_per_coin), (-10000, 100))

        with self.at(recognition_month.replace(day=2)):
            earned, blocked = derive_reemployment_performance(recognition_month, timezone.now())
            self.assertFalse(blocked)
            source, = earned[employee.pk]
            self.assertEqual((source['plan_id'], source['basis_fen'], source['delta_fen']),
                             (reentry_plan.pk, 1000, 400))
            self.assertEqual([(row['id'], row['amount_fen']) for row in source['sources']], [(debit.pk, 1000)])
            snapshot = {'lines': [{'account': employee.pk, 'total_fen': 400,
                                   'reemployment_performance_sources': earned[employee.pk]}]}
            final = PayrollRun.objects.create(month=recognition_month, confirmed_by=operator,
                fingerprint=fingerprint(snapshot), snapshot=snapshot)
            closeout = PayrollSeparationSettlement.objects.create(account=employee, final_run=final,
                settled_fen=400, confirmed_by=operator, reference='隔离工资结清凭证')

        path = f'/api/admin/orders/{order.pk}/refund'
        preview = flow.admin.get(f'{path}-preview/', {'coin_units_per_coin': 100, 'refund_amount': 10000})
        self.assertEqual((preview.status_code, preview.data['code']), (200, 0), preview.data)
        payload = {'reason': '跨月取消原主单', 'coin_units_per_coin': 100,
            'refund_amount': 10000, 'plan_token': preview.data['data']['plan_token'],
            'client_request_id': 'payroll-closeout-refund'}
        self.assertEqual(salary_reader.post(f'{path}/', payload, format='json').status_code, 403)
        self.assertFalse(order.refund_records.exists())
        response = flow.admin.post(f'{path}/', payload, format='json')
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        refund = order.refund_records.get()
        credit = verify_refund_wallet_event(refund)
        self.assertEqual((credit.amount, credit.coin_units_per_coin), (10000, 100))
        self.assertGreater(timezone.localdate(credit.created_at).replace(day=1), recognition_month)

        with transaction.atomic():
            Transaction.objects.filter(pk=credit.pk).update(balance_after=F('balance_after') + 1)
            with self.assertLogs('console.payroll_reemployment_refund_waiver', level='ERROR'):
                self.assertEqual(capture_reemployment_refund_waivers(closeout), 0)
            self.assertFalse(PayrollReemploymentRefundWaiver.objects.exists())
            transaction.set_rollback(True)
        with transaction.atomic():
            self.assertEqual(capture_reemployment_refund_waivers(first), 0)
            self.assertEqual(capture_reemployment_refund_waivers(closeout), 1)
            self.assertEqual(capture_reemployment_refund_waivers(closeout), 0)

        original.refresh_from_db()
        final.refresh_from_db()
        self.assertEqual(original.snapshot, original_snapshot)
        self.assertEqual(final.snapshot, snapshot)
        record = PayrollReemploymentRefundWaiver.objects.get()
        self.assertEqual((record.refund_id, record.source_payment_id, record.source_run_id, record.settlement_id),
                         (refund.pk, debit.pk, final.pk, closeout.pk))
        self.assertEqual(order.transactions.filter(tx_type=Transaction.TxType.REFUND).count(), 1)
        self.assertEqual(derive_reemployment_performance(refund_month, timezone.now()), ({}, set()))

        evidence_url = '/api/admin/payroll/separation-settlements/'
        query = {'kind': 'reemployment_refund', 'settlement_id': closeout.pk}
        read = salary_reader.get(evidence_url, query)
        self.assertEqual(read.status_code, 200, read.data)
        evidence, = read.data['data']['list']
        self.assertEqual((evidence['id'], evidence['reason']), (record.pk, record.reason))
        self.assertIsNone(evidence['waived_performance_fen'])
        self.assertEqual(flow.admin.get(evidence_url, query).status_code, 403)
        self.assertEqual(salary_reader.get(evidence_url, query, HTTP_X_STORE_SLUG='xinan').status_code, 400)
        with store_context(other_store):
            other_reader = staff_client(['salary:view'])
            other = other_reader.get(evidence_url, query)
            self.assertEqual((other.status_code, other['X-Store-Slug']), (200, 'xinan'), other.data)
            self.assertEqual(other.data['data']['list'], [])
