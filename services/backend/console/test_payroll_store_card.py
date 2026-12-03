from datetime import datetime, time, timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from console.dictionary_models import BusinessDictionaryItem
from console.payroll_calculation import plan_snapshot
from console.payroll_models import PayrollEventBarrier, PayrollRun, SalaryActivity, SalaryAssignment, SalaryPlan
from console.payroll_refund_performance import monthly_payment_refund_events
from orders.models import Order, OrderRefund, OrderStatusLog
from orders.tests import test_store_card_order_payment as card_fixture
from orders.tests.factories import make_order
from stores.context import store_context
from stores.db import transaction
from wallet.models import BossCard, StoreCardOrderPayment, StoreCardOrderReturn, Transaction, Wallet
from wallet.test_store_card_issuance import store_card_test_settings


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires separate directory and store databases')
@store_card_test_settings
@override_settings(PAYROLL_REFUND_ACCOUNTING_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   BROADCAST_ENABLED=False, PROVIDER_WECHAT_GATE_ENABLED=False,
                   DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False, ORDER_PLATFORM_SERVICE_FEE_ENABLED=False,
                   WALLET_HUNDREDTHS_API_ENABLED=False)
class StoreCardPayrollTest(TransactionTestCase):
    databases = card_fixture.StoreCardOrderPaymentTest.databases
    reset_sequences = True

    @staticmethod
    def store_financial_state():
        return {
            model.__name__: list(model.objects.order_by('pk').values())
            for model in (PayrollRun, Order, OrderRefund, BossCard, StoreCardOrderPayment,
                          StoreCardOrderReturn, Wallet, Transaction)
        }

    def test_prestart_card_return_preserves_unassigned_monthly_payroll(self):
        card = card_fixture.StoreCardOrderPaymentTest(
            methodName='test_staff_prestart_full_refund_restores_only_the_paid_card_once')
        self.addCleanup(card.doCleanups)
        card.setUp()
        order = card.card_paid_order()
        payer = card.staff_http(['order:view', 'order:refund'])
        operator = card.staff_http(['salary:view', 'salary:confirm'])
        quote = payer.get(f'/api/admin/orders/{order.pk}/refund-preview/')
        self.assertEqual(quote.data['code'], 0, quote.data)
        payload = {'reason': '隔离实退原卡', 'client_request_id': 'payroll-original-card-cancel',
                   'plan_token': quote.data['data']['plan_token']}
        response = payer.post(f'/api/admin/orders/{order.pk}/refund/', payload, format='json')
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)

        with store_context(card.store):
            order.refresh_from_db()
            paid = StoreCardOrderPayment.objects.get(order=order)
            refund = order.refund_records.get()
            returned = StoreCardOrderReturn.objects.get(refund=refund, payment=paid)
            self.assertEqual((paid.debited_hundredths, returned.returned_hundredths), (10_000, 10_000))
            self.assertEqual(paid.principal_before_hundredths, returned.principal_after_hundredths)
            self.assertFalse(order.transactions.exists())
            self.assertFalse(SalaryActivity.objects.filter(order=order).exists())
            position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='CARD_PAYROLL', name='门店绩效')
            plan = SalaryPlan.objects.create(position=position, name='门店绩效',
                                             target_scope='STORE', target_fen=1000, performance_fen=500, base_fen=1400)
            month = timezone.localdate(paid.created_at).replace(day=1)
            SalaryAssignment.objects.create(month=month, account=refund.operator_account, plan=plan,
                                            plan_snapshot=plan_snapshot(plan), created_by=refund.operator_account)
            params = {'month': month.strftime('%Y-%m')}
            preview = operator.get('/api/admin/payroll/preview/', params)
            self.assertEqual(preview.status_code, 200, preview.data)
            line, = preview.data['data']['lines']
            self.assertEqual((line['performance_basis_fen'], line['total_fen']), (0, 1400))
            events = monthly_payment_refund_events(month)
            self.assertEqual([(event['kind'], event['id'], event['account_id'], event['amount_fen'])
                              for event in events],
                             [('PAYMENT', paid.pk, None, 1000), ('REFUND', refund.pk, None, -1000)])
            with self.subTest('posting-time cutoff'):
                self.assertEqual(events[1]['occurred_at'], order.refunded_at)
                self.assertEqual(monthly_payment_refund_events(month, period_end=order.refunded_at), events[:1])
                self.assertEqual(monthly_payment_refund_events(month, cutoff=order.refunded_at), events)

            later = timezone.localtime(order.refunded_at).replace(day=28) + timedelta(days=4)
            approval = order.status_logs.get(action=OrderStatusLog.Action.REFUND)
            next_month = later.date().replace(day=1)
            midnight = timezone.make_aware(datetime.combine(next_month, time.min))
            posted = midnight + timedelta(seconds=1)
            with self.subTest('refund entry after midnight'), transaction.atomic():
                type(refund).objects.filter(pk=refund.pk).update(created_at=midnight - timedelta(seconds=1))
                Order.objects.filter(pk=order.pk).update(refunded_at=posted)
                OrderStatusLog.objects.filter(pk=approval.pk).update(created_at=posted + timedelta(seconds=1))
                self.assertEqual(monthly_payment_refund_events(month), events[:1])
                self.assertEqual(monthly_payment_refund_events(next_month),
                                 [{**events[1], 'occurred_at': posted}])
                self.assertEqual(monthly_payment_refund_events(next_month, period_end=posted), [])
                SalaryAssignment.objects.create(month=next_month, account=refund.operator_account, plan=plan,
                                                plan_snapshot=plan_snapshot(plan), created_by=refund.operator_account)
                for period, basis, total in ((month, 1000, 1900), (next_month, -1000, 1400)):
                    response = operator.get('/api/admin/payroll/preview/', {'month': period.strftime('%Y-%m')})
                    self.assertEqual(response.status_code, 200, response.data)
                    row, = response.data['data']['lines']
                    self.assertEqual((row['performance_basis_fen'], row['total_fen']), (basis, total))
                self.assertFalse(PayrollRun.objects.exists())
                transaction.set_rollback(True)

            with self.subTest('only the approval log follows the boundary'), transaction.atomic():
                OrderStatusLog.objects.filter(pk=approval.pk).update(created_at=posted)
                self.assertEqual(monthly_payment_refund_events(month), events)
                self.assertEqual(monthly_payment_refund_events(next_month), [])
                transaction.set_rollback(True)

            other_store = card.make_store('xinan', 'store_b')
            with patch.dict(vars(card), store=other_store):
                card.prepare_card_order_owner()
                other_order = card.card_paid_order()
                other_operator = card.staff_http(['salary:view', 'salary:confirm'])
                with store_context(other_store):
                    other_paid = StoreCardOrderPayment.objects.get(order=other_order)
                    other_request_id = other_paid.request.request_id
                    other_position = BusinessDictionaryItem.objects.create(
                        type='SALARY_POSITION', code='CARD_PAYROLL', name='兴安工资')
                    other_plan = SalaryPlan.objects.create(position=other_position, name='兴安工资', base_fen=1600)
                    SalaryAssignment.objects.create(month=month, account=card.sale.clerk, plan=other_plan,
                                                    plan_snapshot=plan_snapshot(other_plan), created_by=card.sale.clerk)
            self.assertEqual((other_order.pk, other_paid.pk, other_paid.card_id, other_request_id),
                             (order.pk, paid.pk, paid.card_id, paid.request.request_id))
            self.assertNotEqual(other_order.order_no, order.order_no)

            if connection.vendor == 'sqlite':
                self.enterContext(patch('console.payroll_event_barrier._acquire'))
            else:
                PayrollEventBarrier.objects.get_or_create(pk=1)
                with store_context(other_store):
                    PayrollEventBarrier.objects.get_or_create(pk=1)
            self.enterContext(override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True))
            preview_url = '/api/admin/payroll/preview/'
            confirm_url = '/api/admin/payroll/confirm/'
            with store_context(other_store):
                other_preview = other_operator.get(preview_url, params).data['data']
                other_confirm = other_operator.post(confirm_url, {**params, 'fingerprint': other_preview['fingerprint']},
                                                     format='json')
                self.assertEqual(other_confirm.status_code, 200, other_confirm.data)
                self.assertEqual(other_confirm.data['data']['lines'][0]['total_fen'], 1600)
                other_state = self.store_financial_state()
                self.assertEqual(len(other_state['PayrollRun']), 1)

            preview = operator.get(preview_url, params).data['data']
            self.assertTrue(preview['can_confirm'], preview['warnings'])
            confirm = {**params, 'fingerprint': preview['fingerprint']}

            def assert_first_confirmation_rejected(message):
                local_state = self.store_financial_state()
                self.assertEqual(len(local_state['PayrollRun']), 0)
                denied = operator.post(confirm_url, confirm, format='json')
                self.assertEqual(denied.status_code, 400, denied.data)
                self.assertIn(message, denied.data['msg'])
                self.assertEqual(self.store_financial_state(), local_state)
                with store_context(other_store):
                    self.assertEqual(self.store_financial_state(), other_state)

            for record, changes in (
                (order, {'refunded_at': later}),
                (refund, {'created_at': later}),
            ):
                with self.subTest(changes=changes), transaction.atomic():
                    type(record).objects.filter(pk=record.pk).update(**changes)
                    blocked = operator.get('/api/admin/payroll/preview/', params)
                    self.assertEqual(blocked.status_code, 400, blocked.data)
                    self.assertIn('原返款时点待核对', blocked.data['msg'])
                    with self.assertRaisesRegex(ValidationError, '原返款时点待核对'):
                        monthly_payment_refund_events(next_month)
                    assert_first_confirmation_rejected('原返款时点待核对')
                    transaction.set_rollback(True)

            with transaction.atomic():
                unrelated = order.status_logs.create(action=OrderStatusLog.Action.REFUND, reason='其他状态备注')
                OrderStatusLog.objects.filter(pk=unrelated.pk).update(created_at=later)
                self.assertEqual(monthly_payment_refund_events(next_month), [])
                transaction.set_rollback(True)

            with transaction.atomic():
                missing = make_order(card.buyer, service=card.service, customer_account=card.account,
                    funding_confirmation=order.funding_confirmation, payment_status=Order.PaymentStatus.PAID)
                self.assertFalse(missing.transactions.exists())
                self.assertFalse(missing.refund_records.exists())
                blocked = operator.get('/api/admin/payroll/preview/', params)
                self.assertEqual(blocked.status_code, 400, blocked.data)
                self.assertIn('原扣款凭证待核对', blocked.data['msg'])
                self.assertFalse(PayrollRun.objects.exists())
                transaction.set_rollback(True)

            with self.subTest('payment evidence in current month with missing card debit'), transaction.atomic():
                missing = make_order(card.buyer, service=card.service, customer_account=card.account,
                    funding_confirmation=order.funding_confirmation, payment_status=Order.PaymentStatus.PAID)
                first = timezone.make_aware(datetime.combine(month, time.min))
                Order.objects.filter(pk=missing.pk).update(created_at=first - timedelta(seconds=1))
                paid_log = OrderStatusLog.objects.create(order=missing, action=OrderStatusLog.Action.CREATE,
                    from_status=Order.Status.PENDING, to_status=Order.Status.PENDING, reason='下单',
                    operator=card.buyer, operator_account=card.account)
                OrderStatusLog.objects.filter(pk=paid_log.pk).update(created_at=first)
                self.assertFalse(missing.transactions.exists())
                self.assertFalse(missing.refund_records.exists())
                blocked = operator.get('/api/admin/payroll/preview/', params)
                self.assertEqual(blocked.status_code, 400, blocked.data)
                self.assertIn('原扣款凭证待核对', blocked.data['msg'])
                self.assertEqual(monthly_payment_refund_events(next_month), [])
                assert_first_confirmation_rejected('原扣款凭证待核对')
                transaction.set_rollback(True)

            self.assertEqual(operator.get(preview_url, params).data['data'], preview)
            response = operator.post(confirm_url, confirm, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['run_id'], other_confirm.data['data']['run_id'])
            self.assertEqual(operator.post(confirm_url, confirm, format='json').data, response.data)
            changed = '0' if confirm['fingerprint'][0] != '0' else '1'
            wrong_fingerprint = changed + confirm['fingerprint'][1:]
            conflict = operator.post(confirm_url, {**confirm, 'fingerprint': wrong_fingerprint}, format='json')
            self.assertEqual(conflict.status_code, 409, conflict.data)
            self.assertEqual(PayrollRun.objects.count(), 1)
            self.assertEqual(PayrollRun.objects.get(month=month).snapshot, preview)
            with store_context(other_store):
                self.assertEqual(self.store_financial_state(), other_state)
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(refunded_at=later)
                replay = operator.post(confirm_url, confirm, format='json')
                self.assertEqual(replay.data, response.data)
                transaction.set_rollback(True)
