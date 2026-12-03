from datetime import datetime, time, timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.db.models import QuerySet
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from console.payroll_refund_performance import monthly_payment_refund_events
from console.roi_period import period_revenue
from orders.models import (
    NegotiationDecision, NegotiationExecution, NegotiationExecutionShare, Order, OrderFinancialLock, OrderRefund,
    OrderStatusLog,
)
from orders.tests import test_store_card_order_payment as card_fixture
from stores.context import current_database, store_context
from stores.db import transaction
from stores.license_features import change_feature
from wallet.models import StoreCardOrderPayment, StoreCardOrderReturn, Transaction
from wallet.store_card_models import BossCard
from wallet.test_store_card_issuance import store_card_test_settings


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires separate directory and store databases')
@store_card_test_settings
@override_settings(KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, BROADCAST_ENABLED=False,
                   PROVIDER_WECHAT_GATE_ENABLED=False, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=False,
                   NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                   PAYROLL_REFUND_ACCOUNTING_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True)
class StoreCardRevenueTest(TransactionTestCase):
    databases = card_fixture.StoreCardOrderPaymentTest.databases

    def test_original_debit_and_agreed_return_use_their_own_periods(self):
        card = card_fixture.StoreCardOrderPaymentTest(methodName='test_completed_service_first_negotiated_partial_return')
        self.addCleanup(card.doCleanups)
        card.setUp()
        change_feature(card.token, tier='BASIC', feature='VIP_GROWTH', mode='FULL')
        change_feature(card.token, tier='BASIC', feature='OPERATING_COST_ROI', mode='FULL')
        finance = card.staff_http(['roi:view'])

        order_id, _, _, _ = card.assert_card_partial_return()
        with store_context(card.store):
            order = Order.objects.get(pk=order_id)
            execution = NegotiationExecution.objects.get(refund__order=order)
            paid = order.store_card_payment
            returned = execution.store_card_return
            self.assertEqual((paid.debited_hundredths, returned.returned_hundredths), (10_000, 2_000))
            self.assertEqual(returned.payment_id, paid.pk)
            self.assertFalse(order.transactions.filter(tx_type__in=('PAY', 'REFUND')).exists())
            payment_day = timezone.localdate(paid.created_at)
            first = payment_day.replace(day=1)
            next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
            following = (next_month.replace(day=28) + timedelta(days=4)).replace(day=1)
            start, boundary, end = [timezone.make_aware(datetime.combine(day, time.min))
                                    for day in (first, next_month, following)]
            # A report must also remain a read when the optional mutex row is missing.
            with transaction.atomic():
                OrderFinancialLock.objects.all().delete()
                same_month = self.read_only_roi(card.store.database_alias, finance, first, next_month)
                self.assertIsNone(same_month['operating']['provider_cost_fen'])
                self.assertEqual(same_month['operating']['unknown_cost_order_ids'], [order_id])
                transaction.set_rollback(True)
            self.assert_totals(same_month, (1000, 200, 800))
            with patch.object(QuerySet, 'select_for_update', autospec=True,
                              side_effect=QuerySet.select_for_update) as locks:
                events = monthly_payment_refund_events(first)
            self.assertEqual([event['amount_fen'] for event in events], [1000, -200])
            self.assertTrue({NegotiationDecision, NegotiationExecutionShare}.issubset(
                call.args[0].model for call in locks.call_args_list))

            # Move only the return's journal timestamps across midnight.
            posted = boundary + timedelta(seconds=1)
            OrderRefund.objects.filter(pk=execution.refund_id).update(created_at=boundary - timedelta(seconds=1))
            NegotiationExecution.objects.filter(pk=execution.pk).update(
                created_at=boundary, termination_processed_at=posted + timedelta(seconds=1))
            Order.objects.filter(pk=order_id).update(refunded_at=posted)
            for first_day, stop_day, low, high, pay_ids, return_ids, totals in (
                (first, next_month, start, boundary, {order_id}, set(), (1000, 0, 1000)),
                (next_month, following, boundary, end, set(), {order_id}, (0, 200, -200)),
                (first, following, start, end, {order_id}, {order_id}, (1000, 200, 800)),
            ):
                with self.subTest(first=first_day, stop=stop_day):
                    detail = period_revenue(low, high)
                    self.assertEqual((detail['paid_units'], detail['refunded_units'], detail['net_units']), totals)
                    self.assertEqual(detail['payment_order_ids'], pay_ids)
                    self.assertEqual(detail['refund_order_ids'], return_ids)
                    self.assertEqual(detail['invalid_order_ids'], [])
                    self.assert_totals(self.read_roi(finance, first_day, stop_day), totals)

            with transaction.atomic():
                OrderRefund.objects.filter(pk=execution.refund_id).update(created_at=boundary)
                # Simulate persisted evidence damage while preserving the database balance constraint.
                StoreCardOrderReturn._base_manager.filter(pk=returned.pk).update(
                    returned_hundredths=1900, principal_after_hundredths=returned.principal_before_hundredths + 1900)
                self.assert_disputed(finance, next_month, following, order_id)
                self.assert_totals(self.read_roi(finance, first, next_month), (1000, 0, 1000))
                transaction.set_rollback(True)
            with transaction.atomic():
                Order.objects.filter(pk=order_id).update(refunded_at=boundary - timedelta(seconds=1))
                self.assert_disputed(finance, first, next_month, order_id)
                self.assert_disputed(finance, next_month, following, order_id)
                transaction.set_rollback(True)

        # A store without these receipts cannot inherit the first store's totals.
        with store_context(card.make_store('xinan', 'store_b')):
            empty = period_revenue(start, end)
            self.assertEqual((empty['paid_units'], empty['refunded_units'], empty['net_units']), (0, 0, 0))
            self.assertEqual(empty['order_ids'], set())

    def test_missing_debit_is_reviewed_in_post_checkout_log_month(self):
        card = card_fixture.StoreCardOrderPaymentTest(methodName='test_completed_service_first_negotiated_partial_return')
        self.addCleanup(card.doCleanups)
        card.setUp()
        change_feature(card.token, tier='BASIC', feature='OPERATING_COST_ROI', mode='FULL')
        finance = card.staff_http(['roi:view'])
        order = card.card_paid_order()
        with store_context(card.store), transaction.atomic():
            paid = order.store_card_payment
            month = timezone.localdate(paid.created_at).replace(day=1)
            stop = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
            midnight = timezone.make_aware(datetime.combine(month, time.min))
            log = order.status_logs.get(action=OrderStatusLog.Action.CREATE)
            self.assertEqual((log.operator_account_id, log.reason), (order.customer_account_id, '下单'))
            Order.objects.filter(pk=order.pk).update(created_at=midnight - timedelta(seconds=1))
            OrderStatusLog.objects.filter(pk=log.pk).update(created_at=midnight + timedelta(seconds=1))
            StoreCardOrderPayment._base_manager.filter(pk=paid.pk).delete()
            self.assert_disputed(finance, month, stop, order.pk)

            OrderStatusLog.objects.filter(pk=log.pk).update(operator_account_id=card.provider.pk)
            report = self.read_only_roi(card.store.database_alias, finance, month, stop)
            self.assert_totals(report, (0, 0, 0))
            self.assertEqual(report['operating']['revenue_review_order_ids'], [])
            transaction.set_rollback(True)

    def read_only_roi(self, alias, finance, first, stop):
        def money_rows():
            models = (Order, OrderFinancialLock, OrderRefund, NegotiationDecision, NegotiationExecution,
                      NegotiationExecutionShare, BossCard,
                      StoreCardOrderPayment, StoreCardOrderReturn, Transaction)
            return {model._meta.label: list(model.objects.order_by('pk').values()) for model in models}

        before = money_rows()
        with CaptureQueriesContext(connections[alias]) as queries, \
                patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=QuerySet.select_for_update) as locks:
            report = self.read_roi(finance, first, stop)
        self.assertEqual([call.args[0].model._meta.label for call in locks.call_args_list], [])
        self.assertTrue(queries.captured_queries)
        forbidden = [entry['sql'] for entry in queries if 'FOR UPDATE' in entry['sql'].upper()
                     or entry['sql'].split()[0].upper() not in ('SELECT', 'BEGIN', 'COMMIT', 'SAVEPOINT', 'RELEASE', 'ROLLBACK')]
        self.assertEqual(forbidden, [])
        self.assertEqual(money_rows(), before)
        print(f'{alias} operating GET {first} to {stop}: {len(queries)} statements, '
              f'0 writes, 0 lock requests, {len(before)} tables unchanged, '
              f'{len(before[OrderFinancialLock._meta.label])} mutex rows')
        return report

    def read_roi(self, finance, first, stop):
        result = finance.get('/api/admin/operating-roi/', {
            'start_date': first.isoformat(), 'end_date': (stop - timedelta(days=1)).isoformat(),
        })
        self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)
        return result.data['data']

    def assert_totals(self, report, expected):
        keys = ('paid_consumption_fen', 'refunded_consumption_fen', 'net_consumption_fen')
        for section in ('roas', 'operating'):
            self.assertEqual(tuple(report[section][key] for key in keys), expected)

    def assert_disputed(self, finance, first, stop, order_id):
        report = self.read_only_roi(current_database(), finance, first, stop)
        self.assert_totals(report, (None, None, None))
        self.assertEqual(report['operating']['revenue_review_order_ids'], [order_id])
        self.assertIsNone(report['operating']['profit_fen'])
