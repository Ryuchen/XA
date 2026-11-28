"""Real reservation-to-order lifecycle and committed wallet invalidation."""
import asyncio
from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from orders.models import Order
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_provider
from club_accounts.services import get_or_create_account_for_legacy_user
from wallet.models import ProviderReport, Transaction, Wallet


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   SEGMENT_STANDARD_TRANSFER_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class ReservationMoneyLifecycleTest(APITransactionTestCase):
    def setUp(self):
        flow.ReleaseFlowTest.setUp(self)
        from engagement.models import ClubOperationConfig
        ClubOperationConfig.objects.get_or_create(pk=1)
        from console.reservation_deadlines import save_deadlines
        save_deadlines(30, 60, 0, lambda *_: None)
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    finish = flow.ReleaseFlowTest.finish

    def test_paid_reservation_cannot_be_rejected_into_public_pool(self):
        self.ok(self.recharge())
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        self.login(self.boss)
        booking = self.ok(self.client.post('/api/orders/reservations/', {
            'service_id': self.service.pk, 'provider_account_id': self.accounts[self.provider.pk].pk,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
        }, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f"/api/orders/reservations/{booking['id']}/confirm/", {}, format='json'))
        self.login(self.boss)
        quote = self.ok(self.client.get(f"/api/orders/reservations/{booking['id']}/quote/"))
        order_id = self.ok(self.client.post(f"/api/orders/reservations/{booking['id']}/convert/", {
            'client_request_id': 'reservation-rejection-pool', 'expected_amount': quote['amount'],
            'expected_service': quote['service'],
        }, format='json'))['order']['id']
        self.login(self.provider)
        inbox = self.ok(self.client.get('/api/messages/'))['messages']
        notice = next(row for row in inbox if row['title'] == '预约已转为订单' and row['related_order_id'] == order_id)
        self.assertIn('原预约时段', notice['preview'])
        self.assertNotIn('尽快开始', notice['preview'])
        response = self.client.post(f'/api/orders/orders/{order_id}/reject/', {'reason': '档期变化'}, format='json')
        self.assertEqual(response.data['errorCode'], 'ORDER_SELF_REJECTION_DISABLED')
        order = Order.objects.get(pk=order_id)
        self.assertEqual(order.provider_account_id, self.accounts[self.provider.pk].pk)
        self.assertEqual(order.status, Order.Status.GRABBED)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 11000)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        self.assertFalse(Transaction.objects.filter(order=order, tx_type='REFUND').exists())

    def test_transferred_provider_can_open_the_original_reservation_slot(self):
        replacement = make_provider(deposit_mode='EARNINGS')
        self.accounts[replacement.pk] = get_or_create_account_for_legacy_user(replacement)
        replacement.escort_profile.account = self.accounts[replacement.pk]
        replacement.escort_profile.save(update_fields=['account'])
        self.ok(self.recharge())
        self.login(self.boss)
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        booking = self.ok(self.client.post('/api/orders/reservations/', {
            'service_id': self.service.pk, 'provider_account_id': self.accounts[self.provider.pk].pk,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
        }, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f"/api/orders/reservations/{booking['id']}/confirm/", {}, format='json'))
        self.login(self.boss)
        quote = self.ok(self.client.get(f"/api/orders/reservations/{booking['id']}/quote/"))
        result = self.ok(self.client.post(f"/api/orders/reservations/{booking['id']}/convert/", {
            'client_request_id': 'reservation-transfer-origin', 'expected_amount': quote['amount'],
            'expected_service': quote['service'],
        }, format='json'))
        order_id = result['order']['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/transfer/', {
            'transfers': [{'old_provider_id': self.accounts[self.provider.pk].pk,
                           'new_provider_id': self.accounts[replacement.pk].pk,
                           # Segment orders derive shares from original-price facts.
                           'split_type': 'PERCENT', 'split_value': 0, 'penalty_amount': 0,
                           'original_share': {'retained': 4000, 'transferred': 6000,
                                              'agreement': '双方确认原预约履约段原价份额'}}],
            'reason': '隔离预约转单验证',
        }, format='json'))
        self.login(replacement)
        origin = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['reservation_origin']
        self.assertEqual((origin['id'], origin['can_open']), (booking['id'], True))
        self.assertEqual(timezone.datetime.fromisoformat(origin['start_time']), start)
        reservation = self.ok(self.client.get(f"/api/orders/reservations/{booking['id']}/"))
        self.assertEqual(reservation['status'], 'CONVERTED')
        self.assertIn(self.accounts[replacement.pk].pk,
                      [entry['account_id'] for entry in reservation['current_providers']])

    def test_booking_payment_notifies_wallet_then_actual_service_settles(self):
        self.exercise_booking_lifecycle()

    def test_precise_hourly_booking_notifies_wallet_and_settles_original_provider_share(self):
        self.exercise_booking_lifecycle(precise=True)

    def start_precise_hourly_order(self, *, commission_rate=0, native_book=False):
        from wallet.models import SystemConfig, get_platform_wallet
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        self.service.price_unit, self.service.price, self.service.commission_rate = '小时', 100, commission_rate
        self.service.save(update_fields=['price_unit', 'price', 'commission_rate'])
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        provider_wallet = get_wallet(account=profile.account, user=self.provider)
        shop_wallet = get_platform_wallet()
        if not native_book:
            Wallet.objects.filter(pk__in=(provider_wallet.pk, shop_wallet.pk)).update(coin_units_per_coin=100)
        self.login(self.admin)
        recharge = {
            'account_id': self.accounts[self.boss.pk].pk,
            'amount': 20000, 'gift_amount': 0, 'trade_no': 'hourly-recharge',
            'proof_image': flow.screenshot(), 'client_request_id': 'hourly-recharge',
        }
        if native_book:
            recharge.update(amount=200000, coin_units_per_coin=100)
        self.ok(self.client.post('/api/admin/wallets/recharge/', recharge, format='multipart'))
        if not native_book:
            Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
                coin_units_per_coin=100, balance=200000, total_recharge=200000)
        SystemConfig.objects.create(key=CONFIG_KEY, value='{"aftersale_hours":0,"income_freeze_hours":0,"version":1}')
        self.login(self.boss)
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        booking = self.ok(self.client.post('/api/orders/reservations/', {
            'service_id': self.service.pk, 'provider_account_id': self.accounts[self.provider.pk].pk, 'game_rounds': 7,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
        }, format='json'))
        booking_url = f"/api/orders/reservations/{booking['id']}/"
        self.login(self.provider)
        self.ok(self.client.post(booking_url + 'confirm/', {}, format='json'))
        self.login(self.boss)
        quote = self.ok(self.client.get(booking_url + 'quote/'))
        started_at = timezone.now() - timedelta(seconds=2700)
        with patch('django.utils.timezone.now', return_value=started_at):
            order_id = self.ok(self.client.post(booking_url + 'convert/', {
                'client_request_id': 'hourly-early-booking', 'expected_amount': quote['amount'],
                'expected_service': quote['service'], 'coin_units_per_coin': quote['coin_units_per_coin'],
            }, format='json'))['order']['id']
        order = Order.objects.get(pk=order_id)
        prefix = f'/api/orders/orders/{order_id}/'
        self.login(self.provider)
        with patch('django.utils.timezone.now', return_value=started_at):
            self.ok(self.client.post(prefix + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        return order, prefix

    def confirm_hours(self, url, actual, key):
        response = self.client.post(url, {'actual_seconds': actual, 'client_request_id': key}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['data']

    @override_settings(EARLY_COMPLETION_HOURS_ENABLED=True)
    def test_hourly_early_completion_refunds_exact_principal_after_both_confirm(self):
        from club_accounts.models import ClubAccount
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import ordinary_negotiation_cost, period_revenue
        from engagement.confirmation import process_order
        from engagement.default_funding_refunds import verified_sources
        from engagement.models import ConsumptionConfirmation, DefaultPaymentSource
        from site_messages.models import OrderRefundNotice
        from stores.db import transaction
        from wallet.models import IdempotencyKey

        order, prefix = self.start_precise_hourly_order()
        url = prefix + 'early-completion/hours/'
        actual = 2699
        key = 'provider-agrees-hourly'
        with patch('orders.early_completion_hours.now', return_value=order.in_service_at + timedelta(seconds=actual)):
            future = self.client.post(url, {'actual_seconds': actual + 1, 'client_request_id': 'future-hourly'}, format='json')
            self.assertEqual(future.status_code, 400, future.data)
            self.assertFalse(IdempotencyKey.objects.filter(request_id='future-hourly').exists())
            first = self.confirm_hours(url, actual, key)
            self.assertEqual((first['state'], first['purchased_seconds']), ('AWAITING_OTHER_PARTY', 3600))
            self.assertEqual(first, self.confirm_hours(url, actual, key))
            self.assertEqual(self.client.post(url,
                {'actual_seconds': actual - 1, 'client_request_id': key}, format='json').status_code, 409)
            self.assertFalse(order.refund_records.exists())
            self.login(self.boss)
            disagrees = self.confirm_hours(url, actual - 1, 'boss-disagrees-hourly')
            self.assertEqual(disagrees['state'], 'DISAGREEMENT')
            agreed = self.confirm_hours(url, actual, 'boss-agrees-hourly')
        self.assertEqual((agreed['state'], agreed['billable_seconds'], agreed['refund_amount'],
                          agreed['coin_units_per_coin']), ('AGREED', 1800, 500, 100))
        self.assertFalse(order.refund_records.exists())
        self.login(self.admin)
        self.assertEqual(self.client.post(url, {'actual_seconds': actual, 'client_request_id': key},
                                          format='json').status_code, 403)
        self.login(self.provider)

        def complete():
            return self.client.post(prefix + 'complete/', {'completion_image': flow.screenshot(),
                'client_request_id': 'hourly-complete'}, format='multipart')

        share = order.precise_settlement.shares.get()
        order.precise_settlement.shares.filter(pk=share.pk).update(provider_income=999)
        self.assertNotEqual(complete().data['code'], 0)
        order.precise_settlement.shares.filter(pk=share.pk).update(provider_income=share.provider_income)
        cycle = order.business_cycle
        ClubAccount.objects.filter(pk=order.customer_account_id).update(business_cycle=cycle + 1)
        self.assertNotEqual(complete().data['code'], 0)
        ClubAccount.objects.filter(pk=order.customer_account_id).update(business_cycle=cycle)
        self.assertFalse(order.refund_records.exists())
        self.assertFalse(IdempotencyKey.objects.filter(request_id='hourly-complete').exists())

        if transaction.get_connection().vendor == 'mysql':
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier
            from django.db import connections
            from rest_framework.test import APIClient
            from console.payroll_models import PayrollEventBarrier

            PayrollEventBarrier.objects.get_or_create(pk=1)
            gate = Barrier(2, timeout=10)
            authorization = self.client._credentials['HTTP_AUTHORIZATION']

            def complete_same_request():
                try:
                    gate.wait()
                    client = APIClient(HTTP_AUTHORIZATION=authorization)
                    return client.post(prefix + 'complete/', {'completion_image': flow.screenshot(),
                        'client_request_id': 'hourly-complete'}, format='multipart')
                finally:
                    connections.close_all()

            with override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(complete_same_request) for _ in range(2)]
                    results = [self.ok(future.result(timeout=20)) for future in futures]
            self.assertEqual(sorted(bool(result.get('request_replayed')) for result in results), [False, True])
            completed = next(result for result in results if not result.get('request_replayed'))
        else:
            completed = self.ok(complete())
        self.assertEqual(completed['precise_income']['expected_income'], 500)
        self.assertTrue(self.ok(complete())['request_replayed'])
        order.refresh_from_db()
        self.assertEqual((order.amount, order.payment_status), (100, Order.PaymentStatus.PARTIALLY_REFUNDED))
        self.assertEqual(self.ok(self.client.get(url))['state'], 'APPLIED')
        self.assertEqual(first, self.confirm_hours(url, actual, key))
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin),
                         (50, 500, 100))
        notices = OrderRefundNotice.objects.filter(refund=refund, wallet_transaction=refund.customer_transaction,
                                                    message__isnull=False)
        self.assertEqual(set(notices.values_list('account_id', flat=True)),
                         {order.customer_account_id, order.provider_account_id})
        self.assertEqual(sum(row.refunded_amount for row in verified_sources(
            order, order.default_points_snapshot, lock=False)), 500)
        self.assertEqual(Wallet.objects.get(account=self.accounts[self.boss.pk]).balance, 199500)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -1000, 100), ('REFUND', 500, 100), ('INCOME', 500, 100)])
        self.assertEqual(Wallet.objects.get(account=order.provider_account_id).balance, 500)
        consumption = ConsumptionConfirmation.objects.get(order=order)
        self.assertEqual((consumption.amount, consumption.refunded_amount), (100, 50))
        for user, detail_url in ((self.boss, prefix), (self.provider, prefix),
                                 (self.admin, f'/api/admin/orders/{order.pk}/')):
            self.login(user)
            data = self.ok(self.client.get(detail_url))['early_completion_hours']
            self.assertEqual((data['state'], data['refund_amount'], data['refund_coins']), ('APPLIED', 500, 5))
        with self.subTest('原付款与退款按实际发生时点计入经营'):
            credit = verify_refund_wallet_event(refund)
            start, end = order.in_service_at - timedelta(seconds=1), credit.created_at + timedelta(seconds=1)
            self.assertEqual(ordinary_negotiation_cost(order, start, end), {
                'coin_units_per_coin': 100, 'provider': 500, 'referral': 0, 'gift_compensation': 0,
            })
            self.assertEqual(period_revenue(start, end)['net_units'], 50)
            source = DefaultPaymentSource.objects.get(snapshot=order.default_points_snapshot)
            DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=499)
            self.assertEqual(period_revenue(start, end)['invalid_order_ids'], [order.pk])
            self.assertIsNone(ordinary_negotiation_cost(order, start, end))

    @override_settings(EARLY_COMPLETION_HOURS_ENABLED=True)
    def exercise_hourly_retained_service(self):
        from console.roi_period import ordinary_negotiation_cost, period_revenue
        from engagement.confirmation import process_order
        from stores.db import transaction
        from wallet.models import get_platform_wallet

        order, prefix = self.start_precise_hourly_order(commission_rate=7)
        plan = order.precise_settlement
        share = plan.shares.get()
        self.assertEqual((share.provider_income, plan.shop_income), (930, 70))
        self.service.commission_rate = 35
        self.service.save(update_fields=['commission_rate'])
        url = prefix + 'early-completion/hours/'
        actual = 35 * 60
        self.confirm_hours(url, actual, 'provider-confirms-retained-hourly-service')
        self.login(self.boss)
        agreed = self.confirm_hours(url, actual, 'boss-confirms-retained-hourly-service')
        self.assertEqual((agreed['billable_seconds'], agreed['refund_amount']), (1800, 500))
        self.login(self.provider)
        payload = {'completion_image': flow.screenshot(), 'client_request_id': 'complete-commissioned-hourly'}
        completed = self.ok(self.client.post(prefix + 'complete/', payload, format='multipart'))
        self.assertEqual(completed['precise_income']['expected_income'], 465)
        self.assertFalse(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).exists())
        self.assertFalse(order.platform_service_fees.exists())
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        process_order(order.pk)
        process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -1000, 100), ('REFUND', 500, 100), ('INCOME', 465, 100), ('SHOP_INCOME', 35, 100)])
        self.assertEqual(Wallet.objects.get(account=order.provider_account_id).balance, 465)
        self.assertEqual(get_platform_wallet().balance, 35)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual((detail['settlement_status'], detail['precise_income']),
                         ('SETTLED', {'coin_units_per_coin': 100, 'provider_income': 465, 'shop_income': 35}))
        self.login(self.provider)
        own = self.ok(self.client.get(prefix))
        self.assertEqual(own['precise_income']['posted_income'], 465)
        self.login(self.boss)
        customer = self.ok(self.client.get(prefix))
        self.assertIsNone(customer['precise_income'])
        self.assertEqual(customer['early_completion_hours']['refund_amount'], 500)
        plan.refresh_from_db()
        share.refresh_from_db()
        self.assertEqual((share.provider_income, plan.shop_income), (930, 70))
        self.assertEqual(plan.finalized_hourly_shop_income, 35)

        credit = order.refund_records.get().customer_transaction
        start, end = plan.payment.created_at - timedelta(seconds=1), credit.created_at + timedelta(seconds=1)
        self.assertEqual(ordinary_negotiation_cost(order, start, credit.created_at)['provider'], 930)
        self.assertEqual(ordinary_negotiation_cost(order, credit.created_at, end)['provider'], -465)
        self.assertEqual(ordinary_negotiation_cost(order, start, end)['provider'], 465)
        self.assertEqual(period_revenue(start, end)['net_units'], 50)
        self.login(self.admin)
        with transaction.atomic():
            type(plan).objects.filter(pk=plan.pk).update(finalized_hourly_shop_income=0, shop_transaction=None)
            invalid = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
            self.assertEqual(invalid['settlement_status'], 'REVIEW')
            self.assertIsNone(ordinary_negotiation_cost(order, start, end))
            transaction.set_rollback(True)
        return order

    def test_hourly_early_completion_recalculates_original_percentage_on_retained_service(self):
        self.exercise_hourly_retained_service()

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True)
    def test_hourly_fee_accrues_on_the_retained_original_service(self):
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.context import resolve_store
        from stores.db import transaction

        self.store = resolve_store()
        with patch('django.utils.timezone.now', return_value=timezone.now() - timedelta(hours=1)):
            license_ = PlatformServiceFeeTests.authorize_store(self)
        order = self.exercise_hourly_retained_service()
        fee = order.platform_service_fees.get()
        self.assertEqual(fee.license_reference, str(license_.pk))
        self.assertEqual((fee.payment_id, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                          fee.fee_coin_hundredths), (order.precise_settlement.payment_id, 1000, 500, 5))
        self.assertFalse(fee.reversals.exists())
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}/platform-service-fee/'
        detail = self.ok(self.client.get(path))
        self.assertEqual((detail['status'], detail['fee_coins'], detail['fee_coin_hundredths']), ('ACCRUED', 0, 5))
        with transaction.atomic():
            order.transactions.filter(tx_type=Transaction.TxType.SHOP_INCOME).update(coin_units_per_coin=10)
            detail = self.ok(self.client.get(path))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)
        with transaction.atomic():
            order.platform_service_fees.update(settled_at=fee.settled_at + timedelta(seconds=1))
            detail = self.ok(self.client.get(path))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    @override_settings(EARLY_COMPLETION_HOURS_ENABLED=True)
    def test_hourly_draft_does_not_block_ordinary_completion(self):
        order, prefix = self.start_precise_hourly_order()
        url = prefix + 'early-completion/hours/'
        self.assertEqual(self.confirm_hours(url, 1, 'draft-hourly')['state'], 'AWAITING_OTHER_PARTY')
        self.ok(self.client.post(prefix + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        self.assertEqual(self.ok(self.client.get(url))['state'], 'CLOSED_WITHOUT_AGREEMENT')
        self.assertFalse(order.refund_records.exists())

    @override_settings(EARLY_COMPLETION_HOURS_ENABLED=True)
    def test_hourly_confirmation_retains_original_threshold_version(self):
        from console.models import AdminAuditLog
        from console.test_reservation_deadlines import ReservationDeadlineConfigTest

        order, prefix = self.start_precise_hourly_order()
        url = prefix + 'early-completion/hours/'
        config_path = '/api/admin/config/hourly-completion/'
        self.login(self.admin)
        self.assertEqual(self.ok(self.client.get(config_path)), {'threshold_seconds': 2700, 'version': 0})
        original = {'threshold_seconds': 2400, 'version': 0}
        self.assertEqual(self.client.put(config_path, original, format='json').status_code, 403)
        editor = ReservationDeadlineConfigTest.client_for(self, ['dictionary:edit'])
        self.assertEqual(self.ok(editor.put(config_path, original, format='json'))['version'], 1)
        self.assertEqual(editor.put(config_path, original, format='json').status_code, 409)
        self.login(self.boss)
        self.assertEqual(self.confirm_hours(url, 2400, 'boss-threshold')['threshold_version'], 1)
        self.assertEqual(self.ok(editor.put(config_path,
            {'threshold_seconds': 2500, 'version': 1}, format='json'))['version'], 2)
        self.assertEqual(AdminAuditLog.objects.filter(resource='hourly-completion').count(), 2)
        self.login(self.provider)
        state = self.confirm_hours(url, 2400, 'provider-threshold')
        self.assertEqual((state['state'], state['threshold_seconds'], state['billable_seconds'],
                          state['refund_coins']), ('AGREED', 2400, 3600, 0))
        self.ok(self.client.post(prefix + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
        self.assertEqual(self.ok(self.client.get(url))['state'], 'APPLIED')
        self.assertFalse(order.refund_records.exists())

    def exercise_booking_lifecycle(self, *, precise=False):
        self.ok(self.recharge())
        if precise:
            from wallet.models import SystemConfig, get_platform_wallet
            from wallet.services import get_wallet
            from wallet.settlement_clocks import CONFIG_KEY

            self.service.price_unit, self.service.price, self.service.commission_rate = '小时', 150, 7
            self.service.save(update_fields=['price_unit', 'price', 'commission_rate'])
            profile = self.provider.escort_profile
            profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            provider = get_wallet(account=profile.account, user=self.provider)
            platform = get_platform_wallet()
            Wallet.objects.filter(pk__in=(provider.pk, platform.pk)).update(coin_units_per_coin=100)
            Wallet.objects.filter(account=self.accounts[self.boss.pk]).update(
                coin_units_per_coin=100, balance=210000, total_recharge=200000, total_gift=10000)
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
            })
        self.login(self.boss)
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        reservation = self.ok(self.client.post('/api/orders/reservations/', {
            'service_id': self.service.pk, 'provider_account_id': self.accounts[self.provider.pk].pk,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
        }, format='json'))
        self.login(self.provider)
        self.ok(self.client.post(f"/api/orders/reservations/{reservation['id']}/confirm/", {}, format='json'))
        self.login(self.boss)
        quote = self.ok(self.client.get(f"/api/orders/reservations/{reservation['id']}/quote/"))
        layer = get_channel_layer()
        channel = async_to_sync(layer.new_channel)()
        async_to_sync(layer.group_add)(f'account_{self.accounts[self.boss.pk].pk}', channel)
        result = self.ok(self.client.post(f"/api/orders/reservations/{reservation['id']}/convert/", {
            'client_request_id': 'reservation-wallet-precise-event' if precise else 'reservation-wallet-event',
            'expected_amount': quote['amount'],
            'expected_service': quote['service'],
            **({'coin_units_per_coin': quote['coin_units_per_coin']} if precise else {}),
        }, format='json'))
        order = Order.objects.get(pk=result['order']['id'])
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, 208500 if precise else 11000)
        expected_origin = {'id': reservation['id'], 'reservation_no': reservation['reservation_no']}
        for user, url in (
            (self.boss, f'/api/orders/orders/{order.pk}/'),
            (self.provider, f'/api/orders/orders/{order.pk}/'),
            (self.admin, f'/api/admin/orders/{order.pk}/'),
        ):
            self.login(user)
            detail = self.ok(self.client.get(url))
            origin = detail['reservation_origin']
            self.assertEqual({key: origin[key] for key in expected_origin}, expected_origin)
            if user in (self.boss, self.provider):
                self.assertTrue(origin['can_open'])
            self.assertEqual(timezone.datetime.fromisoformat(origin['start_time']), start)
            self.assertEqual(timezone.datetime.fromisoformat(origin['end_time']), start + timedelta(hours=1))
        self.login(self.boss)
        reservations = self.ok(self.client.get(f"/api/orders/reservations/{reservation['id']}/"))
        self.assertEqual((reservations['order'], reservations['order_no']), (order.pk, order.order_no))

        async def received_wallet_update():
            while True:
                try:
                    event = await asyncio.wait_for(layer.receive(channel), timeout=0.2)
                except asyncio.TimeoutError:
                    return False
                if event['type'] == 'wallet_update':
                    return event['data']['account_id'] == self.accounts[self.boss.pk].pk
        self.assertTrue(async_to_sync(received_wallet_update)(), '预约成单扣款后缺少老板钱包更新事件')

        report = self.finish(order)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        from common.mysql_test_support import mysql_settlement_time
        from engagement.confirmation import process_order
        from stores.db import transaction

        maturity = timezone.now() + timedelta(hours=73)
        clock = (mysql_settlement_time(maturity) if transaction.get_connection().vendor == 'mysql'
                 else patch('django.utils.timezone.now', return_value=maturity))
        with clock:
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 1395 if precise else 8000)
        self.assertEqual(sum(Transaction.objects.filter(order=order).values_list('amount', flat=True)), 0)
        if precise:
            self.assertEqual(list(order.transactions.order_by('pk').values_list('amount', 'coin_units_per_coin')),
                             [(-1500, 100), (1395, 100), (105, 100)])
