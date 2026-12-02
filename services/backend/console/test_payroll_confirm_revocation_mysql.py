"""Verify that a queued payroll confirmation respects a committed role change."""
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep
from unittest import skipUnless

from django.db import connection
from django.test import TransactionTestCase, override_settings

from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console import test_payroll_late_activity
from console.models import AdminAuditLog
from console.payroll_event_barrier import lock_payment_refund_events
from console.payroll_models import (
    PayrollEventBarrier, PayrollRefundApplication, PayrollRefundDeduction,
    PayrollRefundPerformanceAdjustment, PayrollRefundPerformanceApplication,
    PayrollRefundPerformanceRevision, PayrollRun,
)
from orders.models import Order, OrderStatusLog
from orders.tests import test_negotiation_execution
from orders.tests.test_addon_configuration import staff_client
from stores.context import resolve_store, store_context
from stores.db import transaction
from wallet.models import Transaction


CONFIRM_URL = '/api/admin/payroll/confirm/'


def connection_id():
    with connection.cursor() as cursor:
        cursor.execute('SELECT CONNECTION_ID()')
        return cursor.fetchone()[0]


@skipUnless(connection.vendor == 'mysql', 'Requires isolated MySQL row locks')
@override_settings(
    PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True, PAYROLL_REFUND_ACCOUNTING_ENABLED=True,
    NEGOTIATION_PROPOSAL_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
    LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'], KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class PayrollConfirmRevocationMySQLTest(TransactionTestCase):
    def test_waiting_confirmation_rechecks_revoked_permission_before_writing(self):
        require_disposable_mysql(connection)
        store = resolve_store('shenglang')
        self.assertEqual(store.database_alias, connection.alias)
        self.enterContext(store_context(store))
        PayrollEventBarrier.objects.get_or_create(pk=1)

        salary = test_payroll_late_activity.LateActivityPayrollTest(
            methodName='test_confirmed_month_late_exam_and_aftersale_paid_once_using_original_terms')
        salary.setUp()
        salary.plan.dispatch_day_bps = salary.plan.dispatch_night_bps = 100
        salary.plan.save(update_fields=['dispatch_day_bps', 'dispatch_night_bps'])
        salary.assign(salary.original_text)
        flow = test_negotiation_execution.NegotiationExecutionPostingTests(
            methodName='test_posts_boss_refund_wallet_and_cash_deposit_once_in_one_transaction')
        flow.setUp()
        Order.objects.filter(pk=flow.order.pk).update(created_at=salary.original_time)
        Transaction.objects.filter(order=flow.order, tx_type='PAY').update(created_at=salary.original_time)
        event = OrderStatusLog.objects.create(order=flow.order, action='CREATE', operator_account=salary.worker)
        OrderStatusLog.objects.filter(pk=event.pk).update(created_at=salary.original_time)
        attribution = salary.client.post('/api/admin/salary-activities/', {
            'kind': 'DISPATCH', 'account': salary.worker.pk, 'source_id': flow.order.pk, 'reason': '核实原月派单',
        }, format='json')
        self.assertEqual(attribution.status_code, 201, attribution.data)
        original = PayrollRun.objects.get(pk=salary.confirm(salary.original_text)['run_id'])
        salary.assign(salary.current_text)
        refund = flow.execute(*flow.accepted(1000))

        preview = salary.client.get('/api/admin/payroll/preview/', {'month': salary.current_text})
        self.assertEqual(preview.status_code, 200, preview.data)
        data = preview.data['data']
        self.assertTrue(data['can_confirm'], data['warnings'])
        entries = data['lines'][0]['refund_deduction_plan']['entries']
        self.assertEqual([(row['kind'], row['refund_id'], row['amount_fen']) for row in entries],
                         [('COMMISSION', refund.refund_id, 10)])

        actor = preview.wsgi_request.account
        role = actor.admin_membership.roles.get()
        original_permissions = role.permissions
        self.assertIn('salary:confirm', original_permissions)
        remaining_permissions = [permission for permission in original_permissions if permission != 'salary:confirm']
        revoker = staff_client(['role:edit'])
        role_url = f'/api/admin/roles/{role.pk}/'
        successful_audits = AdminAuditLog.objects.filter(
            path=CONFIRM_URL, method='POST', status_code__gte=200, status_code__lt=300)
        self.assertEqual(successful_audits.filter(operator_account=actor).count(), 1)

        def revoke():
            try:
                with store_context(store), transaction.atomic():
                    session = connection_id()
                    result = revoker.patch(role_url, {'permissions': remaining_permissions}, format='json')
                return session, result
            finally:
                connection.close()

        def assert_denied_after_wait(payload):
            prior_audit_ids = list(successful_audits.values_list('pk', flat=True))
            confirmation_session = Queue()

            def confirm():
                try:
                    with store_context(store):
                        confirmation_session.put(connection_id())
                        return salary.client.post(CONFIRM_URL, payload, format='json')
                finally:
                    connection.close()

            # A holds the shared barrier while B waits for the exclusive lock.
            # C commits the role edit before A ends its transaction.
            with ThreadPoolExecutor(max_workers=2) as workers:
                with transaction.atomic():
                    holder_id = connection_id()
                    lock_payment_refund_events()
                    confirmation = workers.submit(confirm)
                    waiting_id = confirmation_session.get(timeout=10)
                    deadline = monotonic() + 10
                    while not mysql_locking_sessions(connection, 'console_payrolleventbarrier', session_id=waiting_id):
                        if confirmation.done():
                            status = confirmation.result().status_code
                            self.fail(f'Confirmation returned HTTP {status} before waiting on the barrier')
                        if monotonic() >= deadline:
                            self.fail(f'MySQL connection {waiting_id} did not wait on the payroll event barrier')
                        sleep(0.05)

                    revoker_id, revoked = workers.submit(revoke).result(timeout=10)
                    self.assertEqual(len({holder_id, waiting_id, revoker_id}), 3)
                    self.assertEqual(revoked.status_code, 200, revoked.data)
                    self.assertEqual(revoked['X-Store-Slug'], store.slug)
                    role.refresh_from_db(fields=['permissions'])
                    self.assertEqual(role.permissions, remaining_permissions)
                    self.assertFalse(confirmation.done())
                    self.assertEqual(
                        mysql_locking_sessions(connection, 'console_payrolleventbarrier', session_id=waiting_id),
                        [waiting_id],
                    )
                    print(f'MySQL payroll month={payload["month"]} holder={holder_id} '
                          f'confirmation={waiting_id} revoker={revoker_id}')
                response = confirmation.result(timeout=15)

            for label, rows in (
                ('new payroll', PayrollRun.objects.exclude(pk=original.pk)),
                ('commission deduction', PayrollRefundDeduction.objects.all()),
                ('commission application', PayrollRefundApplication.objects.all()),
                ('performance adjustment', PayrollRefundPerformanceAdjustment.objects.all()),
                ('performance application', PayrollRefundPerformanceApplication.objects.all()),
                ('performance revision', PayrollRefundPerformanceRevision.objects.all()),
                ('successful confirmation audit', successful_audits.exclude(pk__in=prior_audit_ids)),
            ):
                with self.subTest(writes=label):
                    self.assertEqual(rows.count(), 0)
            with self.subTest(result='original payroll'):
                saved = PayrollRun.objects.get(pk=original.pk)
                self.assertEqual((saved.fingerprint, saved.snapshot), (original.fingerprint, original.snapshot))
            with self.subTest(result='permission denied'):
                self.assertEqual((response.status_code, response.get('X-Store-Slug')), (403, store.slug), response.data)
                self.assertNotIn('run_id', response.data.get('data') or {})

        with self.subTest(operation='replay'):
            assert_denied_after_wait({'month': salary.original_text, 'fingerprint': original.fingerprint})
        restored = revoker.patch(role_url, {'permissions': original_permissions}, format='json')
        self.assertEqual(restored.status_code, 200, restored.data)
        with self.subTest(operation='confirm'):
            assert_denied_after_wait({'month': salary.current_text, 'fingerprint': data['fingerprint']})
