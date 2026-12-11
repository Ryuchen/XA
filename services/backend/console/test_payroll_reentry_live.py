from datetime import datetime, time, timedelta, timezone as datetime_timezone
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_settlement_time, require_disposable_mysql
from console.dictionary_models import BusinessDictionaryItem
from console.payroll_calculation import aftersale_cycles, fingerprint, plan_snapshot
from console.payroll_models import (
    PayrollEventBarrier, PayrollReemployment, PayrollReemploymentPlan, PayrollReemploymentRefundWaiver,
    PayrollRefundPerformanceAdjustment, PayrollRefundPerformanceApplication,
    PayrollRun, PayrollSeparationSettlement, SalaryActivity, SalaryPlan,
)
from console.payroll_reemployment_refund_waiver import capture_reemployment_refund_waivers
from console.payroll_refund_performance import verify_refund_wallet_event
from console.tasks import recover_separation_performance_waivers
from orders.models import AfterSale, Order
from orders.tests import test_service_funding_api as funding_fixture
from orders.tests.factories import make_console_user
from orders.tests.test_addon_configuration import staff_client
from stores.context import current_store, store_context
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
        from engagement.models import ClubOperationConfig
        ClubOperationConfig.objects.get_or_create(pk=1)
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
        self.today = timezone.localdate()
        self.current = self.today.replace(day=1)
        self.prior = (self.current - timedelta(days=1)).replace(day=1)
        self.earliest = (self.prior - timedelta(days=1)).replace(day=1)
        self.prepare_store('sl.esports.club')

    def prepare_store(self, buyer_host):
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
        self.orders = funding_fixture.ServiceFundingApiTest(
            methodName='test_real_quote_payment_and_full_refund_restore_sources')
        self.orders.setUp()
        self.orders.boss.defaults['HTTP_HOST'] = buyer_host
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
        with override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True):
            preview = self.preview(month)
        self.assertTrue(preview['can_confirm'], preview['warnings'])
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

    def exercise(self, *, live, late_addon=None):
        self.plan.aftersale_fee_fen = 75
        self.plan.save(update_fields=['aftersale_fee_fen'])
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
        current_order, current_debit = self.pay(800, 'reentry-live-current-pay')
        before = self.preview(self.current)
        self.assertEqual(self.performance(self.employee_line(before)), (800, 400, 1400))

        path = f'/api/admin/orders/{old_order.pk}/refund'
        quote = self.data(self.orders.admin.get(f'{path}-preview/'))
        payload = {'reason': '原任职周期订单退款', 'plan_token': quote['plan_token'],
                   'client_request_id': 'reentry-live-old-refund'}
        self.orders.wallet.refresh_from_db()
        balance_before = self.orders.wallet.balance
        refund_response = self.data(self.orders.admin.post(f'{path}/', payload, format='json'))
        refund = old_order.refund_records.get(client_request_id=payload['client_request_id'])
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
        if current_store().slug == 'shenglang':
            self.check_other_store(waiver)

        if live:
            self.assertEqual(self.confirm(self.current, before).status_code, 409)
            self.assertEqual(self.confirm(self.current, without_waiver).status_code, 409)
            confirmed = self.data(self.confirm(self.current, revised))
            self.assertEqual(self.employee_line(confirmed), line)
            self.assertEqual(confirmed['fingerprint'], revised['fingerprint'])
        else:
            self.assertEqual(self.confirm(self.current, revised).status_code, 409)
            # Only the MySQL event lock is substituted in the SQLite receipt check.
            self.enterContext(override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True))
            self.enterContext(patch('console.payroll_event_barrier._acquire'))
            revised = self.preview(self.current)
            confirmed = self.data(self.confirm(self.current, revised))
        self.assertFalse(PayrollRefundPerformanceApplication.objects.exists())

        for previous in (first_run, old_run):
            read = self.preview(previous.month)
            self.assertEqual((read['run_id'], read['fingerprint'], read['lines']),
                             (previous.pk, previous.fingerprint, previous.snapshot['lines']))
            self.assertEqual(PayrollRun.objects.get(pk=previous.pk).snapshot, previous.snapshot)

        replay = self.data(self.orders.admin.post(f'{path}/', payload, format='json'))
        self.assertEqual((refund_response['id'], replay['id']), (old_order.pk, old_order.pk))
        refund_after_retry = old_order.refund_records.get()
        self.assertEqual((refund_after_retry.pk, verify_refund_wallet_event(refund_after_retry).pk),
                         (refund.pk, credit.pk))
        self.assertEqual(old_order.transactions.filter(tx_type=Transaction.TxType.REFUND).count(), 1)
        self.orders.wallet.refresh_from_db()
        self.assertEqual(self.orders.wallet.balance, balance_before + 200)
        self.assertEqual(list(PayrollReemploymentRefundWaiver.objects.values_list('pk', flat=True)), [waiver.pk])
        if live:
            self.assertEqual(self.data(self.confirm(self.current, revised)), confirmed)
            run = PayrollRun.objects.get(month=self.current)
            self.assertEqual((run.pk, run.fingerprint, self.employee_line(run.snapshot)),
                             (confirmed['run_id'], revised['fingerprint'], line))

        roi_response = self.payroll.get('/api/admin/operating-roi/', {
            'start_date': self.current.isoformat(), 'end_date': self.today.isoformat(),
        })
        self.assertEqual(roi_response['X-Store-Slug'], current_store().slug)
        roi = self.data(roi_response)['operating']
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

        if late_addon:
            with override_settings(
                ADDON_PAYMENT_INTERNAL_TESTING=True, ADDON_REFUND_EXECUTION_INTERNAL_TESTING=True,
                BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=False,
            ):
                return late_addon(run, next_month, colleague)

        with patch('django.utils.timezone.now', return_value=current_debit.created_at):
            case = AfterSale.objects.create(order=current_order, account=self.orders.account,
                reason='另一原单的已完成售后', status='RESOLVED', resolved_at=current_debit.created_at)
        cycle, = aftersale_cycles(case)
        payload = {'kind': 'AFTERSALE', 'account': self.employee.pk, 'source_id': case.pk,
                   'cycle_key': cycle['cycle_key'], 'reason': '迟核原月售后',
                   'client_request_id': 'reentry-late-aftersale'}
        activity_url = '/api/admin/salary-activities/'
        recognition_at = timezone.make_aware(datetime.combine(next_month.replace(day=5), time(12)))
        with patch('django.utils.timezone.now', return_value=recognition_at.astimezone(datetime_timezone.utc)):
            activity = self.data(self.payroll.post(activity_url, payload, format='json'), 201)
            self.assertEqual(self.data(self.payroll.post(activity_url, payload, format='json')), activity)
            self.assertEqual(self.payroll.post(activity_url, {
                **payload, 'client_request_id': 'reentry-late-aftersale-again',
            }, format='json').status_code, 409)
            self.assertEqual(SalaryActivity.objects.filter(aftersale=case).count(), 1)

            run_count = PayrollRun.objects.count()
            self.assertEqual(self.data(self.confirm(self.current, revised)), confirmed)
            self.assertEqual(PayrollRun.objects.count(), run_count)
            self.assertEqual(PayrollRun.objects.get(pk=confirmed['run_id']).snapshot, revised)
            self.assertFalse(PayrollRefundPerformanceApplication.objects.exists())

            following = self.data(self.confirm(next_month, self.preview(next_month)))
            following_line = self.employee_line(following)
            adjustment, = following_line['late_adjustments']
            self.assertEqual((adjustment['activity_id'], adjustment['source_key'], adjustment['original_run_id'],
                              adjustment['amount_fen'], following_line['total_fen']),
                             (activity['id'], activity['source_key'], confirmed['run_id'], 75, 1075))
            self.assertEqual(self.data(self.confirm(next_month, following)), following)

    def post_late_addon_refund(self, original, *, refund_at=None):
        from engagement.models import PointFundingLot
        from orders.models import AfterSale, OrderAddonPayment
        from orders.tests.test_addon_intents import AddonIntentTests
        from console.payroll_refund_performance import verify_addon_refund_wallet_event
        from wallet.services import get_wallet

        slug = current_store().slug
        host = 'sl.esports.club' if slug == 'shenglang' else 'xa.esports.club'
        unit_price = 50 if slug == 'shenglang' else 60
        amount = unit_price * 3
        addon = AddonIntentTests()
        # Reuse the already paid service fixture. Its main order predates the payrolls under test.
        with self.on(self.earliest - timedelta(days=1)):
            addon.setUp()
            addon.client.defaults['HTTP_HOST'] = addon.provider_client.defaults['HTTP_HOST'] = host
            addon.config.condition_mode = 'NONE'
            addon.config.conditions = ''
            addon.config.save(update_fields=['condition_mode', 'conditions'])
            addon.config.price_options.filter(unit='HOUR').update(price=unit_price)
            profile = addon.provider_user.escort_profile
            profile.account = addon.provider
            profile.save(update_fields=['account'])
            wallet = get_wallet(account=addon.boss, user=addon.boss_user)
            wallet.balance = 3000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=addon.boss, source_key='reentry-late-addon-principal',
                                           kind='PREPAID', remaining=3000)
            Transaction.objects.create(wallet=wallet, order=addon.order, tx_type='PAY',
                amount=-addon.order.amount, balance_before=addon.order.amount + 3000, balance_after=3000)

        paid_at = original.confirmed_at + timedelta(minutes=1)
        with mysql_settlement_time(paid_at):
            payload = {**addon.payload, 'request_id': 'reentry-late-addon', 'expected_amount': amount,
                       'gift_balance_amount': 0, 'compensation_balance_amount': 0}
            intent = self.data(addon.client.post(addon.url, payload, format='json'))
            pay_url = f"{addon.url}{intent['id']}/pay/"
            paid = self.data(addon.client.post(pay_url, {}, format='json'))
            self.assertEqual(self.data(addon.client.post(pay_url, {}, format='json'))['payment_id'],
                             paid['payment_id'])

        payment = OrderAddonPayment.objects.get(pk=paid['payment_id'])
        debit = payment.buyer_transaction
        self.assertEqual((debit.amount, debit.balance_after - debit.balance_before, debit.coin_units_per_coin),
                         (-amount, -amount, 10))
        self.assertGreater(debit.created_at, original.confirmed_at)
        with mysql_settlement_time(refund_at or paid_at + timedelta(minutes=1)):
            staff = staff_client(['order:refund'])
            AfterSale.objects.create(order=addon.order, account=addon.boss, reason='晚核加购实退对账',
                                     affected_provider_account_ids=[addon.provider.pk])
            path = f'orders/{addon.order.pk}/addons/payments/{payment.pk}/refund-proposals/'
            proposal = self.data(staff.post(f'/api/admin/{path}', {
                'request_id': 'reentry-late-addon-refund', 'amount_raw': 50,
                'explanation': '按协商原路退回部分实付',
            }, format='json'))
            for participant in (addon.client, addon.provider_client):
                self.data(participant.post(f'/api/orders/{path}{proposal["id"]}/',
                                           {'accepted': True}, format='json'))
            execute = f'/api/admin/{path}{proposal["id"]}/execute/'
            receipt = self.data(staff.post(execute, {}, format='json'))['execution_receipt']
            self.assertEqual(self.data(staff.post(execute, {}, format='json'))['execution_receipt'], receipt)

        refund = payment.refund_records.get()
        credit = verify_addon_refund_wallet_event(refund)
        self.assertEqual((receipt['refund_id'], refund.amount, credit.amount, credit.coin_units_per_coin,
                          credit.balance_before, credit.balance_after),
                         (refund.pk, 50, 50, 10, debit.balance_after, 3000 - amount + 50))
        return payment, refund

    def exercise_late_addon(self, original, next_month, colleague):
        payment, refund = self.post_late_addon_refund(original)
        debit, credit = payment.buyer_transaction, refund.buyer_transaction
        wallet, amount = debit.wallet, -debit.amount
        slug = current_store().slug
        query = {'month': original.month.strftime('%Y-%m')}
        history_url = '/api/admin/payroll/runs/'
        original_replay = self.data(self.confirm(original.month, original.snapshot))
        next_time = timezone.make_aware(datetime.combine(next_month.replace(day=5), time(12)))
        with mysql_settlement_time(next_time.astimezone(original.confirmed_at.tzinfo)):
            self.assign(next_month, account=colleague)
            ready = self.preview(next_month)
            self.assertTrue(ready['can_confirm'], ready['warnings'])
            with transaction.atomic():
                Transaction.objects.filter(pk=debit.pk).update(status='PENDING')
                for response in (
                    self.payroll.get('/api/admin/payroll/preview/', {'month': next_month.strftime('%Y-%m')}),
                    self.confirm(next_month, ready),
                ):
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn('加购实付流水待核对', response.data['msg'])
                    self.assertIsNone(response.data.get('data'))
                self.assertFalse(PayrollRun.objects.filter(month=next_month).exists())
                with patch('console.payroll.calculate_payroll') as calculate:
                    self.assertEqual(self.data(self.confirm(original.month, original.snapshot)), original_replay)
                    history = self.payroll.get(history_url, query)
                calculate.assert_not_called()
                row, = self.data(history)['list']
                self.assertEqual((history['X-Store-Slug'], row['id'], row['fingerprint'], row['snapshot']),
                                 (slug, original.pk, original.fingerprint, original.snapshot))
                transaction.set_rollback(True)

            self.assertEqual(self.preview(next_month), ready)
            confirmed = self.data(self.confirm(next_month, ready))
            line = self.employee_line(confirmed)
            source, = line['late_addon_sources']
            self.assertEqual((source['payment_id'], source['original_run_id'], source['performance_fen'],
                              source['commission_fen'], line['total_fen']),
                             (payment.pk, original.pk, amount // 2, 0, 1000 + (amount - 50) // 2))
            self.assertEqual(self.data(self.confirm(next_month, ready)), confirmed)
            self.assertCountEqual(PayrollRefundPerformanceApplication.objects.values_list(
                'adjustment__account_id', 'adjustment__addon_refund_id', 'adjustment__original_run_id',
                'run_id', 'amount_fen'), [
                    (account.pk, refund.pk, original.pk, confirmed['run_id'], 25)
                    for account in (self.employee, colleague)
                ])

        following = (next_month.replace(day=28) + timedelta(days=4)).replace(day=1)
        with self.on(following.replace(day=5)):
            self.assign(following)
            line = self.employee_line(self.preview(following))
            self.assertEqual((line['late_addon_sources'], line['refund_deduction_plan']['entries'], line['total_fen']),
                             ([], [], 1000))
        self.assertEqual(PayrollRun.objects.get(pk=original.pk).snapshot, original.snapshot)
        self.assertEqual(self.employee_line(original.snapshot)['total_fen'], 1400)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 3000 - amount + 50)
        self.assertEqual(list(wallet.transactions.filter(order__isnull=True).order_by('pk')
                              .values_list('pk', flat=True)), [debit.pk, credit.pk])
        return confirmed

    @skipUnless(connection.vendor == 'mysql', 'Requires registered MySQL payroll and payment locks')
    def test_confirmed_waiver_retained_with_late_addon_refund(self):
        from datetime import UTC

        if self.other_store is None:
            self.skipTest('Requires two registered store databases')
        self.today = self.current.replace(day=10)
        primary_client = self.payroll
        confirmation_time = timezone.make_aware(datetime.combine(self.today, time(12))).astimezone(UTC)
        with patch('django.utils.timezone.now', return_value=confirmation_time):
            primary = self.exercise(live=True, late_addon=self.exercise_late_addon)
            with store_context(self.other_store):
                self.prepare_store('xa.esports.club')
                secondary = self.exercise(live=True, late_addon=self.exercise_late_addon)
                denied = primary_client.get('/api/admin/payroll/runs/', HTTP_HOST='xa.esports.club')
                self.assertEqual(denied.status_code, 401, denied.content)
        for client, slug, confirmed in (
            (primary_client, 'shenglang', primary), (self.payroll, 'xinan', secondary),
        ):
            response = client.get('/api/admin/payroll/runs/', {'month': confirmed['month']})
            row, = self.data(response)['list']
            self.assertEqual((response['X-Store-Slug'], row['id'], row['fingerprint']),
                             (slug, confirmed['run_id'], confirmed['fingerprint']))
        self.assertNotEqual(primary['fingerprint'], secondary['fingerprint'])

    def exercise_cross_month_addon_roi(self, original, next_month, colleague):
        def instant(day):
            return timezone.make_aware(datetime.combine(day, time(12))).astimezone(original.confirmed_at.tzinfo)

        refund_day = next_month.replace(day=2)
        payment, refund = self.post_late_addon_refund(original, refund_at=instant(refund_day))
        debit, credit = payment.buyer_transaction, refund.buyer_transaction
        paid_day = timezone.localdate(debit.created_at)
        self.assertEqual(paid_day.replace(day=1), original.month)
        self.assertEqual(timezone.localdate(credit.created_at), refund_day)
        amount = -debit.amount
        self.assertEqual((amount, credit.amount), (150 if current_store().slug == 'shenglang' else 180, 50))

        with mysql_settlement_time(instant(next_month.replace(day=5))):
            self.assign(next_month, account=colleague)
            preview = self.preview(next_month)
            self.assertTrue(preview['can_confirm'], preview['warnings'])
            current = self.data(self.confirm(next_month, preview))
            line = self.employee_line(current)
            late, = line['late_addon_sources']
            self.assertEqual((late['original_run_id'], late['payment_id'], late['performance_fen'],
                              *self.performance(line)),
                             (original.pk, payment.pk, amount // 2, -50, 0, 1000 + amount // 2))
            self.assertFalse(PayrollRefundPerformanceApplication.objects.filter(
                adjustment__addon_refund=refund).exists())
            self.assertEqual(self.data(self.confirm(next_month, preview)), current)
            self.assertEqual(PayrollRun.objects.get(pk=original.pk).snapshot, original.snapshot)
            self.assertEqual(self.employee_line(original.snapshot)['total_fen'], 1400)
        wallet = debit.wallet
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 3000 - amount + 50)
        self.assertEqual(list(wallet.transactions.filter(order__isnull=True).order_by('pk')
                              .values_list('pk', flat=True)), [debit.pk, credit.pk])
        return original, current, payment, refund

    def test_operating_revenue_keeps_late_addon_payment_and_refund_in_their_own_months(self):
        from datetime import UTC

        if self.other_store is None:
            self.skipTest('Requires two isolated store databases')
        if connection.vendor == 'sqlite':
            # Keep the real API and wallet postings while substituting the MySQL-only event lock and clock.
            self.enterContext(override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True))
            self.enterContext(patch('console.payroll_event_barrier._acquire'))
            self.enterContext(patch(f'{__name__}.mysql_settlement_time', side_effect=lambda instant: patch(
                'django.utils.timezone.now', return_value=instant)))
        self.today = self.current.replace(day=10)
        # Django normalizes stored confirmation timestamps to UTC on reload.
        confirmation_time = timezone.make_aware(datetime.combine(self.today, time(12))).astimezone(UTC)
        primary_client = self.payroll
        with patch('django.utils.timezone.now', return_value=confirmation_time):
            primary = self.exercise(live=True, late_addon=self.exercise_cross_month_addon_roi)
            with store_context(self.other_store):
                self.prepare_store('xa.esports.club')
                secondary = self.exercise(live=True, late_addon=self.exercise_cross_month_addon_roi)

        roi_url = '/api/admin/operating-roi/'

        def read_periods(client, slug, fixture):
            original, _, _, refund = fixture
            refund_day = timezone.localdate(refund.buyer_transaction.created_at)
            refund_month = refund_day.replace(day=1)
            following = (refund_month.replace(day=28) + timedelta(days=4)).replace(day=1)
            periods = ((original.month, refund_month - timedelta(days=1)),
                       (refund_month, following - timedelta(days=1)))
            with self.on(refund_day + timedelta(days=5)):
                rows = []
                for start, end in periods:
                    response = client.get(roi_url, {'start_date': start.isoformat(), 'end_date': end.isoformat()})
                    self.assertEqual(response['X-Store-Slug'], slug)
                    result = self.data(response)['operating']
                    rows.append((result['paid_consumption_fen'], result['refunded_consumption_fen'],
                                 result['net_consumption_fen'], result['salary_cost_fen'],
                                 result['revenue_review_order_ids']))
                return rows

        def replay(client, fixture, original_receipt):
            original, confirmed, _, _ = fixture
            for receipt in (original_receipt, confirmed):
                query = {'month': receipt['month']}
                response = client.post(self.confirm_url, {**query, 'fingerprint': receipt['fingerprint']},
                                       format='json')
                self.assertEqual(self.data(response), receipt)
                row, = self.data(client.get('/api/admin/payroll/runs/', query))['list']
                self.assertEqual((row['id'], row['fingerprint']),
                                 (receipt['run_id'], receipt['fingerprint']))
                if row['id'] == original.pk:
                    self.assertEqual(row['snapshot'], original.snapshot)

        original, _, payment, refund = primary
        original_receipt = self.data(primary_client.post(self.confirm_url, {
            'month': original.month.strftime('%Y-%m'), 'fingerprint': original.fingerprint,
        }, format='json'))
        primary_reports = [(950, 200, 750, 2700, []), (0, 50, -50, 2150, [])]
        secondary_reports = [(980, 200, 780, 2700, []), (0, 50, -50, 2180, [])]
        self.assertEqual(read_periods(primary_client, 'shenglang', primary), primary_reports)
        self.assertEqual(read_periods(self.payroll, 'xinan', secondary), secondary_reports)
        debit = payment.buyer_transaction
        order_id = payment.intent.order_id
        run_count = PayrollRun.objects.count()
        with transaction.atomic():
            Transaction.objects.filter(pk=debit.pk).update(balance_after=debit.balance_after + 1)
            self.assertEqual(read_periods(primary_client, 'shenglang', primary),
                             [(None, None, None, 2700, [order_id]), (None, None, None, 2150, [order_id])])
            replay(primary_client, primary, original_receipt)
            self.assertEqual(read_periods(self.payroll, 'xinan', secondary), secondary_reports)
            transaction.set_rollback(True)

        self.assertEqual(read_periods(primary_client, 'shenglang', primary), primary_reports)
        replay(primary_client, primary, original_receipt)
        self.assertEqual(PayrollRun.objects.count(), run_count)
        self.assertEqual(list(debit.wallet.transactions.filter(order__isnull=True).order_by('pk')
                              .values_list('pk', flat=True)), [debit.pk, refund.buyer_transaction_id])
        self.assertEqual(primary_client.get(roi_url, {
            'start_date': original.month.isoformat(),
            'end_date': timezone.localdate(refund.buyer_transaction.created_at).isoformat(),
        }, HTTP_HOST='xa.esports.club').status_code, 401)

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

    def test_corrupt_confirmed_payroll_requires_review_and_recovers_original_receipt(self):
        from console.payroll_models import PayrollRefundWriteOff, PayrollPerformanceSeparationWaiver

        if connection.vendor == 'sqlite':
            self.enterContext(override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True))
            self.enterContext(patch('console.payroll_event_barrier._acquire'))
        self.plan.base_fen = 1400
        self.plan.save(update_fields=['base_fen'])
        self.assign(self.prior)
        previous = self.data(self.confirm(self.prior, self.preview(self.prior)))
        self.assign(self.current)
        confirmed = self.data(self.confirm(self.current, self.preview(self.current)))
        run = PayrollRun.objects.get(pk=confirmed['run_id'])
        self.assertEqual(self.employee_line(confirmed)['total_fen'], 1400)
        self.employee.is_active = False
        self.employee.save(update_fields=['is_active'])

        payload = {'run_id': run.pk, 'account_id': self.employee.pk, 'settled_fen': 1400,
                   'reference': '隔离验证原凭证', 'all_wages_settled': True}
        preview_url = '/api/admin/payroll/preview/'
        history_url = '/api/admin/payroll/runs/'
        month = {'month': confirmed['month']}
        bad_amount = {**run.snapshot, 'lines': [{**run.snapshot['lines'][0], 'total_fen': 7777}]}
        corruptions = (
            ('amount', bad_amount, run.fingerprint, 7777),
            ('month', {**run.snapshot, 'month': previous['month']}, None, 1400),
            ('duplicate account', {**run.snapshot, 'lines': run.snapshot['lines'] * 2}, None, 1400),
        )
        if self.other_store:
            with store_context(self.other_store):
                other_actor, _ = self.staff(['salary:view'])
                other_snapshot = {'month': confirmed['month'], 'can_confirm': True,
                                  'lines': [{'account': other_actor.pk, 'total_fen': 2500}]}
                other_digest = fingerprint(other_snapshot)
                other_snapshot['fingerprint'] = other_digest
                PayrollRun.objects.create(pk=run.pk, month=self.current, confirmed_by=other_actor,
                                          fingerprint=other_digest, snapshot=other_snapshot)
                other_reader = APIClient(HTTP_HOST='admin.esports.club',
                    HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(other_actor)[0])

        for reason, damaged, digest, supplied_amount in corruptions:
            with self.subTest(reason=reason):
                if digest is None:
                    digest = fingerprint({key: value for key, value in damaged.items() if key != 'fingerprint'})
                damaged['fingerprint'] = digest
                PayrollRun.objects.filter(pk=run.pk).update(snapshot=damaged, fingerprint=digest)

                for response in (self.payroll.get(preview_url, month),
                                 self.confirm(self.current, {'fingerprint': digest})):
                    self.assertEqual(response.status_code, 409, response.data)
                    self.assertIn('快照待核对', response.data['msg'])
                    self.assertNotIn('data', response.data)
                bad_row, good_row = self.data(self.payroll.get(history_url))['list']
                self.assertEqual((bad_row['id'], bad_row['snapshot']), (run.pk, None))
                self.assertIn('快照待核对', bad_row['warnings'][0])
                self.assertEqual((good_row['id'], good_row['snapshot']),
                                 (previous['run_id'], PayrollRun.objects.get(pk=previous['run_id']).snapshot))
                response = self.payroll.post(self.closeout_url, {**payload, 'settled_fen': supplied_amount},
                                             format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('快照待核对', response.data['msg'])
                self.assertEqual(PayrollRun.objects.count(), 2)
                self.assertEqual(PayrollRun.objects.get(pk=run.pk).snapshot, damaged)
                for model in (PayrollSeparationSettlement, PayrollRefundWriteOff,
                              PayrollPerformanceSeparationWaiver, PayrollRefundPerformanceApplication):
                    self.assertFalse(model.objects.exists())
                if self.other_store:
                    with store_context(self.other_store):
                        row, = self.data(other_reader.get(history_url, month))['list']
                        self.assertEqual((row['id'], row['snapshot']), (run.pk, other_snapshot))

        PayrollRun.objects.filter(pk=run.pk).update(snapshot=run.snapshot, fingerprint=run.fingerprint)
        prior_run = PayrollRun.objects.get(pk=previous['run_id'])
        PayrollRun.objects.filter(pk=prior_run.pk).update(snapshot={})
        response = self.payroll.post(self.closeout_url, payload, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('快照待核对', response.data['msg'])
        self.assertFalse(PayrollSeparationSettlement.objects.exists())
        PayrollRun.objects.filter(pk=prior_run.pk).update(snapshot=prior_run.snapshot)
        self.assertEqual(self.preview(self.current), confirmed)
        self.assertEqual(self.data(self.confirm(self.current, confirmed)), confirmed)
        row, = self.data(self.payroll.get(history_url, month))['list']
        self.assertEqual((row['id'], row['snapshot']), (run.pk, run.snapshot))
        receipt = self.data(self.payroll.post(self.closeout_url, payload, format='json'))
        self.assertEqual((receipt['final_run_id'], receipt['settled_fen']), (run.pk, 1400))
        self.assertEqual(self.data(self.payroll.post(self.closeout_url, payload, format='json')), receipt)
        self.assertEqual(PayrollSeparationSettlement.objects.count(), 1)

    def test_separation_list_keeps_valid_rows_and_original_receipts(self):
        if self.other_store is None:
            self.skipTest('Requires two registered store databases')

        def record(month, changes, *, employee, operator, reference, settlement_id=None):
            line = {'account': employee.pk, 'account_name': '原月姓名', 'total_fen': 1000}
            snapshot = {'month': month.strftime('%Y-%m'), 'can_confirm': True, 'lines': [line]}
            snapshot = changes(snapshot, line)
            digest = fingerprint(snapshot)
            if isinstance(snapshot, dict):
                snapshot['fingerprint'] = digest
            run = PayrollRun.objects.create(month=month, fingerprint=digest, snapshot=snapshot,
                                            confirmed_by=operator)
            return PayrollSeparationSettlement.objects.create(
                pk=settlement_id, account=employee, final_run=run, settled_fen=1000,
                reference=reference, note=f'{reference}审批说明', confirmed_by=operator)

        original = record(self.current, lambda snapshot, line: snapshot, employee=self.employee,
                          operator=self.operator, reference='声浪原线下凭证')
        corruptions = {
            '非对象快照': lambda snapshot, line: [snapshot],
            '空明细': lambda snapshot, line: {**snapshot, 'lines': None},
            '混入非对象': lambda snapshot, line: {**snapshot, 'lines': [None, line]},
            '找不到原员工': lambda snapshot, line: {**snapshot, 'lines': [{**line, 'account': self.employee.pk + 1}]},
            '字符串员工号': lambda snapshot, line: {**snapshot, 'lines': [{**line, 'account': str(self.employee.pk)}]},
            '浮点员工号': lambda snapshot, line: {**snapshot, 'lines': [{**line, 'account': float(self.employee.pk)}]},
            '布尔员工号': lambda snapshot, line: {**snapshot, 'lines': [{**line, 'account': True}, line]},
            '重复员工号': lambda snapshot, line: {**snapshot, 'lines': [line, line]},
            '非文本姓名': lambda snapshot, line: {**snapshot, 'lines': [{**line, 'account_name': {'bad': 'name'}}]},
            '错误月份': lambda snapshot, line: {**snapshot, 'month': self.current.strftime('%Y-%m')},
        }
        broken = []
        month = self.current
        for reason, changes in corruptions.items():
            month = (month - timedelta(days=1)).replace(day=1)
            broken.append(record(month, changes, employee=self.employee, operator=self.operator, reference=reason))
        month = (month - timedelta(days=1)).replace(day=1)
        changed = record(month, lambda snapshot, line: snapshot, employee=self.employee,
                         operator=self.operator, reference='指纹失配')
        snapshot = changed.final_run.snapshot
        snapshot['lines'][0]['account_name'] = '快照被改写'
        PayrollRun.objects.filter(pk=changed.final_run_id).update(snapshot=snapshot)
        broken.append(changed)
        self.employee.nickname = '重入后的名称'
        self.employee.save(update_fields=['nickname'])

        def assert_receipt(item, stored, name):
            self.assertEqual(
                (item['id'], item['account_id'], item['account_name'], item['final_run_id'], item['settled_fen'],
                 item['reference'], item['note'], item['confirmed_by_id']),
                (stored.pk, stored.account_id, name, stored.final_run_id, stored.settled_fen,
                 stored.reference, stored.note, stored.confirmed_by_id),
            )

        query = {'kind': 'settlements', 'state': 'all'}
        reader = staff_client(['salary:view'])
        rows = self.data(reader.get(self.closeout_url, query))['list']
        self.assertEqual(len(rows), len(broken) + 1)
        assert_receipt(rows[0], original, '原月姓名')
        for item, stored in zip(rows[1:], broken, strict=True):
            with self.subTest(reference=stored.reference):
                assert_receipt(item, stored, None)

        with store_context(self.other_store):
            employee, _ = self.staff([])
            operator, _ = self.staff(['salary:view'])
            other = record(self.current, lambda snapshot, line: {
                **snapshot, 'lines': [{**line, 'account_name': '兴安原姓名'}],
            }, employee=employee, operator=operator, reference='兴安原线下凭证', settlement_id=original.pk)
            other_reader = staff_client(['salary:view'])
            by_id = {'kind': 'settlements', 'settlement_id': original.pk}
            other_row, = self.data(other_reader.get(self.closeout_url, by_id))['list']
            assert_receipt(other_row, other, '兴安原姓名')
        original_row, = self.data(reader.get(self.closeout_url, by_id))['list']
        assert_receipt(original_row, original, '原月姓名')

    def test_reads_original_separation_after_reemployment_and_late_addon(self):
        from console.models import AdminAuditLog
        from engagement.models import PointFundingLot
        from orders.tests.test_addon_intents import AddonIntentTests
        from stores.closure_obligations import _read_payroll
        from wallet.services import get_wallet

        if connection.vendor == 'sqlite':
            # SQLite substitutes the MySQL event lock only. The API still records the audit.
            self.enterContext(override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True))
            self.enterContext(patch('console.payroll_event_barrier._acquire'))
        self.plan.target_fen = 12500
        self.plan.save(update_fields=['target_fen'])
        with self.on(self.prior.replace(day=5)):
            old_run, closeout = self.close(self.prior, live=True)
        with self.on(self.prior.replace(day=6)):
            plan_id = self.reenter(closeout, live=True)

        purchase_day = self.prior.replace(day=7)
        purchase_at = timezone.make_aware(datetime.combine(purchase_day, time(12)))
        purchase_clock = (mysql_settlement_time(purchase_at) if connection.vendor == 'mysql'
                          else self.on(purchase_day))
        with purchase_clock, override_settings(
                ADDON_PAYMENT_INTERNAL_TESTING=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                ORDINARY_SERVICE_FUNDING_ENABLED=False):
            addon = AddonIntentTests()
            addon.setUp()
            addon.config.condition_mode = 'NONE'
            addon.config.conditions = ''
            addon.config.save(update_fields=['condition_mode', 'conditions'])
            profile = addon.provider_user.escort_profile
            profile.account = addon.provider
            profile.save(update_fields=['account'])
            wallet = get_wallet(account=addon.boss, user=addon.boss_user)
            wallet.balance = 3000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=addon.boss, source_key='late-addon-reentry',
                                           kind='PREPAID', remaining=wallet.balance)
            Transaction.objects.create(wallet=wallet, order=addon.order, tx_type='PAY',
                amount=-addon.order.amount, balance_before=addon.order.amount + wallet.balance,
                balance_after=wallet.balance)
            intent = self.data(addon.client.post(addon.url, {
                **addon.payload, 'gift_balance_amount': 0, 'compensation_balance_amount': 0,
            }, format='json'))
            paid = self.data(addon.client.post(f"{addon.url}{intent['id']}/pay/", {}, format='json'))

        original = self.employee_line(old_run.snapshot)
        self.employee.nickname = '重入后的名称'
        self.employee.save(update_fields=['nickname'])
        self.assign(self.current)
        preview = self.preview(self.current)
        current = self.employee_line(self.data(self.confirm(self.current, preview)))
        version, = current['reemployment_performance_sources']
        source, = (item for item in version['sources'] if item['origin'] == 'ADDON')
        self.assertEqual((current['total_fen'], version['plan_id'], version['original_run_id'],
                          version['applied_fen'], source['id'], source['amount_fen']),
                         (1460, plan_id, old_run.pk, 460, paid['payment_id'], 1500))

        query = {'kind': 'settlements', 'settlement_id': closeout.pk}
        reader = staff_client(['salary:view'])
        row, = self.data(reader.get(self.closeout_url, query))['list']
        self.assertEqual(
            (row['id'], row['account_id'], row['account_name'], row['final_run_id'],
             row['month'], row['settled_fen'], row['reference']),
            (closeout.pk, original['account'], original['account_name'], old_run.pk,
             self.prior.strftime('%Y-%m'), original['total_fen'], closeout.reference),
        )
        self.assertEqual(row['settled_fen'], 1000)
        self.assertIsNotNone(row['reemployment_id'])
        self.assertEqual(self.data(reader.get(self.closeout_url, {'kind': 'settlements'}))['list'], [])
        self.assertEqual(self.data(reader.get(self.closeout_url, {**query, 'settlement_id': closeout.pk + 1}))['list'], [])
        self.assertEqual(staff_client([]).get(self.closeout_url, query).status_code, 403)
        if self.other_store:
            with store_context(self.other_store):
                other_reader = staff_client(['salary:view'])
                self.assertEqual(self.data(other_reader.get(self.closeout_url, query))['list'], [])

        count, facts, _, state = _read_payroll(current_store())
        receipt, = (fact for fact in facts if fact['type'] == 'payroll_separation')
        self.assertEqual((count, state, receipt['id'], receipt['receipt_state'], receipt['settled_fen']),
                         (None, 'UNVERIFIABLE', closeout.pk, 'VERIFIED', 1000))
        with transaction.atomic():
            AdminAuditLog.objects.filter(pk=receipt['audit_id']).update(status_code=400)
            _, facts, _, _ = _read_payroll(current_store())
            receipt, = (fact for fact in facts if fact['type'] == 'payroll_separation')
            self.assertEqual(receipt['receipt_state'], 'REVIEW')
            self.assertNotIn('settled_fen', receipt)
            transaction.set_rollback(True)
        history, = self.data(reader.get('/api/admin/payroll/runs/', {
            'month': self.prior.strftime('%Y-%m'),
        }))['list']
        self.assertEqual((history['id'], history['fingerprint'], history['snapshot']),
                         (old_run.pk, old_run.fingerprint, old_run.snapshot))

    @skipUnless(connection.vendor == 'sqlite', 'SQLite preview with historical employment fixtures')
    def test_preview_and_roi_with_prior_cycle_waiver(self):
        self.exercise(live=False)

    @skipUnless(connection.vendor == 'sqlite', 'Read regression uses isolated payroll fixtures')
    def test_reads_confirmed_reentry_payroll_after_permission_and_cycle_changes(self):
        self.exercise(live=False)
        with (override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True),
              patch('console.payroll_event_barrier._acquire')):
            run = self.record_run(self.current, self.preview(self.current), live=True)
        employee_line = self.employee_line(run.snapshot)
        self.assertEqual(self.performance(employee_line), (800, 400, 1400))
        waiver, = employee_line['performance_refund_waivers']
        self.assertEqual(waiver['amount_fen'], 200)
        url = '/api/admin/payroll/runs/'
        query = {'month': self.current.strftime('%Y-%m')}
        reader, membership = self.staff(['salary:view'])
        client = APIClient(HTTP_HOST='admin.esports.club',
                           HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(reader)[0])
        reader_url = f'/api/admin/admins/{membership.pk}/'
        role = membership.roles.get()

        def history(account_client, store):
            with patch('console.payroll.calculate_payroll') as calculate:
                response = account_client.get(url, query)
            calculate.assert_not_called()
            self.assertEqual(response['X-Store-Slug'], store)
            row, = self.data(response)['list']
            return row

        original = history(client, 'shenglang')
        self.assertEqual((original['id'], original['fingerprint'], original['snapshot'], original['confirmed_at']),
                         (run.pk, run.fingerprint, run.snapshot, run.confirmed_at.isoformat()))
        # Simulate another business cycle for the same payroll subject.
        ClubAccount.objects.filter(pk=self.employee.pk).update(
            business_cycle=self.employee.business_cycle + 1, nickname='另一周期姓名',
        )
        self.employee.refresh_from_db()
        subject = APIClient(HTTP_HOST='admin.esports.club',
                            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.employee)[0])
        self.data(self.membership_operator.patch(reader_url, {'roles': []}, format='json'))
        for unauthorized in (client, subject):
            denied = unauthorized.get(url, query)
            self.assertEqual(denied.status_code, 403, denied.data)
            self.assertIsNone(denied.data.get('data'))
        self.data(self.membership_operator.patch(reader_url, {'roles': [role.pk]}, format='json'))
        self.assertEqual(history(client, 'shenglang'), original)
        self.data(self.membership_operator.patch(self.membership_url, {'roles': [role.pk]}, format='json'))
        self.assertEqual(history(subject, 'shenglang'), original)

        if self.other_store is not None:
            wrong_host = client.get(url, query, HTTP_HOST='xa.esports.club')
            self.assertEqual(wrong_host.status_code, 401, wrong_host.content)
            self.assertIsNone(wrong_host.json().get('data'))
            with store_context(self.other_store), override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True):
                self.prepare_store('xa.esports.club')
                self.assign(self.current)
                other_snapshot = self.preview(self.current)
                other = PayrollRun.objects.create(pk=run.pk, month=self.current, confirmed_by=self.operator,
                                                  fingerprint=other_snapshot['fingerprint'], snapshot=other_snapshot)
                local = history(self.payroll, 'xinan')
                self.assertEqual((local['id'], local['fingerprint'], local['snapshot']),
                                 (run.pk, other.fingerprint, other.snapshot))
                self.assertNotEqual(local['fingerprint'], run.fingerprint)
            self.assertEqual(history(client, 'shenglang'), original)

        persisted = PayrollRun.objects.get(month=run.month)
        self.assertEqual((persisted.pk, persisted.fingerprint, persisted.confirmed_at, persisted.snapshot),
                         (run.pk, run.fingerprint, run.confirmed_at, run.snapshot))

    @skipUnless(connection.vendor == 'mysql', 'Real payroll confirmation and reemployment require MySQL')
    def test_live_reentry_preview_and_confirmation(self):
        with self.subTest(store='shenglang'):
            self.exercise(live=True)
        if self.other_store is not None:
            with self.subTest(store='xinan'), store_context(self.other_store):
                self.prepare_store('xa.esports.club')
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
