from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from console.payroll_refund_performance import monthly_payment_refund_events
from engagement.confirmation import aftersale_deadline, process_order
from engagement.models import DefaultPaymentSource
from orders.precise_settlement_models import OrderPreciseSettlementShare
from orders.tests import test_main_order_waiver as fixture
from stores.context import store_context
from wallet.models import IdempotencyKey, ProviderReport, Wallet, get_platform_wallet


@override_settings(**fixture.WAIVER_SETTINGS)
class PartialMainOrderWaiverTest(fixture.WaiverFixture, APITestCase):
    use_hundredth_wallets = fixture.MainOrderWaiverTest.use_hundredth_wallets

    def setUp(self):
        super().setUp()
        self.enterContext(store_context(fixture.waiver_store('shenglang', fixture.STORE_ALIAS)))
        self.prepare_store('sl.esports.club')

    def request_body(self, order, coins, *, key='partial-waiver'):
        units = self.provider_wallet.coin_units_per_coin
        return self.payload(order, refund_amount=coins * units, coin_units_per_coin=units,
                            client_request_id=key, reason='同店审批部分免单')

    def approve_original_report(self, order):
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        path = f'/api/wallet/reports/{report.pk}/'
        self.login(self.provider)
        self.ok(self.client.post(path + 'images/', {'kind': 'RESULT', 'image': fixture.flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(path + 'submit/'))
        self.login(self.admin)
        pending = self.ok(self.client.get(f'/api/admin/reports/{report.pk}/'))
        self.assertEqual(pending['order_approval_block_reason'], '')
        blocked = self.ok(self.client.get('/api/admin/reports/', {'status': 'PENDING', 'order_blocked': '1'}))
        self.assertEqual(blocked['list'], [])
        return self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))

    def mature(self, order):
        self.approve_original_report(order)
        when = max(timezone.now(), aftersale_deadline(order)) + timedelta(days=4)
        with fixture.flow.settlement_time(when):
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)

    def test_partial_40_keeps_completion_and_original_report_until_real_payout(self):
        order = self.completed_order()
        before = order.completed_at
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '原订单售后申请', 'client_request_id': 'partial-origin-case',
        }, format='json'))
        self.login(self.admin)
        body = self.request_body(order, 40)
        posted = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((posted['status'], posted['refund_amount'], posted['pending_deduction'],
                          posted['wallet_deduction'], posted['deposit_deduction']), ('POSTED', 400, 400, 0, 0))
        self.assertEqual(posted['case_id'], case['id'])
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.completed_at, order.settled_at),
                         ('COMPLETED', 'PARTIALLY_REFUNDED', before, None))
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.amount, refund.benefit_effects['source']),
                         (400, 400, 'FREE_ORDER'))
        funding = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((funding.refunded_amount, funding.allocation.lot.remaining), (400, 4400))
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'), [('PAY', -1000), ('REFUND', 400)])

        self.login(self.boss)
        row = self.ok(self.client.get('/api/orders/orders/', {'status': 'completed'}))[0]
        self.assertEqual((row['id'], row['fully_waived']), (order.pk, False))
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 1)

        self.mature(order)
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                              [('PAY', -1000), ('REFUND', 400), ('INCOME', 300), ('SHOP_INCOME', 300)])
        self.assertEqual(order.provider_reports.get().payout_amount, 700)
        self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 500)
        self.assertEqual(get_platform_wallet().balance, 400)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.completed_order_count, 1)
        self.login(self.admin)
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
        self.assertEqual(order.transactions.count(), 4)

    def test_each_partial_approval_consumes_the_actual_remaining_amount(self):
        order = self.completed_order()
        self.login(self.admin)
        first = self.request_body(order, 30, key='partial-waiver-30')
        second = self.request_body(order, 20, key='partial-waiver-20')
        a = self.ok(self.client.post(self.route, first, format='json'))
        invalid = self.client.post(self.route, self.request_body(order, 71, key='partial-over-limit'), format='json')
        self.assertEqual(invalid.status_code, 400)
        b = self.ok(self.client.post(self.route, second, format='json'))
        self.assertNotEqual(a['approval_id'], b['approval_id'])
        self.assertEqual(self.ok(self.client.post(self.route, first, format='json')), a)
        self.assertEqual(self.ok(self.client.post(self.route, second, format='json')), b)
        self.assertEqual(self.client.post(self.route, {**second, 'refund_amount': 210}, format='json').status_code, 409)
        self.assertEqual(list(order.refund_records.order_by('pk').values_list('amount', flat=True)), [300, 200])
        funding = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((funding.refunded_amount, funding.amount - funding.refunded_amount), (500, 500))
        self.mature(order)
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
            [('PAY', -1000), ('REFUND', 300), ('REFUND', 200), ('INCOME', 200), ('SHOP_INCOME', 300)])

    def test_two_partial_waivers_then_final_balance_replays_each_receipt(self):
        self.use_hundredth_wallets()
        paid_at = timezone.make_aware(datetime(2026, 11, 30, 23, 45))
        first_at, second_at, final_at = (paid_at + timedelta(minutes=offset) for offset in (5, 20, 25))
        with fixture.flow.settlement_time(paid_at):
            order = self.completed_order(available=210)
        self.assertLess(final_at, aftersale_deadline(order))
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((payment.amount, payment.coin_units_per_coin), (-10000, 100))
        work_logs = order.status_logs.filter(action__in=('START', 'COMPLETE')).order_by('pk').values_list(
            'pk', 'action', 'from_status', 'to_status', 'operator_account_id', 'created_at',
        )
        original_work_logs = list(work_logs.all())
        self.assertEqual([row[1] for row in original_work_logs], ['START', 'COMPLETE'])
        original_work_times = (order.in_service_at, order.completed_at)

        requests = [self.request_body(order, amount, key=f'cumulative-waiver-{amount}')
                    for amount in (30, 20, 50)]
        credits = order.refund_records.order_by('pk').values_list(
            'client_request_id', 'customer_transaction__wallet_id', 'customer_transaction__amount',
            'customer_transaction__created_at',
        )
        expected_credits = [(body['client_request_id'], payment.wallet_id, body['refund_amount'], at.astimezone(UTC))
                            for body, at in zip(requests, (first_at, second_at, final_at))]
        receipts = []
        self.login(self.admin)
        for body, at in zip(requests[:2], (first_at, second_at)):
            with fixture.flow.settlement_time(at):
                receipts.append(self.ok(self.client.post(self.route, body, format='json')))
        self.assertEqual([(row['status'], row['remaining_refundable'], row['pending_remaining']) for row in receipts],
                         [('POSTED', 7000, 4000), ('POSTED', 5000, 2000)])
        with fixture.flow.settlement_time(second_at + timedelta(minutes=1)):
            for body, receipt in zip(requests[:2], receipts):
                self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), receipt)
        self.assertEqual(list(credits.all()), expected_credits[:2])
        self.assertFalse(order.transactions.filter(tx_type='INCOME', amount__gt=0).exists())
        self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 2100)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.deposit_paid, 100)
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 1)

        def monthly_amounts(start, end):
            period = self.operating_roi(start, end)
            return (period['paid_consumption_fen'], period['refunded_consumption_fen'], period['net_consumption_fen'])

        self.login(self.admin)
        november = ('2026-11-01', '2026-11-30')
        december = ('2026-12-01', '2026-12-31')
        self.assertEqual(monthly_amounts(*november), (1000, 300, 700))
        self.assertEqual(monthly_amounts(*december), (0, 200, -200))

        with fixture.flow.settlement_time(final_at):
            response = self.client.post(self.route, requests[2], format='json')
        self.assertEqual((response.status_code, list(credits.all()), monthly_amounts(*december)),
                         (200, expected_credits, (0, 700, -700)), response.data)
        final = self.ok(response)
        receipts.append(final)
        self.assertEqual((final['status'], final['remaining_refundable'], final['pending_deduction'],
                          final['wallet_deduction'], final['deposit_deduction']), ('POSTED', 0, 2000, 2100, 900))
        self.assertEqual(len({row['approval_id'] for row in receipts}), 3)
        self.assertEqual(list(order.refund_records.order_by('pk').values_list('pk', flat=True)),
                         [row['refund_id'] for row in receipts])
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, payment.balance_before)
        self.profile.refresh_from_db()
        self.assertEqual((Wallet.objects.get(pk=self.provider_wallet.pk).balance, self.profile.deposit_paid), (0, 10))

        order.refresh_from_db()
        self.assertEqual((order.in_service_at, order.completed_at), original_work_times)
        self.assertEqual(list(work_logs.all()), original_work_logs)
        self.login(self.boss)
        details = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((details['status'], details['payment_status'], details['fully_waived']),
                         ('COMPLETED', 'REFUNDED', True))
        summary = details['refund_summary']
        self.assertEqual((summary['refund_count'], summary['amount'], summary['remaining_amount']),
                         (3, 100 * summary.get('coin_units_per_coin', 10), 0))
        self.assertCountEqual([(row['id'], row['client_request_id']) for row in summary['records']],
                              [(receipt['refund_id'], body['client_request_id'])
                               for receipt, body in zip(receipts, requests)])
        rows = self.ok(self.client.get('/api/orders/orders/', {'status': 'completed'}))
        self.assertEqual([(row['id'], row['status'], row['fully_waived']) for row in rows],
                         [(order.pk, 'COMPLETED', True)])
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)

        self.login(self.admin)
        january_replay = timezone.make_aware(datetime(2027, 1, 4, 12))
        with fixture.flow.settlement_time(january_replay):
            for body, receipt in zip(requests, receipts):
                self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), receipt)
            self.assertEqual(monthly_amounts(*november), (1000, 300, 700))
            self.assertEqual(monthly_amounts(*december), (0, 700, -700))
            self.assertEqual(monthly_amounts('2027-01-01', '2027-01-31'), (0, 0, 0))
        self.assertEqual(list(credits.all()), expected_credits)

    def test_percent_book_partial_waits_for_shortfall_then_pays_zero_without_losing_completion(self):
        self.use_hundredth_wallets()
        order = self.completed_order(available=140)
        self.login(self.admin)
        body = self.request_body(order, 95)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 100))
        self.assertFalse(order.refund_records.exists())
        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -10000)])

        self.fund_provider(10, 'partial-waiver-supplement')
        self.login(self.admin)
        posted = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((posted['status'], posted['approval_id'], posted['pending_deduction'],
                          posted['wallet_deduction'], posted['deposit_deduction']),
                         ('POSTED', pending['approval_id'], 7000, 1500, 1000))
        self.mature(order)
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'), [
            ('PAY', -10000), ('REFUND', 9500), ('REFUND', -1500), ('DEPOSIT_INCOME', -1000), ('SHOP_INCOME', 3000),
        ])
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.completed_order_count, self.profile.deposit_paid), (1, 0))
        precise = OrderPreciseSettlementShare.objects.get(settlement__order=order)
        self.assertEqual((precise.zero_waiver_refund_id, precise.income_transaction_id), (posted['refund_id'], None))
        self.assertEqual((posted['remaining_refundable'], Wallet.objects.get(account=self.buyer).balance), (500, 49500))
        self.login(self.admin)
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)

    def test_second_approval_failure_restores_first_receipt_and_source_balance(self):
        order = self.completed_order()
        self.login(self.admin)
        first = self.request_body(order, 30, key='partial-wallet-30')
        second = self.request_body(order, 20, key='partial-wallet-20')
        posted = self.ok(self.client.post(self.route, first, format='json'))
        case = order.aftersales.get()
        with patch('orders.main_order_waiver.verify_posted_waiver', side_effect=ValueError('测试回滚免单返款')):
            self.assertEqual(self.client.post(self.route, second, format='json').status_code, 400)
        case.refresh_from_db()
        self.assertEqual((case.status, case.client_request_id), ('PARTIALLY_REFUNDED', first['client_request_id']))
        self.assertFalse(IdempotencyKey.objects.filter(request_id=second['client_request_id']).exists())
        self.assertEqual(Wallet.objects.get(account=self.buyer).balance, 4300)
        self.assertEqual(DefaultPaymentSource.objects.get(snapshot__order=order).refunded_amount, 300)
        self.assertEqual(list(order.refund_records.values_list('pk', flat=True)), [posted['refund_id']])
        ordinary = self.client.post(f'/api/admin/orders/{order.pk}/refund/', {
            'refund_amount': 200, 'reason': '核对同一原付款', 'client_request_id': first['client_request_id'],
        }, format='json')
        self.assertEqual((ordinary.data['code'], ordinary.data['errorCode']), (409, 'REFUND_REQUEST_CONFLICT'))
        for invalid in (self.request_body(order, 71, key='partial-over-remaining'),
                        {**self.request_body(order, 20, key='partial-non-integer'), 'refund_amount': 205}):
            self.assertEqual(self.client.post(self.route, invalid, format='json').status_code, 400)
        self.assertEqual(self.ok(self.client.post(self.route, first, format='json')), posted)
        self.assertEqual(self.ok(self.client.post(self.route, second, format='json'))['remaining_refundable'], 500)

    def test_each_actual_credit_is_counted_once_in_its_refund_month(self):
        self.use_hundredth_wallets()
        paid_at = timezone.make_aware(datetime(2026, 11, 30, 23, 45))
        first_at, second_at = paid_at + timedelta(minutes=5), paid_at + timedelta(minutes=20)
        with fixture.flow.settlement_time(paid_at):
            order = self.completed_order()
        self.login(self.admin)
        first = self.request_body(order, 30, key='partial-period-30')
        second = self.request_body(order, 20, key='partial-period-20')
        with fixture.flow.settlement_time(first_at):
            a = self.ok(self.client.post(self.route, first, format='json'))
        with fixture.flow.settlement_time(second_at):
            b = self.ok(self.client.post(self.route, second, format='json'))
        self.mature(order)
        prior = monthly_payment_refund_events(paid_at.date().replace(day=1))
        later = monthly_payment_refund_events(second_at.date().replace(day=1))
        self.assertEqual([(row['kind'], row['occurred_at'], row['amount_fen']) for row in prior],
                         [('PAYMENT', paid_at, 1000), ('REFUND', first_at, -300)])
        self.assertEqual([(row['kind'], row['occurred_at'], row['amount_fen']) for row in later],
                         [('REFUND', second_at, -200)])
        fields = ('paid_consumption_fen', 'refunded_consumption_fen', 'net_consumption_fen',
                  'provider_cost_fen', 'unknown_cost_order_ids')
        nov = self.operating_roi('2026-11-01', '2026-11-30')
        dec = self.operating_roi('2026-12-01', '2026-12-31')
        self.assertEqual(tuple(nov[key] for key in fields), (1000, 300, 700, 400, []))
        self.assertEqual(tuple(dec[key] for key in fields), (0, 200, -200, -200, []))
        self.assertEqual(self.ok(self.client.post(self.route, first, format='json')), a)
        self.assertEqual(self.ok(self.client.post(self.route, second, format='json')), b)
        self.login(self.boss)
        details = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((details['status'], details['fully_waived']), ('COMPLETED', False))
        source = details['refund_summary']
        self.assertEqual((source['refund_count'], source['remaining_amount']),
                         (2, 50 * source.get('coin_units_per_coin', 10)))
        self.assertEqual([(row['wallet_credit']['amount'], row['wallet_credit']['coin_units_per_coin'])
                          for row in source['records']], [(2000, 100), (3000, 100)])
