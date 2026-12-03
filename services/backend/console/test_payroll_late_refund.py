from contextlib import ExitStack
from datetime import datetime, time, timedelta
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_settlement_time
from console import test_payroll_late_dispatch_precision as payroll_fixture
from console.capacity_config import save_capacity
from console.grab_config import save_grab_window
from console.payroll_models import PayrollRefundApplication, PayrollRefundDeduction, PayrollRun, SalaryActivity
from console.payroll_refund_performance import verify_refund_wallet_event
from orders.grab_clock_contract import TOLERANCE_NS, sample as sample_grab_clock
from orders.grab_round_opening import cutoff_bounds, opening_bounds
from orders.grab_single_flow import resolve
from orders.models import Order, OrderRefund
from orders.tasks import open_committed_grab_order
from orders.tests.factories import make_provider
from orders.tests.test_release_flow import screenshot
from wallet.models import DEFAULT_PASS_DELAY_SECONDS, PASS_DELAY_SECONDS_KEY_PREFIX, PASS_TIER_NONE, SystemConfig
from wallet.services import get_wallet


@override_settings(
    PAYROLL_REFUND_ACCOUNTING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
    LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
    ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
    PRESTART_SCOPE_SNAPSHOT_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
)
class LateDispatchRefundTest(TransactionTestCase):
    databases = payroll_fixture.LateDispatchPrecisionTest.databases
    setUp = payroll_fixture.LateDispatchPrecisionTest.setUp
    activity_url = payroll_fixture.LateDispatchPrecisionTest.activity_url
    data = payroll_fixture.LateDispatchPrecisionTest.data
    assign = payroll_fixture.LateDispatchPrecisionTest.assign
    preview = payroll_fixture.LateDispatchPrecisionTest.preview
    confirm = payroll_fixture.LateDispatchPrecisionTest.confirm
    close = payroll_fixture.LateDispatchPrecisionTest.close

    @staticmethod
    def month_after(month):
        return (month.replace(day=28) + timedelta(days=4)).replace(day=1)

    @staticmethod
    def at(month, day=5):
        return timezone.make_aware(datetime.combine(month.replace(day=day), time(12)))

    def place(self, **confirmation):
        quote = self.dispatch.quote()
        self.assertEqual((quote['amount'], quote['coin_units_per_coin']), (100000, 100))
        result = self.data(self.client.post('/api/admin/orders/dispatch/', {
            **self.dispatch.payload(quote['amount']), 'coin_units_per_coin': 100,
            'client_request_id': 'd68-refund-dispatch', **confirmation,
        }, format='json'))
        order = Order.objects.get(pk=result['id'])
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((order.amount, payment.amount, payment.coin_units_per_coin), (10000, -100000, 100))
        return order, payment

    def record_late(self, order, original, recognition):
        self.data(self.client.patch(f'/api/admin/salary-plans/{self.plan.pk}/', {
            'revision': self.plan.revision, 'dispatch_day_bps': 2000, 'dispatch_night_bps': 2000,
        }, format='json'))
        month = recognition.strftime('%Y-%m')
        assignment = self.assign(month)
        self.assertEqual(assignment['plan_snapshot']['dispatch_day_bps'], 2000)
        payload = {'kind': 'DISPATCH', 'account': self.employee.pk, 'source_id': order.pk,
                   'reason': '补核上期客服派单', 'client_request_id': 'd68-late-dispatch-refund'}
        activity = self.data(self.client.post(self.activity_url, payload, format='json'), 201)
        preview = self.preview(month)
        line, = preview['lines']
        adjustment, = line['late_adjustments']
        self.assertEqual((adjustment['activity_id'], adjustment['original_run_id'], adjustment['rate_bps']),
                         (activity['id'], original.pk, 1000))
        self.assertEqual((adjustment['commission_basis_fen'], line['late_adjustments_fen'], line['total_fen']),
                         (10000, 1000, 2200))
        return payload, activity, preview

    def assert_debit(self, adjustment, payment):
        self.assertEqual((adjustment.get('payment_tx_id'), adjustment.get('paid_at')),
                         (payment.pk, payment.created_at.isoformat()))

    def assert_confirmed_history(self, run):
        month = run.month.strftime('%Y-%m')
        with ExitStack() as stack:
            captured = {alias: stack.enter_context(CaptureQueriesContext(connections[alias]))
                        for alias in sorted(self.databases)}
            response = self.client.get('/api/admin/payroll/runs/', {'month': month})
        saved, = self.data(response)['list']
        self.assertEqual(response['X-Store-Slug'], 'shenglang')
        self.assertEqual((saved['id'], saved['fingerprint'], saved['snapshot']),
                         (run.pk, run.fingerprint, run.snapshot))
        self.assertEqual(datetime.fromisoformat(saved['confirmed_at']), run.confirmed_at)
        self.assertTrue(any(PayrollRun._meta.db_table in row['sql'] for row in captured[run._state.db]))
        allowed = {'SELECT', 'SHOW', 'SET', 'BEGIN', 'START', 'SAVEPOINT', 'RELEASE', 'COMMIT', 'ROLLBACK'}
        for alias, queries in captured.items():
            commands = {row['sql'].split(maxsplit=1)[0].upper() for row in queries}
            self.assertEqual(commands - allowed, set(), alias)

    @skipUnless(connection.vendor == 'sqlite', 'SQLite verifies the original debit in the live registration and preview')
    def test_supplement_snapshot_identifies_exact_debit(self):
        recognition = timezone.localdate().replace(day=1)
        original = (recognition - timedelta(days=1)).replace(day=1)
        with patch('django.utils.timezone.now', return_value=self.at(original, 25)):
            first = self.close(original)
        with patch('django.utils.timezone.now', return_value=self.at(original, 26)):
            order, payment = self.place()
        _, activity, preview = self.record_late(order, first, recognition)
        self.assert_debit(activity['source_snapshot']['late_compensation'], payment)
        self.assert_debit(preview['lines'][0]['late_adjustments'][0], payment)
        self.assert_confirmed_history(first)

    @skipUnless(connection.vendor == 'mysql', 'Precise staff-service refunds and payroll confirmation require MySQL')
    @override_settings(
        GRAB_COMMITTED_OPENING_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
        BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
        SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
        ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
        DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False, NEGOTIATION_PROPOSAL_ENABLED=True,
        NEGOTIATION_REFUND_EXECUTION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True,
    )
    def test_later_precise_partial_refund_only_adjusts_once(self):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        now = timezone.now()
        original = timezone.localdate(now).replace(day=1)
        recognition = self.month_after(original)
        refund_month = self.month_after(recognition)
        with patch('django.utils.timezone.now', return_value=now):
            first = self.close(original)
        self.assertEqual(first.snapshot['lines'][0]['total_fen'], 1200)
        order, payment, player = self.start_staff_order()
        self.assertEqual(order.status, Order.Status.IN_SERVICE)
        self.assertIsNone(order.completed_at)
        self.assertGreater(payment.created_at, first.confirmed_at)
        self.assertEqual(timezone.localdate(payment.created_at).replace(day=1), original)

        with patch('django.utils.timezone.now', return_value=self.at(recognition)):
            payload, activity, preview = self.record_late(order, first, recognition)
            late = self.confirm(recognition.strftime('%Y-%m'), preview['fingerprint'])
        late_run = PayrollRun.objects.get(pk=late['run_id'])

        refund_period = refund_month.strftime('%Y-%m')
        refund_at = self.at(refund_month)
        refund_time_field = OrderRefund._meta.get_field('created_at')
        with mysql_settlement_time(refund_at):
            self.assign(refund_period)
            before = self.preview(refund_period)['lines'][0]
            self.assertEqual((before['total_fen'], before['refund_deduction_plan']['entries']), (1200, []))
            # The field default retains the original clock callable from model import.
            with patch.object(refund_time_field, '_get_default', return_value=refund_at):
                refund = self.refund_staff_order(order, player)
            credit = verify_refund_wallet_event(refund)
            self.assertEqual((refund.created_at, credit.created_at), (refund_at, refund_at))
            self.assertEqual((refund.amount, credit.amount, credit.coin_units_per_coin), (2500, 25000, 100))
            self.assertEqual((credit.wallet_id, credit.balance_after), (payment.wallet_id, payment.balance_after + 25000))
            self.assertEqual(timezone.localdate(credit.created_at).replace(day=1), refund_month)
            self.assertGreater(credit.created_at, late_run.confirmed_at)

            adjusted = self.preview(refund_period)
            deduction = adjusted['lines'][0]['refund_deduction_plan']
            self.assertEqual((deduction['gross_fen'], deduction['deducted_fen'], deduction['net_fen'], deduction['carry_fen']),
                             (1200, 250, 950, 0))
            self.assertEqual(deduction['entries'], [{'kind': 'COMMISSION', 'original_run_id': late_run.pk,
                'refund_id': refund.pk, 'refund_origin': 'ORDER', 'activity_id': activity['id'], 'amount_fen': 250}])
            final = self.confirm(refund_period, adjusted['fingerprint'])
            self.assertEqual(self.confirm(refund_period, adjusted['fingerprint'])['run_id'], final['run_id'])

            retry = self.data(self.client.post(self.activity_url, payload, format='json'))
            self.assertEqual((retry['id'], retry['source_snapshot']), (activity['id'], activity['source_snapshot']))
            self.assertEqual(retry['source_amount_fen'], 7500)
            self.assertEqual(SalaryActivity.objects.filter(order=order).count(), 1)
            for run in (first, late_run):
                replay = self.confirm(run.month.strftime('%Y-%m'), run.fingerprint)
                self.assertEqual((replay['run_id'], replay['lines']), (run.pk, run.snapshot['lines']))
                self.assert_confirmed_history(run)
                persisted = PayrollRun.objects.get(pk=run.pk)
                self.assertEqual((persisted.fingerprint, persisted.snapshot), (run.fingerprint, run.snapshot))

        row = PayrollRefundDeduction.objects.get(refund=refund)
        self.assertEqual((row.original_run_id, row.activity_id, row.rate_bps, row.refund_fen, row.amount_fen),
                         (late_run.pk, activity['id'], 1000, 2500, 250))
        application = PayrollRefundApplication.objects.get(deduction=row)
        self.assertEqual((application.run_id, application.amount_fen), (final['run_id'], 250))
        next_month = self.month_after(refund_month)
        with patch('django.utils.timezone.now', return_value=self.at(next_month)):
            self.assign(next_month.strftime('%Y-%m'))
            plan = self.preview(next_month.strftime('%Y-%m'))['lines'][0]['refund_deduction_plan']
        self.assertEqual((plan['net_fen'], plan['entries']), (1200, []))
        self.assert_debit(late_run.snapshot['lines'][0]['late_adjustments'][0], payment)

    def start_staff_order(self):
        role = self.dispatch.staff.admin_membership.roles.get()
        role.permissions += ['order:refund', 'support:edit']
        role.save(update_fields=['permissions'])
        service = self.dispatch.service
        service.commission_override = True
        service.save(update_fields=['commission_override'])
        save_grab_window(1, 1, lambda *args: None)
        save_capacity(3, 0, lambda *args: None)
        for tier in DEFAULT_PASS_DELAY_SECONDS:
            SystemConfig.objects.update_or_create(key=f'{PASS_DELAY_SECONDS_KEY_PREFIX}{tier or PASS_TIER_NONE}',
                                                  defaults={'value': '0'})
        provider = make_provider(deposit_mode='CASH', deposit_paid=40000)
        account = get_or_create_account_for_legacy_user(provider)
        account.is_openid_bound = True
        account.openid = 'd68-late-refund-test-provider'
        account.save(update_fields=['is_openid_bound', 'openid'])
        profile = provider.escort_profile
        profile.account = account
        profile.wechat_avatar_verified_at = timezone.now()
        profile.save(update_fields=['account', 'wechat_avatar_verified_at'])
        profile.service_items.add(service)
        wallet = get_wallet(account=account, user=provider)
        wallet.coin_units_per_coin = 100
        wallet.save(update_fields=['coin_units_per_coin'])
        player = self.bearer(account)

        order, payment = self.place(boss_confirmation_method='站内咨询', boss_confirmation='确认全额使用本金')
        self.assertEqual(open_committed_grab_order.run(order.pk), 'OPENED')
        first_round = order.grab_pool_snapshot.rounds.get(number=1)
        receipt_precision = timedelta(microseconds=TOLERANCE_NS // 1000)
        entry_ready_at = opening_bounds(first_round)[1] + receipt_precision
        wait_limit = monotonic() + 3
        while sample_grab_clock()[0] <= entry_ready_at:
            self.assertLess(monotonic(), wait_limit, '门店数据库时钟尚未越过首轮登记时点')
            sleep(0.005)

        url = f'/api/orders/orders/{order.pk}/'
        self.data(player.post(url + 'grab/', {'client_request_id': 'd68-refund-grab'}, format='json'))
        expired_at = cutoff_bounds(first_round, 'OPEN')[1] + timedelta(seconds=1)
        with mysql_settlement_time(max(expired_at, sample_grab_clock()[0])):
            self.assertEqual(resolve(order.pk, expected_round_id=first_round.pk), 'ASSIGNED')
            self.data(player.post(url + 'start/', {'entry_image': screenshot()}, format='multipart'))
        order.refresh_from_db()
        self.assertEqual(order.precise_settlement.shares.get().provider_income, 80000)
        return order, payment, player

    @staticmethod
    def bearer(account):
        return APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def refund_staff_order(self, order, player):
        case = self.data(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [order.provider_account_id],
            'reason': '隔离验收跨期协商部分退款', 'client_request_id': 'd68-refund-case',
        }, format='json'))
        path = f'/api/admin/aftersales/{case["id"]}/'
        proposal = self.data(self.client.post(path + 'negotiation-proposal/', {
            'request_id': 'd68-refund-proposal', 'expected_version': 0, 'refund_units': 25000,
            'coin_units_per_coin': 100, 'explanation': '按协商结果退回部分实付',
            'provider_terms': [{'account_id': order.provider_account_id, 'retained_units': 55000}],
        }, format='json'))
        for participant in (self.bearer(self.dispatch.boss_account), player):
            self.data(participant.post(f'/api/orders/orders/{order.pk}/negotiation-proposal/', {
                'proposal_id': proposal['id'], 'accepted': True,
            }, format='json'))
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'd68-partial-refund'}
        result = self.data(self.client.post(path + 'negotiation-execution/', payload, format='json'))
        self.assertEqual(self.data(self.client.post(path + 'negotiation-execution/', payload, format='json')), result)
        self.assertEqual(order.transactions.filter(tx_type='REFUND').count(), 1)
        # Read the order status written by the refund request, as payroll does.
        return OrderRefund.objects.select_related('order').get(order_id=order.pk)
