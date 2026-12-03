from contextlib import ExitStack, nullcontext
from datetime import datetime, time, timedelta
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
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
from console.dictionary_models import BusinessDictionaryItem
from console.grab_config import save_grab_window
from console.payroll_calculation import fingerprint, plan_snapshot
from console.payroll_models import (
    PayrollRefundApplication, PayrollRefundDeduction, PayrollRun, SalaryActivity, SalaryAssignment, SalaryPlan,
)
from console.payroll_refund_performance import verify_refund_wallet_event
from orders.grab_clock_contract import TOLERANCE_NS, sample as sample_grab_clock
from orders.grab_round_opening import cutoff_bounds, opening_bounds
from orders.grab_single_flow import resolve
from orders.models import (
    GameCategory, Order, OrderAddonPayment, OrderRefund, ServiceAddonConfiguration, ServiceAddonPriceOption,
)
from orders.tasks import open_committed_grab_order
from orders.tests.factories import make_console_user, make_provider, make_service
from orders.tests.test_addon_configuration import staff_client
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store, StoreDomain
from stores.platform_auth import issue_tokens
from wallet.models import (
    DEFAULT_PASS_DELAY_SECONDS, PASS_DELAY_SECONDS_KEY_PREFIX, PASS_TIER_NONE, SystemConfig, get_platform_wallet,
)
from wallet.services import get_wallet


@override_settings(
    PAYROLL_REFUND_ACCOUNTING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
    LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
    ALLOWED_HOSTS=['*'], CELERY_TASK_ALWAYS_EAGER=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
    PRESTART_SCOPE_SNAPSHOT_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
)
class LateDispatchRefundTest(TransactionTestCase):
    databases = payroll_fixture.LateDispatchPrecisionTest.databases | ({'store_b'} & settings.DATABASES.keys())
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

    def assert_history_row(self, row, run):
        self.assertEqual((row['id'], row['month'], row['fingerprint'], row['snapshot']),
                         (run.pk, run.month.strftime('%Y-%m'), run.fingerprint, run.snapshot))
        self.assertEqual(datetime.fromisoformat(row['confirmed_at']), run.confirmed_at)

    def assert_confirmed_history(self, run, client=None, *, slug='shenglang'):
        month = run.month.strftime('%Y-%m')
        client = self.client if client is None else client
        with ExitStack() as stack:
            captured = {alias: stack.enter_context(CaptureQueriesContext(connections[alias]))
                        for alias in sorted(self.databases)}
            response = client.get('/api/admin/payroll/runs/', {'month': month})
        saved, = self.data(response)['list']
        self.assertEqual(response['X-Store-Slug'], slug)
        self.assert_history_row(saved, run)
        self.assertTrue(any(PayrollRun._meta.db_table in row['sql'] for row in captured[run._state.db]))
        allowed = {'SELECT', 'SHOW', 'SET', 'BEGIN', 'START', 'SAVEPOINT', 'RELEASE', 'COMMIT', 'ROLLBACK'}
        for alias, queries in captured.items():
            commands = {row['sql'].split(maxsplit=1)[0].upper() for row in queries}
            self.assertEqual(commands - allowed, set(), alias)

    def other_store_history(self, month, *, run_id=None):
        store, _ = Store.objects.update_or_create(slug='xinan', defaults={
            'name': '兴安', 'entity_prefix': 'XA', 'status': Store.Status.ACTIVE,
            'database_alias': 'store_b', 'initialized_at': timezone.now(),
        })
        StoreDomain.objects.update_or_create(hostname='xa.esports.club', defaults={'store': store, 'active': True})
        with store_context(store):
            user = make_console_user(['salary:view', 'salary:edit', 'salary:confirm'])
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='D68_HISTORY', name='兴安工资夹具')
            plan = SalaryPlan.objects.create(position=position, name='兴安原工资', base_fen=1700,
                                             created_by=account, created_by_system=False)
            SalaryAssignment.objects.create(month=month, account=account, plan=plan,
                                            plan_snapshot=plan_snapshot(plan), created_by=account)
            with override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True):
                snapshot = self.data(client.get('/api/admin/payroll/preview/', {'month': month.strftime('%Y-%m')}))
            self.assertTrue(snapshot['can_confirm'], snapshot['warnings'])
            self.assertEqual(snapshot['totals']['total_fen'], 1700)
            run = PayrollRun.objects.create(pk=run_id, month=month, confirmed_by=account,
                                           fingerprint=snapshot['fingerprint'], snapshot=snapshot)
        return run, client

    @staticmethod
    def platform_reader(username, phone, scopes):
        account = PlatformAccount.objects.create(username=username, phone=phone, is_phone_verified=True)
        for slug in scopes:
            PlatformRoleGrant.objects.create(account=account, role=PlatformRoleGrant.Role.FINANCE, scope_slug=slug)
        token, _ = issue_tokens(account, 'SMS', phone)
        return account, APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def assert_readback_roles(self, run):
        month = run.month.strftime('%Y-%m')
        query = {'month': month}
        store_url = '/api/admin/payroll/runs/'
        platform_url = '/api/admin/platform/store-payroll'
        reader = staff_client(['salary:view'])
        self.assert_confirmed_history(run)
        self.assert_confirmed_history(run, reader)
        denied = staff_client([]).get(store_url, query)
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertIsNone(denied.data.get('data'))

        runs = {'shenglang': run}
        if 'store_b' in self.databases:
            other, other_reader = self.other_store_history(run.month)
            self.assertNotEqual(other.fingerprint, run.fingerprint)
            runs['xinan'] = other
            self.assert_confirmed_history(other, other_reader, slug='xinan')
            wrong_host = reader.get(store_url, query, HTTP_HOST='xa.esports.club')
            self.assertEqual(wrong_host.status_code, 401, wrong_host.content)
            self.assertIsNone(wrong_host.json().get('data'))
            scoped_account, scoped = self.platform_reader('d68-history-xinan', '13800003334', ('xinan',))
            forbidden = scoped.get(f'{platform_url}/shenglang/runs', query)
            self.assertEqual(forbidden.status_code, 404, forbidden.data)
            self.assertIsNone(forbidden.data.get('data'))
            self.assertFalse(PlatformAuditEvent.objects.filter(account=scoped_account, action='store_payroll.view').exists())

        actor, platform = self.platform_reader('d68-history-finance', '13800003333', runs)
        for slug, expected in runs.items():
            with self.subTest(store=slug):
                read = platform.get(f'{platform_url}/{slug}/runs', query)
                self.assert_history_row(self.data(read), expected)
                audit = PlatformAuditEvent.objects.get(account=actor, action='store_payroll.view', target_store_slug=slug)
                self.assertEqual((audit.target_type, audit.target_id, audit.detail),
                                 ('store_payroll', 'runs', {'resource': 'runs', 'month': month}))
                persisted = PayrollRun.objects.using(expected._state.db).get(pk=expected.pk)
                self.assertEqual((persisted.fingerprint, persisted.confirmed_at, persisted.snapshot),
                                 (expected.fingerprint, expected.confirmed_at, expected.snapshot))

    @skipUnless(connection.vendor == 'sqlite', 'SQLite verifies the original debit in the live registration and preview')
    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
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
        self.assert_readback_roles(first)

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
        refund_run = PayrollRun.objects.get(pk=final['run_id'])
        self.assertEqual(refund_run.snapshot['totals']['total_fen'], 950)
        self.assert_readback_roles(refund_run)

    def start_staff_order(self, *, placed_at=None):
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

        with mysql_settlement_time(placed_at) if placed_at else nullcontext():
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

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL payroll confirmation')
    def test_commission_after_same_employee_store_performance(self):
        self.check_late_addon_compensation()

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL payroll confirmation')
    def test_addon_dispatched_before_first_supplement(self):
        self.check_late_addon_compensation(verify_early=True)

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL payroll confirmation')
    def test_commission_after_legacy_store_performance(self):
        self.check_late_addon_compensation(legacy_snapshot=True)

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL payroll confirmation')
    def test_commission_skips_open_month_without_store_performance(self):
        self.check_late_addon_compensation(performance_fen=0)

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL payroll confirmation')
    def test_backfill_skips_addon_already_confirmed_in_later_month(self):
        self.check_late_addon_compensation(backfill=True)

    @override_settings(
        GRAB_COMMITTED_OPENING_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
        BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
        SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
        ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
        DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False, REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True,
    )
    def check_late_addon_compensation(self, *, verify_early=False, legacy_snapshot=False, performance_fen=2000,
                                     backfill=False):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        system_wallet = get_platform_wallet()
        self.assertEqual(system_wallet.balance, 0)
        system_wallet.coin_units_per_coin = 100
        system_wallet.save(update_fields=['coin_units_per_coin'])
        service = self.dispatch.service
        game = GameCategory.objects.create(name='迟核加购工资本店样本')
        service.game_category = game
        service.save(update_fields=['game_category'])
        extra = make_service(name='工资核对加购', game_category=game, is_addon=True)
        config = ServiceAddonConfiguration.objects.create(
            service=service, addon=extra, enabled=True, condition_mode='NONE', version=1)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1500)
        self.data(self.client.patch(f'/api/admin/salary-plans/{self.plan.pk}/', {
            'revision': self.plan.revision, 'target_scope': 'STORE', 'performance_fen': performance_fen,
            'target_fen': 20000,
        }, format='json'))
        original_month = timezone.localdate().replace(day=1)
        middle_month = self.month_after(original_month)
        last_month = self.month_after(middle_month)
        if backfill:
            placed_at = self.at(original_month) - timedelta(days=7)
            order, main_debit, player = self.start_staff_order(placed_at=placed_at)
            self.assertEqual(main_debit.created_at, placed_at)
            original = self.close(original_month)
        else:
            original = self.close(original_month)
            order, main_debit, player = self.start_staff_order()
            self.assertGreater(main_debit.created_at, original.confirmed_at)
        self.assertEqual(original.snapshot['lines'][0]['total_fen'], 1200)
        buyer = self.bearer(self.dispatch.boss_account)
        path = f'/api/orders/orders/{order.pk}/addons/'
        selection = {'addon_id': extra.pk, 'unit': 'HOUR', 'quantity': 1,
                     'configuration_version': 1, 'provider_account_id': order.provider_account_id}
        last_second = timezone.make_aware(datetime.combine(middle_month, time.min)) - timedelta(seconds=1)
        with mysql_settlement_time(last_second):
            quote = self.data(buyer.post(path + 'quote/', selection, format='json'))
            intent = self.data(buyer.post(path + 'intents/', {
                **selection, 'request_id': '31-late-owner-addon', 'expected_amount': quote['amount_raw'],
                'coin_units_per_coin': quote['coin_units_per_coin'],
                'gift_balance_amount': 0, 'compensation_balance_amount': 0,
            }, format='json'))
            pay_path = path + f'intents/{intent["id"]}/pay/'
            purchase = self.data(buyer.post(pay_path, {}, format='json'))
            self.assertEqual(self.data(buyer.post(pay_path, {}, format='json'))['payment_id'], purchase['payment_id'])
        payment = OrderAddonPayment.objects.select_related('intent', 'buyer_transaction').get(pk=purchase['payment_id'])
        self.assertEqual((payment.paid_at, payment.buyer_transaction.created_at), (last_second, last_second))
        self.assertEqual((payment.intent.amount, payment.buyer_transaction.amount), (1500, -15000))
        if backfill:
            self.assert_no_addon_on_backfill(order, payment, original, middle_month, last_month)
            return
        if not performance_fen:
            self.assert_addon_commission_with_open_month(order, payment, original, middle_month, last_month)
            return
        with mysql_settlement_time(self.at(middle_month)):
            month = middle_month.strftime('%Y-%m')
            self.assign(month)
            if verify_early:
                self.assert_early_addon_compensation(order, payment, original, month, last_month)
                return
            preview = self.preview(month)
            self.assertTrue(preview['can_confirm'], preview['warnings'])
            middle = self.confirm(month, preview['fingerprint'])
            line, = middle['lines']
            addon_row, = line['late_addon_sources']
            self.assertEqual((addon_row['payment_id'], addon_row['activity_id'], addon_row['performance_fen'],
                              addon_row['commission_fen']), (payment.pk, None, 150, 0))
            self.assertEqual(line['total_fen'], 2350)
            middle_run = PayrollRun.objects.get(pk=middle['run_id'])
            if legacy_snapshot:
                # Load the historical snapshot format for this test fixture.
                snapshot = middle_run.snapshot
                snapshot['lines'][0]['late_addon_sources'][0].pop('counts_performance')
                snapshot.pop('fingerprint')
                middle_run.fingerprint = snapshot['fingerprint'] = fingerprint(snapshot)
                PayrollRun.objects.filter(pk=middle_run.pk).update(snapshot=snapshot, fingerprint=middle_run.fingerprint)
        with mysql_settlement_time(self.at(last_month)):
            other_history = (self.other_store_history(original_month, run_id=original.pk)
                             if 'store_b' in self.databases else None)
            month = last_month.strftime('%Y-%m')
            self.plan.refresh_from_db()
            self.data(self.client.patch(f'/api/admin/salary-plans/{self.plan.pk}/', {
                'revision': self.plan.revision, 'dispatch_day_bps': 2000, 'dispatch_night_bps': 2000,
            }, format='json'))
            assignment = self.assign(month)
            self.assertEqual(assignment['plan_snapshot']['dispatch_day_bps'], 2000)
            request = {'kind': 'DISPATCH', 'account': self.employee.pk, 'source_id': order.pk,
                       'client_request_id': '31-late-owner-verified', 'reason': '核对原店派单和对应加购'}
            activity = self.data(self.client.post(self.activity_url, request, format='json'), 201)
            self.assertEqual(self.data(self.client.post(self.activity_url, request, format='json'))['id'], activity['id'])
            preview = self.preview(month)
            self.assertTrue(preview['can_confirm'], preview['warnings'])
            confirmed = self.confirm(month, preview['fingerprint'])
            self.assertEqual(self.confirm(month, preview['fingerprint'])['run_id'], confirmed['run_id'])
            line, = confirmed['lines']
            main, = line['late_adjustments']
            self.assertEqual((main['activity_id'], main['payment_tx_id'], main['rate_bps'], main['amount_fen']),
                             (activity['id'], main_debit.pk, 1000, 1000))
            self.assertEqual(line['total_fen'], 2350)
            addon, = line['late_addon_sources']
            self.assertEqual(
                (addon['payment_id'], addon['activity_id'], addon['original_run_id'], addon['rate_bps'],
                 addon['commission_basis_fen'], addon['commission_fen'], addon['performance_fen'],
                 addon['counts_performance']),
                (payment.pk, activity['id'], original.pk, 1000, 1500, 150, 0, False),
            )
            self.assert_confirmed_history(original)
            self.assert_confirmed_history(middle_run)
            final_run = PayrollRun.objects.get(pk=confirmed['run_id'])
            self.assert_confirmed_history(final_run)
            if other_history:
                other, other_reader = other_history
                self.assertEqual(other.pk, original.pk)
                self.assertEqual(other.snapshot['totals']['total_fen'], 1700)
                self.assert_confirmed_history(other, other_reader, slug='xinan')
        refund_month = self.month_after(last_month)
        with mysql_settlement_time(self.at(refund_month)):
            month = refund_month.strftime('%Y-%m')
            self.assign(month)
            line, = self.preview(month)['lines']
            self.assertEqual((line['total_fen'], line['late_addon_sources']), (1200, []))
            if legacy_snapshot:
                self.assert_addon_refund_deduction(order, payment, buyer, player, line, month, final_run)

    def historical_addon_scheduling(self, recognition_month):
        # Older payroll grouped both amounts in the dispatch recognition month.
        return patch('console.payroll_late_addon._first_open_month', return_value=recognition_month)

    def assert_no_addon_on_backfill(self, order, payment, original, middle_month, last_month):
        with mysql_settlement_time(self.at(last_month)):
            later = last_month.strftime('%Y-%m')
            self.assign(later)
            activity = self.data(self.client.post(self.activity_url, {
                'kind': 'DISPATCH', 'account': self.employee.pk, 'source_id': order.pk,
                'client_request_id': '31-owner-before-backfill', 'reason': '先核迟到加购后回填空档月',
            }, format='json'), 201)
            with self.historical_addon_scheduling(last_month):
                preview = self.preview(later)
                self.assertTrue(preview['can_confirm'], preview['warnings'])
                confirmation = self.confirm(later, preview['fingerprint'])
            line, = confirmation['lines']
            addon, = line['late_addon_sources']
            self.assertEqual((line['total_fen'], addon['payment_id'], addon['activity_id'], addon['original_run_id'],
                              addon['commission_fen'], addon['performance_fen'], addon['counts_performance']),
                             (1500, payment.pk, activity['id'], original.pk, 150, 150, True))
            confirmed_later = PayrollRun.objects.get(pk=confirmation['run_id'])
            self.assertFalse(PayrollRun.objects.filter(month=middle_month).exists())
        with mysql_settlement_time(self.at(last_month, day=6)):
            earlier = middle_month.strftime('%Y-%m')
            self.assign(earlier)
            preview = self.preview(earlier)
            self.assertTrue(preview['can_confirm'], preview['warnings'])
            confirmation = self.confirm(earlier, preview['fingerprint'])
            self.assertEqual(self.confirm(earlier, preview['fingerprint'])['run_id'], confirmation['run_id'])
            self.assert_confirmed_history(original)
            self.assert_confirmed_history(confirmed_later)
            line, = confirmation['lines']
            self.assertEqual((line['total_fen'], line['late_addon_sources']), (1200, []))

    def assert_addon_commission_with_open_month(self, order, payment, original, middle_month, last_month):
        with mysql_settlement_time(self.at(last_month)):
            month = last_month.strftime('%Y-%m')
            self.assign(month)
            activity = self.data(self.client.post(self.activity_url, {
                'kind': 'DISPATCH', 'account': self.employee.pk, 'source_id': order.pk,
                'client_request_id': '31-owner-open-month', 'reason': '跨过未确认月份核对派单归属',
            }, format='json'), 201)
            preview = self.preview(month)
            self.assertTrue(preview['can_confirm'], preview['warnings'])
            confirmed = self.confirm(month, preview['fingerprint'])
            self.assertEqual(self.confirm(month, preview['fingerprint'])['run_id'], confirmed['run_id'])
            line, = confirmed['lines']
            addon, = line['late_addon_sources']
            self.assertEqual((line['total_fen'], addon['payment_id'], addon['activity_id'], addon['original_run_id'],
                              addon['commission_fen'], addon['performance_fen']),
                             (2350, payment.pk, activity['id'], original.pk, 150, 0))
            self.assertFalse(PayrollRun.objects.filter(month=middle_month).exists())
            self.assert_confirmed_history(original)

    def assert_addon_refund_deduction(self, order, payment, buyer, player, line, month, commission_run):
        case = self.data(self.client.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'affected_provider_account_ids': [order.provider_account_id],
            'addon_payment_id': payment.pk, 'affected_segment_ids': [payment.intent.segment_id],
            'reason': '核对迟核加购的实退', 'client_request_id': '31-late-addon-refund-case',
        }, format='json'))
        suffix = f'orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
        staff_path = f'/api/admin/{suffix}'
        proposal = self.data(self.client.post(staff_path, {
            'request_id': '31-late-addon-refund', 'amount_raw': 5000, 'coin_units_per_coin': 100,
            'explanation': '按协商结果退回部分加购实付', 'case_id': case['id'],
        }, format='json'))
        for participant in (buyer, player):
            self.data(participant.post(f'/api/orders/{suffix}{proposal["id"]}/',
                                       {'accepted': True}, format='json'))
        execute = f'{staff_path}{proposal["id"]}/execute/'
        receipt = self.data(self.client.post(execute, {}, format='json'))['execution_receipt']
        self.assertEqual(self.data(self.client.post(execute, {}, format='json'))['execution_receipt'], receipt)
        refund = payment.refund_records.get()
        self.assertEqual(receipt['refund_id'], refund.pk)
        credit = refund.buyer_transaction
        self.assertEqual((refund.amount, credit.amount, credit.balance_after - credit.balance_before),
                         (500, 5000, 5000))
        preview = self.preview(month)
        self.assertTrue(preview['can_confirm'], preview['warnings'])
        refunded_line, = preview['lines']
        self.assertEqual(refunded_line['performance_basis_fen'] - line['performance_basis_fen'], -500)
        deduction = refunded_line['refund_deduction_plan']
        entry, = deduction['entries']
        self.assertEqual((entry['kind'], entry['refund_origin'], entry['refund_id'], entry['original_run_id'],
                          deduction['deducted_fen'], refunded_line['total_fen']),
                         ('COMMISSION', 'ADDON', refund.pk, commission_run.pk, 50, 1150))
        confirmed = self.confirm(month, preview['fingerprint'])
        self.assertEqual(self.confirm(month, preview['fingerprint'])['run_id'], confirmed['run_id'])
        row = PayrollRefundDeduction.objects.get(addon_refund_id=refund.pk, account=self.employee)
        self.assertEqual((row.original_run_id, row.amount_fen), (commission_run.pk, 50))
        application = PayrollRefundApplication.objects.get(deduction=row)
        self.assertEqual((application.run_id, application.amount_fen), (confirmed['run_id'], 50))
        self.assert_confirmed_history(commission_run)

    def assert_early_addon_compensation(self, order, payment, original, month, last_month):
        body = {'kind': 'DISPATCH', 'account': self.employee.pk, 'source_id': order.pk,
                'client_request_id': '31-owner-before-middle', 'reason': '先核对派单归属'}
        activity = self.data(self.client.post(self.activity_url, body, format='json'), 201)
        preview = self.preview(month)
        self.assertTrue(preview['can_confirm'], preview['warnings'])
        middle = self.confirm(month, preview['fingerprint'])
        self.assertEqual(self.confirm(month, preview['fingerprint'])['run_id'], middle['run_id'])
        line, = middle['lines']
        main, = line['late_adjustments']
        addon, = line['late_addon_sources']
        self.assertEqual((main['amount_fen'], addon['payment_id'], addon['activity_id'], addon['original_run_id'],
                          addon['commission_fen'], addon['performance_fen'], line['total_fen']),
                         (1000, payment.pk, activity['id'], original.pk, 150, 150, 3500))
        with mysql_settlement_time(self.at(last_month)):
            month = last_month.strftime('%Y-%m')
            self.assign(month)
            final = self.confirm(month, self.preview(month)['fingerprint'])
            self.assertEqual((final['lines'][0]['total_fen'], final['lines'][0]['late_addon_sources']), (1200, []))
