from datetime import datetime, time, timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from console.dictionary_models import BusinessDictionaryItem
from console.payroll_calculation import plan_snapshot
from console.payroll_models import (
    PayrollEventBarrier, PayrollReemployment, PayrollReemploymentPlan, PayrollReemploymentRefundWaiver,
    PayrollRefundPerformanceAdjustment, PayrollRefundPerformanceApplication,
    PayrollRun, PayrollSeparationSettlement, SalaryPlan,
)
from console.payroll_reemployment_refund_waiver import capture_reemployment_refund_waivers
from console.payroll_refund_performance import verify_refund_wallet_event
from console.tasks import recover_separation_performance_waivers
from orders.models import Order
from orders.tests import test_service_funding_api as funding_fixture
from orders.tests.factories import make_console_user
from orders.tests.test_addon_configuration import staff_client
from stores.context import store_context
from stores.db import transaction
from stores.models import Store, StoreDomain
from wallet.models import Transaction


@override_settings(
    PAYROLL_REFUND_ACCOUNTING_ENABLED=True,
    BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
    ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class PayrollReentryLiveTest(TransactionTestCase):
    databases = {'default', 'store_b'} & settings.DATABASES.keys()
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')
    closeout_url = '/api/admin/payroll/separation-settlements/'
    confirm_url = '/api/admin/payroll/confirm/'

    def setUp(self):
        if connection.vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        self.enterContext(override_settings(
            PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=connection.vendor == 'mysql',
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
        ))
        store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'entity_prefix': 'SL', 'status': Store.Status.ACTIVE,
            'database_alias': 'store_a' if 'store_a' in self.databases else 'default', 'initialized_at': timezone.now(),
        })
        StoreDomain.objects.update_or_create(hostname='sl.esports.club', defaults={'store': store, 'active': True})
        self.other_store = None
        if 'store_b' in self.databases:
            self.other_store, _ = Store.objects.update_or_create(slug='xinan', defaults={
                'name': '兴安', 'entity_prefix': 'XA', 'status': Store.Status.ACTIVE,
                'database_alias': 'store_b', 'initialized_at': timezone.now(),
            })
            StoreDomain.objects.update_or_create(hostname='xa.esports.club',
                                                 defaults={'store': self.other_store, 'active': True})
        self.enterContext(store_context(store))
        if connection.vendor == 'mysql':
            PayrollEventBarrier.objects.get_or_create(pk=1)

        self.employee, membership = self.staff([])
        self.membership_url = f'/api/admin/admins/{membership.pk}/'
        self.operator, _ = self.staff(['salary:view', 'salary:edit', 'salary:confirm', 'roi:view'])
        self.payroll = APIClient(HTTP_HOST='admin.esports.club',
            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.operator)[0])
        self.membership_operator = staff_client(['admin:view', 'admin:edit'])
        position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='REENTRY_LIVE', name='店长')
        self.plan = SalaryPlan.objects.create(position=position, name='重入门店绩效', target_scope='STORE',
                                             base_fen=1000, target_fen=1000, performance_fen=500)
        self.today = timezone.localdate()
        self.current = self.today.replace(day=1)
        self.prior = (self.current - timedelta(days=1)).replace(day=1)
        self.earliest = (self.prior - timedelta(days=1)).replace(day=1)
        self.orders = funding_fixture.ServiceFundingApiTest(
            methodName='test_real_quote_payment_and_full_refund_restore_sources')
        self.orders.setUp()
        self.orders.boss.defaults['HTTP_HOST'] = 'sl.esports.club'
        self.orders.admin.defaults['HTTP_HOST'] = 'admin.esports.club'

    @staticmethod
    def staff(permissions):
        user = make_console_user(permissions)
        account = get_or_create_account_for_legacy_user(user)
        membership = user.admin_membership
        membership.account = account
        membership.save(update_fields=['account'])
        return account, membership

    @staticmethod
    def on(day):
        return patch('django.utils.timezone.now',
                     return_value=timezone.make_aware(datetime.combine(day, time(12))))

    def data(self, response, status=200):
        self.assertEqual((response.status_code, response.data.get('code')), (status, 0), response.data)
        return response.data['data']

    def assign(self, month, *, account=None):
        return self.data(self.payroll.post('/api/admin/salary-assignments/', {
            'month': month.strftime('%Y-%m'), 'account': (account or self.employee).pk, 'plan': self.plan.pk,
        }, format='json'), 201)

    def preview(self, month):
        return self.data(self.payroll.get('/api/admin/payroll/preview/', {'month': month.strftime('%Y-%m')}))

    def confirm(self, month, preview):
        return self.payroll.post(self.confirm_url, {
            'month': month.strftime('%Y-%m'), 'fingerprint': preview['fingerprint'],
        }, format='json')

    def record_run(self, month, preview, *, live):
        if live:
            return PayrollRun.objects.get(pk=self.data(self.confirm(month, preview))['run_id'])
        self.assertFalse(preview['can_confirm'])
        # SQLite exercises the live preview with historical payroll already present.
        return PayrollRun.objects.create(month=month, confirmed_by=self.operator,
                                         fingerprint=preview['fingerprint'], snapshot=preview)

    def close(self, month, *, live):
        self.assign(month)
        preview = self.preview(month)
        total = self.employee_line(preview)['total_fen']
        run = self.record_run(month, preview, live=live)
        if live:
            self.data(self.membership_operator.patch(self.membership_url, {'is_active': False}, format='json'))
            closed = self.data(self.payroll.post(self.closeout_url, {
                'run_id': run.pk, 'account_id': self.employee.pk, 'settled_fen': total,
                'all_wages_settled': True, 'reference': f'isolated-reentry-closeout-{month:%Y-%m}',
            }, format='json'))
            return run, PayrollSeparationSettlement.objects.get(pk=closed['id'])
        closeout = PayrollSeparationSettlement.objects.create(account=self.employee, final_run=run,
                                                              settled_fen=total, confirmed_by=self.operator)
        return run, closeout

    def reenter(self, closeout, *, live):
        if live:
            self.data(self.membership_operator.patch(self.membership_url, {'is_active': True}, format='json'))
            entry = self.data(self.payroll.post(self.closeout_url, {
                'action': 'reemploy', 'account_id': self.employee.pk, 'settlement_id': closeout.pk,
                'reason': '隔离测试登记重新入职',
            }, format='json'))
            plan = self.data(self.payroll.post(self.closeout_url, {
                'action': 'set_reemployment_plan', 'reemployment_id': entry['id'],
                'plan_id': self.plan.pk, 'revision': self.plan.revision,
            }, format='json'))
            return plan['id']
        entry = PayrollReemployment.objects.create(account=self.employee, separation=closeout,
                                                    registered_by=self.operator, reason='历史重入记录夹具')
        plan = PayrollReemploymentPlan.objects.create(reemployment=entry, plan=self.plan,
            plan_revision=self.plan.revision, plan_snapshot=plan_snapshot(self.plan), registered_by=self.operator)
        return plan.pk

    def pay(self, amount, request_id):
        self.orders.service.price = amount
        self.orders.service.save(update_fields=['price'])
        result = self.data(self.orders.boss.post('/api/orders/create/',
            self.orders.payload(client_request_id=request_id), format='json'))
        order = Order.objects.get(pk=result['id'])
        debit = order.transactions.get(tx_type=Transaction.TxType.PAY)
        self.assertEqual((debit.amount, debit.coin_units_per_coin), (-amount, 10))
        return order, debit

    def exercise(self, *, live):
        with self.on(self.earliest.replace(day=5)):
            first_run, first_closeout = self.close(self.earliest, live=live)
        with self.on(self.earliest.replace(day=6)):
            old_plan_id = self.reenter(first_closeout, live=live)
        with self.on(self.earliest.replace(day=7)):
            old_order, old_debit = self.pay(200, 'reentry-live-old-pay')
        with self.on(self.prior.replace(day=5)):
            old_run, old_closeout = self.close(self.prior, live=live)
        old_line, = old_run.snapshot['lines']
        earned, = old_line['reemployment_performance_sources']
        self.assertEqual((earned['plan_id'], earned['performance_fen'], old_line['total_fen']), (old_plan_id, 100, 1100))
        self.assertEqual([source['id'] for source in earned['sources']], [old_debit.pk])

        current_plan_id = self.reenter(old_closeout, live=live)
        self.assign(self.current)
        colleague, _ = self.staff([])
        self.assign(self.current, account=colleague)
        _, current_debit = self.pay(800, 'reentry-live-current-pay')
        before = self.preview(self.current)
        self.assertEqual(self.performance(self.employee_line(before)), (800, 400, 1400))

        path = f'/api/admin/orders/{old_order.pk}/refund'
        quote = self.data(self.orders.admin.get(f'{path}-preview/'))
        payload = {'reason': '原任职周期订单退款', 'plan_token': quote['plan_token'],
                   'client_request_id': 'reentry-live-old-refund'}
        for _ in range(2):
            self.data(self.orders.admin.post(f'{path}/', payload, format='json'))
        refund = old_order.refund_records.get()
        credit = verify_refund_wallet_event(refund)
        self.assertEqual((credit.amount, credit.coin_units_per_coin), (200, 10))
        self.assertGreater(credit.created_at, old_closeout.confirmed_at)
        self.assertEqual(timezone.localdate(credit.created_at).replace(day=1), self.current)
        self.assertEqual(old_order.transactions.filter(tx_type=Transaction.TxType.REFUND).count(), 1)
        without_waiver = self.preview(self.current)
        self.assertEqual(self.performance(self.employee_line(without_waiver)), (600, 300, 1300))
        self.assertNotIn('performance_refund_waivers', self.employee_line(without_waiver))

        if live:
            self.assertEqual((recover_separation_performance_waivers.run(), recover_separation_performance_waivers.run()), (1, 0))
        else:
            with transaction.atomic():
                self.assertEqual(capture_reemployment_refund_waivers(old_closeout), 1)
                self.assertEqual(capture_reemployment_refund_waivers(old_closeout), 0)
        waiver = PayrollReemploymentRefundWaiver.objects.get()
        self.assertEqual((waiver.plan_id, waiver.refund_id, waiver.source_payment_id,
                          waiver.source_run_id, waiver.settlement_id),
                         (old_plan_id, refund.pk, old_debit.pk, old_run.pk, old_closeout.pk))

        revised = self.preview(self.current)
        line = self.employee_line(revised)
        self.assertEqual(self.performance(line), (800, 400, 1400))
        self.assertEqual(line['performance_refund_waivers'], [{'waiver_id': waiver.pk, 'refund_origin': 'ORDER',
                                                              'refund_id': refund.pk, 'amount_fen': 200}])
        other_line = self.employee_line(revised, account=colleague)
        self.assertEqual(self.performance(other_line), (600, 300, 1300))
        self.assertNotIn('performance_refund_waivers', other_line)
        self.assertEqual(sum(day['amount_fen'] for day in revised['daily_costs']), 2700)
        self.assertEqual(line['refund_deduction_plan']['entries'], [])
        self.assertEqual(line['refund_deduction_plan']['deducted_fen'], 0)
        self.assertEqual(line['reemployment_performance_sources'], [])
        self.assertNotEqual(before['fingerprint'], revised['fingerprint'])
        self.assertNotEqual(without_waiver['fingerprint'], revised['fingerprint'])

        for incorrect in ({'source_payment_id': current_debit.pk}, {'source_run_id': first_run.pk},
                          {'settlement_id': first_closeout.pk}, {'plan_id': current_plan_id}):
            with self.subTest(incorrect=incorrect), transaction.atomic():
                PayrollReemploymentRefundWaiver.objects.filter(pk=waiver.pk).update(**incorrect)
                invalid = self.employee_line(self.preview(self.current))
                self.assertEqual(self.performance(invalid), (600, 300, 1300))
                self.assertNotIn('performance_refund_waivers', invalid)
                transaction.set_rollback(True)
        self.check_other_store(waiver)

        if live:
            self.assertEqual(self.confirm(self.current, before).status_code, 409)
            self.assertEqual(self.confirm(self.current, without_waiver).status_code, 409)
            confirmed = self.data(self.confirm(self.current, revised))
            self.assertEqual(self.employee_line(confirmed), line)
            self.assertEqual(self.data(self.confirm(self.current, revised))['run_id'], confirmed['run_id'])
        else:
            self.assertEqual(self.confirm(self.current, revised).status_code, 409)
        self.assertFalse(PayrollRefundPerformanceApplication.objects.exists())

        for previous in (first_run, old_run):
            read = self.preview(previous.month)
            self.assertEqual((read['run_id'], read['fingerprint'], read['lines']),
                             (previous.pk, previous.fingerprint, previous.snapshot['lines']))
            self.assertEqual(PayrollRun.objects.get(pk=previous.pk).snapshot, previous.snapshot)

        roi = self.data(self.payroll.get('/api/admin/operating-roi/', {
            'start_date': self.current.isoformat(), 'end_date': self.today.isoformat(),
        }))['operating']
        self.assertEqual((roi['paid_consumption_fen'], roi['refunded_consumption_fen'], roi['net_consumption_fen']),
                         (800, 200, 600))
        self.assertEqual(roi['revenue_review_order_ids'], [])

        next_month = (self.current.replace(day=28) + timedelta(days=4)).replace(day=1)
        with self.on(next_month.replace(day=5)):
            self.assign(next_month)
            after = self.employee_line(self.preview(next_month))
        self.assertEqual(self.performance(after), (0, 0, 1000))
        self.assertNotIn('performance_refund_waivers', after)
        self.assertEqual(after['refund_deduction_plan']['entries'], [])

    def exercise_deferred_waiver(self, *, live):
        colleague, _ = self.staff([])
        with self.on(self.earliest.replace(day=5)):
            first_run, first_closeout = self.close(self.earliest, live=live)
        with self.on(self.earliest.replace(day=6)):
            old_plan_id = self.reenter(first_closeout, live=live)
        with self.on(self.earliest.replace(day=7)):
            old_order, old_debit = self.pay(200, 'deferred-reentry-old-pay')
        with self.on(self.prior.replace(day=5)):
            self.assign(self.prior, account=colleague)
            source_run, closeout = self.close(self.prior, live=live)
        with self.on(self.prior.replace(day=6)):
            new_plan_id = self.reenter(closeout, live=live)
        with self.on(self.prior.replace(day=7)):
            order, debit = self.pay(800, 'deferred-reentry-new-pay')
        self.assertGreater(debit.created_at, closeout.confirmed_at)
        self.assertEqual(timezone.localdate(debit.created_at).replace(day=1), source_run.month)

        with self.on(self.prior.replace(day=8)):
            path = f'/api/admin/orders/{old_order.pk}/refund'
            quote = self.data(self.orders.admin.get(f'{path}-preview/'))
            payload = {'reason': '同月重入后的旧单退款', 'plan_token': quote['plan_token'],
                       'client_request_id': 'deferred-reentry-old-refund'}
            for _ in range(2):
                self.data(self.orders.admin.post(f'{path}/', payload, format='json'))
            refund = old_order.refund_records.get()
            credit = verify_refund_wallet_event(refund)
            self.assertEqual((credit.amount, credit.coin_units_per_coin), (200, 10))
            self.assertGreater(credit.created_at, debit.created_at)
            self.assertEqual(timezone.localdate(credit.created_at).replace(day=1), source_run.month)
            self.assertEqual(old_order.transactions.filter(tx_type=Transaction.TxType.REFUND).count(), 1)
            roi = self.data(self.payroll.get('/api/admin/operating-roi/', {
                'start_date': self.prior.isoformat(), 'end_date': self.prior.replace(day=8).isoformat(),
            }))['operating']
            self.assertEqual((roi['paid_consumption_fen'], roi['refunded_consumption_fen'],
                              roi['net_consumption_fen']), (800, 200, 600))

        with self.on(self.current.replace(day=5)):
            self.assign(self.current)
            self.assign(self.current, account=colleague)
            before = self.preview(self.current)
            self.assertEqual(self.deferred_performance(before), (600, 300, 300, 1300))
            before_other = self.employee_line(before, account=colleague)
            self.assertEqual(before_other['total_fen'], 1300)

            if live:
                recover_separation_performance_waivers.run()
                self.assertEqual(recover_separation_performance_waivers.run(), 0)
            else:
                with transaction.atomic():
                    self.assertEqual(capture_reemployment_refund_waivers(closeout), 1)
                    self.assertEqual(capture_reemployment_refund_waivers(closeout), 0)
            waiver = PayrollReemploymentRefundWaiver.objects.get()
            self.assertEqual((waiver.plan_id, waiver.refund_id, waiver.source_payment_id, waiver.source_run_id,
                              waiver.settlement_id), (old_plan_id, refund.pk, old_debit.pk, source_run.pk, closeout.pk))

            revised = self.preview(self.current)
            self.assertEqual(self.deferred_performance(revised), (800, 400, 400, 1400))
            line = self.employee_line(revised)
            version, = line['reemployment_performance_sources']
            payment_source, refund_source = version['sources']
            self.assertEqual((version['plan_id'], version['original_run_id']), (new_plan_id, source_run.pk))
            self.assertEqual((payment_source['id'], payment_source['order_id'], payment_source['amount_fen']),
                             (debit.pk, order.pk, 800))
            self.assertEqual((refund_source['id'], refund_source['amount_fen'], refund_source['waiver_id']),
                             (refund.pk, -200, waiver.pk))
            self.assertEqual((line['refund_deduction_plan']['deducted_fen'], line['refund_deduction_plan']['entries']),
                             (0, []))
            self.assertEqual(self.employee_line(revised, account=colleague), before_other)

            with transaction.atomic():
                PayrollReemploymentRefundWaiver.objects.filter(pk=waiver.pk).update(source_payment_id=debit.pk)
                self.assertEqual(self.deferred_performance(self.preview(self.current)), (600, 300, 300, 1300))
                transaction.set_rollback(True)
            with transaction.atomic():
                Transaction.objects.filter(pk=debit.pk).update(status=Transaction.Status.FAILED)
                self.assertEqual(self.deferred_performance(self.preview(self.current)), (0, 0, 0, 1000))
                transaction.set_rollback(True)

            if live:
                self.assertEqual(self.confirm(self.current, before).status_code, 409)
            recorded = self.record_run(self.current, revised, live=live)
            if live:
                replay = self.data(self.confirm(self.current, revised))
                self.assertEqual((replay['run_id'], self.employee_line(replay)), (recorded.pk, line))

        for original in (first_run, source_run, recorded):
            read = self.preview(original.month)
            self.assertEqual((read['run_id'], read['fingerprint'], read['lines']),
                             (original.pk, original.fingerprint, original.snapshot['lines']))
        next_month = (self.current.replace(day=28) + timedelta(days=4)).replace(day=1)
        with self.on(next_month.replace(day=5)):
            self.assign(next_month)
            after = self.employee_line(self.preview(next_month))
        self.assertEqual((after['total_fen'], after['reemployment_performance_sources']), (1000, []))
        self.assertFalse(PayrollRefundPerformanceApplication.objects.filter(
            adjustment__account=self.employee, adjustment__refund=refund).exists())

    def exercise_confirmed_reentry_waiver(self, *, live):
        colleague, _ = self.staff([])
        with self.on(self.earliest.replace(day=5)):
            _, first_closeout = self.close(self.earliest, live=live)
        with self.on(self.earliest.replace(day=6)):
            old_plan_id = self.reenter(first_closeout, live=live)
        with self.on(self.earliest.replace(day=7)):
            old_order, old_debit = self.pay(200, 'confirmed-reentry-old-pay')
        with self.on(self.prior.replace(day=5)):
            old_run, closeout = self.close(self.prior, live=live)

        with self.on(self.current.replace(day=5)):
            self.reenter(closeout, live=live)
            self.assign(self.current)
            self.assign(self.current, account=colleague)
            _, new_debit = self.pay(800, 'confirmed-reentry-new-pay')
        with self.on(self.current.replace(day=6)):
            preview = self.preview(self.current)
            self.assertEqual(self.performance(self.employee_line(preview)), (800, 400, 1400))
            confirmed = self.record_run(self.current, preview, live=live)

        with self.on(self.current.replace(day=7)):
            path = f'/api/admin/orders/{old_order.pk}/refund'
            quote = self.data(self.orders.admin.get(f'{path}-preview/'))
            payload = {'reason': '已确认重入工资后的旧单退款', 'plan_token': quote['plan_token'],
                       'client_request_id': 'confirmed-reentry-old-refund'}
            for _ in range(2):
                self.data(self.orders.admin.post(f'{path}/', payload, format='json'))
            refund = old_order.refund_records.get()
            credit = verify_refund_wallet_event(refund)
            self.assertEqual((credit.amount, credit.coin_units_per_coin), (200, 10))
            self.assertGreater(credit.created_at, confirmed.confirmed_at)
            self.assertEqual(timezone.localdate(credit.created_at).replace(day=1), self.current)
            self.assertEqual(old_order.transactions.filter(tx_type=Transaction.TxType.REFUND).count(), 1)

        following = (self.current.replace(day=28) + timedelta(days=4)).replace(day=1)
        with self.on(following.replace(day=5)):
            self.assign(following)
            self.assign(following, account=colleague)
            pending = self.preview(following)
            pending_employee = self.employee_line(pending)
            pending_other = self.employee_line(pending, account=colleague)
            entry = {'kind': 'PERFORMANCE', 'original_run_id': confirmed.pk, 'refund_id': refund.pk,
                     'refund_origin': 'ORDER', 'activity_id': None, 'amount_fen': 100, 'waived_fen': 0}
            for line in (pending_employee, pending_other):
                self.assertEqual((line['total_fen'], line['refund_deduction_plan']['entries']), (900, [entry]))

            if live:
                self.assertEqual((recover_separation_performance_waivers.run(), recover_separation_performance_waivers.run()), (1, 0))
            else:
                with transaction.atomic():
                    self.assertEqual(capture_reemployment_refund_waivers(closeout), 1)
                    self.assertEqual(capture_reemployment_refund_waivers(closeout), 0)
            waiver = PayrollReemploymentRefundWaiver.objects.get()
            self.assertEqual((waiver.settlement_id, waiver.refund_id, waiver.source_run_id, waiver.plan_id,
                              waiver.source_payment_id), (closeout.pk, refund.pk, old_run.pk, old_plan_id, old_debit.pk))
            for bad_proof in ({'source_payment_id': new_debit.pk}, {'settlement_id': first_closeout.pk},
                              {'created_at': timezone.now() + timedelta(days=1)}):
                with self.subTest(bad_proof=bad_proof), transaction.atomic():
                    PayrollReemploymentRefundWaiver.objects.filter(pk=waiver.pk).update(**bad_proof)
                    self.assertEqual(self.employee_line(self.preview(following)), pending_employee)
                    transaction.set_rollback(True)

            revised = self.preview(following)
            employee = self.employee_line(revised)
            self.assertEqual((employee['total_fen'], employee['refund_deduction_plan']['deducted_fen'],
                              employee['refund_deduction_plan']['entries']), (1000, 0, []))
            self.assertEqual(self.employee_line(revised, account=colleague), pending_other)

            with transaction.atomic():
                # Preserve earlier adjustment records for the existing append-only correction.
                prior = PayrollRefundPerformanceAdjustment.objects.create(
                    account=self.employee, original_run=confirmed, refund=refund,
                    before_fen=400, after_fen=300, amount_fen=100,
                )
                correction = self.employee_line(self.preview(following))['refund_deduction_plan']
                revision, = correction['performance_revisions']
                self.assertEqual((correction['deducted_fen'], revision['adjustment_id'], revision['corrected_amount_fen']),
                                 (0, prior.pk, 0))
                transaction.set_rollback(True)

            if live:
                self.assertEqual(self.confirm(following, pending).status_code, 409)
            new_run = self.record_run(following, revised, live=live)
            if live:
                for run in (confirmed, new_run):
                    replay = self.data(self.confirm(run.month, {'fingerprint': run.fingerprint}))
                    self.assertEqual((replay['run_id'], replay['fingerprint'], replay['lines']),
                                     (run.pk, run.fingerprint, run.snapshot['lines']))
                applied, = PayrollRefundPerformanceApplication.objects.filter(adjustment__refund=refund)
                self.assertEqual((applied.adjustment.account_id, applied.run_id, applied.amount_fen),
                                 (colleague.pk, new_run.pk, 100))

            for run in (confirmed, new_run):
                history, = self.data(self.payroll.get('/api/admin/payroll/runs/', {
                    'month': run.month.strftime('%Y-%m'),
                }))['list']
                self.assertEqual((history['id'], history['fingerprint'], history['snapshot']),
                                 (run.pk, run.fingerprint, run.snapshot))
            self.assertFalse(PayrollRefundPerformanceAdjustment.objects.filter(
                account=self.employee, original_run=confirmed, refund=refund).exists())
            roi = self.data(self.payroll.get('/api/admin/operating-roi/', {
                'start_date': self.current.isoformat(), 'end_date': self.current.replace(day=7).isoformat(),
            }))['operating']
            self.assertEqual((roi['paid_consumption_fen'], roi['refunded_consumption_fen'],
                              roi['net_consumption_fen']), (800, 200, 600))

    def deferred_performance(self, preview):
        line = self.employee_line(preview)
        version, = line['reemployment_performance_sources']
        return version['basis_fen'], version['performance_fen'], version['applied_fen'], line['total_fen']

    def check_other_store(self, waiver):
        if self.other_store is None:
            return
        path = '/api/admin/payroll/preview/'
        query = {'month': self.current.strftime('%Y-%m')}
        self.assertNotEqual(self.payroll.get(path, query, HTTP_HOST='xa.esports.club').status_code, 200)
        with store_context(self.other_store):
            reader = staff_client(['salary:view'])
            response = reader.get(path, query)
            self.assertEqual((response.status_code, response['X-Store-Slug']), (200, 'xinan'), response.data)
            self.assertEqual(response.data['data']['lines'], [])
            self.assertFalse(PayrollReemploymentRefundWaiver.objects.filter(pk=waiver.pk).exists())

    def employee_line(self, preview, *, account=None):
        account_id = (account or self.employee).pk
        return next(line for line in preview['lines'] if line['account'] == account_id)

    @staticmethod
    def performance(line):
        return line['performance_basis_fen'], line['performance_fen'], line['total_fen']

    @skipUnless(connection.vendor == 'sqlite', 'SQLite preview with historical employment fixtures')
    def test_preview_and_roi_with_prior_cycle_waiver(self):
        self.exercise(live=False)

    @skipUnless(connection.vendor == 'mysql', 'Real payroll confirmation and reemployment require MySQL')
    def test_live_reentry_preview_and_confirmation(self):
        self.exercise(live=True)

    @skipUnless(connection.vendor == 'sqlite', 'SQLite preview with historical employment fixtures')
    def test_deferred_reentry_preview_with_prior_cycle_waiver(self):
        self.exercise_deferred_waiver(live=False)

    @skipUnless(connection.vendor == 'mysql', 'Real payroll confirmation and reemployment require MySQL')
    def test_live_deferred_reentry_preview_and_confirmation(self):
        self.exercise_deferred_waiver(live=True)

    @skipUnless(connection.vendor == 'sqlite', 'SQLite preview with historical employment fixtures')
    def test_confirmed_reentry_preview_with_prior_cycle_waiver(self):
        self.exercise_confirmed_reentry_waiver(live=False)

    @skipUnless(connection.vendor == 'mysql', 'Real payroll confirmation and reemployment require MySQL')
    def test_live_confirmed_reentry_and_next_month_waiver(self):
        self.exercise_confirmed_reentry_waiver(live=True)
