"""Refund a paid ordinary H5 order through the existing case while control is offline."""
from types import SimpleNamespace
from unittest import skipUnless

from django.conf import settings
from django.db import DatabaseError, InterfaceError, connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from orders.models import AfterSale, Order, OrderRefund
from orders.tests.factories import make_console_user
from wallet.models import Transaction, Wallet

from . import test_h5_order_entitlement as ordinary
from . import test_h5_physical_control_outage as physical
from .context import resolve_store, store_context
from .test_certificate_admission_mysql import _stop_registered_control

REFUND_REQUEST = 'physical-h5-old-order-refund'


@skipUnless(
    settings.ISOLATED_CONTROL_PLANE and physical.ALIASES.issubset(settings.DATABASES)
    and getattr(settings, 'SA14_TEST_CONTROL_INSTANCE', None)
    and all(settings.DATABASES[alias]['ENGINE'] == 'django.db.backends.mysql' for alias in physical.ALIASES),
    'requires the registered, separate SA14 control daemon and two MySQL tenant schemas',
)
@override_settings(
    H5_ORDER_ENTITLEMENT_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True, LICENSE_SNAPSHOT_CACHE_ENABLED=True,
    ALLOWED_HOSTS=['*'], STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
)
class H5PhysicalAftersaleRefundTests(TransactionTestCase):
    databases = physical.H5PhysicalControlOutageTests.databases
    ok = ordinary.H5OrderEntitlementTests.ok
    open_contract = ordinary.H5OrderEntitlementTests.open_contract
    warm_license = physical.H5PhysicalControlOutageTests.warm_license
    verify_existing_order = physical.H5PhysicalControlOutageTests.verify_existing_order
    identity = physical.H5PhysicalControlOutageTests.identity

    def setUp(self):
        for alias in physical.ALIASES:
            require_disposable_mysql(connections[alias])
        ordinary.H5OrderEntitlementTests.setUp(self)

    def staff(self, store, permissions):
        with store_context(store):
            user = make_console_user(permissions)
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token), account.pk

    def prepare_case(self, store, host, price, opening_balance):
        self.open_contract(store)
        self.warm_license(store)
        boss, payment = ordinary.H5OrderEntitlementTests.prepare_boss(self, store, host, opening_balance, price=price)
        payment['client_request_id'] = 'physical-h5-old-order-payment'
        order = self.ok(boss.post(physical.CREATE, payment, format='json'))
        self.assertEqual(order['payment_status'], Order.PaymentStatus.PAID)
        with store_context(store):
            provider = ClubAccount.objects.get(pk=payment['provider_id'])
            token = issue_account_tokens(provider)[0]
        case = SimpleNamespace(
            store=store, boss=boss, provider=APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token),
            price=price, opening_balance=opening_balance, order_id=order['id'],
            order_path=f"/api/orders/orders/{order['id']}/",
        )
        case.case_id = self.verify_existing_order(case)
        case.detail = f'/api/admin/aftersales/{case.case_id}/'
        case.staff, case.staff_id = self.staff(store, ['order:view', 'order:refund'])
        resolve_store(store.slug)
        return case

    def refund_payload(self, case):
        preview = self.ok(case.staff.get(f'/api/admin/orders/{case.order_id}/refund-preview/'))
        self.assertEqual((preview['refund_amount'], preview['full_refund']), (case.price, True))
        return {'client_request_id': REFUND_REQUEST, 'resolution': '协商退回原服务实付店币',
                'plan_token': preview['plan_token']}

    def assert_wallet(self, case, *, refunded):
        paid = case.opening_balance - case.price
        balance = case.opening_balance if refunded else paid
        expected = [(Transaction.TxType.PAY, -case.price, case.opening_balance, paid)]
        if refunded:
            expected.append((Transaction.TxType.REFUND, case.price, paid, balance))
        with store_context(case.store):
            wallet = Wallet.objects.get(account_id=ordinary.BOSS_ID)
            ledger = list(Transaction.objects.filter(wallet=wallet).order_by('pk').values_list(
                'tx_type', 'amount', 'balance_before', 'balance_after',
            ))
            self.assertEqual((wallet.balance, ledger), (balance, expected))
            ticket = AfterSale.objects.get(pk=case.case_id)
            self.assertEqual(ticket.status, 'REFUNDED' if refunded else 'OPEN')
            refunds = OrderRefund.objects.select_related('customer_transaction')
            self.assertEqual(refunds.count(), int(refunded))
            if not refunded:
                self.assertIsNone(ticket.order.settled_at)
                self.assertEqual(ticket.order.payment_status, Order.PaymentStatus.PAID)
                return None
            refund = refunds.get(order_id=case.order_id, client_request_id=REFUND_REQUEST)
            credit = refund.customer_transaction
            self.assertEqual((ticket.operator_id, refund.operator_account_id, credit.operator_account_id),
                             (case.staff_id, case.staff_id, case.staff_id))
            self.assertEqual((refund.amount, credit.order_id, credit.wallet_id, credit.status),
                             (case.price, case.order_id, wallet.pk, Transaction.Status.SUCCESS))
            self.assertEqual(ticket.order.payment_status, Order.PaymentStatus.REFUNDED)
        self.assertEqual(self.ok(case.boss.get('/api/wallet/info/'))['balance'], balance)
        return (refund.pk, credit.pk), ledger

    def submit(self, case, payload):
        response = case.staff.post(case.detail + 'refund/', payload, format='json')
        receipt = self.ok(response)
        self.assertEqual(response['X-Store-Slug'], case.store.slug)
        self.assertEqual((receipt['id'], receipt['order'], receipt['status'], receipt['resolution']),
                         (case.case_id, case.order_id, 'REFUNDED', payload['resolution']))
        return receipt

    def test_registered_control_shutdown_keeps_ordinary_case_refund_local_and_idempotent(self):
        first = self.prepare_case(self.first, 'sl.esports.club', 1000, 4000)
        second = self.prepare_case(self.second, 'xa.esports.club', 1200, 7000)
        observer, _ = self.staff(first.store, ['order:view'])
        cases = (first, second)
        control = self.identity('default')[:2]
        tenants = {case.store.database_alias: self.identity(case.store.database_alias)[:2] for case in cases}
        self.assertNotIn(control[1], {identity[1] for identity in tenants.values()})
        self.assertEqual(len({identity[0] for identity in tenants.values()}), 2)
        for case in cases:
            self.assert_wallet(case, refunded=False)

        receipts = {}
        with _stop_registered_control() as server:
            server.set()
            with self.assertRaises((DatabaseError, InterfaceError)) as outage:
                self.identity('default')
            self.assertIn(outage.exception.args[0], (2003, 2006, 2013))
            print(f'H5 refund fresh control connection={outage.exception.args[0]} tenants={tenants}', flush=True)
            for case in cases:
                alias = case.store.database_alias
                self.assertEqual(self.identity(alias)[:2], tenants[alias])
                case.payload = self.refund_payload(case)

            for target, wrong_staff in ((first, second.staff), (second, first.staff)):
                response = wrong_staff.post(target.detail + 'refund/', target.payload, format='json',
                                            HTTP_X_STORE_SLUG=target.store.slug)
                self.assertEqual(response.status_code, 400, response.content)
            denied = observer.post(first.detail + 'refund/', first.payload, format='json')
            self.assertEqual(denied.status_code, 403, denied.content)
            for case in cases:
                self.assert_wallet(case, refunded=False)

            for case in cases:
                receipt = self.submit(case, case.payload)
                record, ledger = self.assert_wallet(case, refunded=True)
                self.assertEqual(self.submit(case, case.payload), receipt)
                changed = case.staff.post(case.detail + 'refund/', {
                    **case.payload, 'resolution': '改用另一退款事由',
                }, format='json')
                self.assertEqual((changed.data.get('code'), changed.data.get('errorCode')),
                                 (409, 'REFUND_REQUEST_CONFLICT'), changed.data)
                self.assertEqual(self.assert_wallet(case, refunded=True), (record, ledger))
                receipts[case.store.slug] = (receipt, record, ledger)
                print(f'H5 refund offline {case.store.slug} order={case.order_id} case={case.case_id} '
                      f'staff={case.staff_id} refund/transaction={record} ledger={ledger}', flush=True)
                if case is first:
                    self.assert_wallet(second, refunded=False)

        self.assertEqual(self.identity('default')[:2], control)
        for case in cases:
            receipt, record, ledger = receipts[case.store.slug]
            self.assertEqual(self.ok(case.staff.get(case.detail)), receipt)
            self.assertEqual(self.submit(case, case.payload), receipt)
            self.assertEqual(self.assert_wallet(case, refunded=True), (record, ledger))
            print(f'H5 refund restored {case.store.slug} refund/transaction={record}', flush=True)
