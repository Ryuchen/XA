"""Physical control loss must block scoped platform finance review."""
from unittest import skipUnless

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from engagement import test_real_matured_settlement as matured
from orders.models import AfterSaleIncomeAdjustment
from stores.context import store_context
from stores.test_certificate_admission_mysql import _stop_registered_control
from stores import test_h5_physical_control_outage as physical
from wallet.models import Transaction, Wallet


@skipUnless(
    settings.ISOLATED_CONTROL_PLANE and physical.ALIASES.issubset(settings.DATABASES)
    and getattr(settings, 'SA14_TEST_CONTROL_INSTANCE', None)
    and all(settings.DATABASES[alias]['ENGINE'] == 'django.db.backends.mysql' for alias in physical.ALIASES),
    'requires the registered, separate SA14 control daemon and two MySQL tenant schemas',
)
@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
    REQUIRE_RECHARGE_PROOF=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    CELERY_TASK_ALWAYS_EAGER=False,
)
class PlatformAftersaleAdjustmentControlMysqlTests(TransactionTestCase):
    databases = physical.H5PhysicalControlOutageTests.databases
    reset_sequences = True
    setUp = physical.H5PhysicalControlOutageTests.setUp
    identity = physical.H5PhysicalControlOutageTests.identity
    ok = matured.MaturedSettlementRealTest.ok
    recharge = matured.MaturedSettlementRealTest.recharge
    _selected_two_person_order = matured.MaturedSettlementRealTest._selected_two_person_order
    _approve_precise_report = matured.MaturedSettlementRealTest._approve_precise_report
    _aftersale_finance_client = matured.MaturedSettlementRealTest._aftersale_finance_client

    def login(self, user):
        self.client.defaults['HTTP_HOST'] = 'admin.esports.club' if user == self.admin else self.store_host
        matured.MaturedSettlementRealTest.login(self, user)

    def prepare(self, store, host):
        self.store_host = host
        self.client = APIClient()
        with store_context(store):
            matured.MaturedSettlementRealTest.setUp(self)
            order, wallet, original, _, _, _, _, pending = (
                matured.MaturedSettlementRealTest._prepare_settled_income_adjustment(self)
            )
        return order.pk, pending['case_id'], pending['id'], wallet.pk, original.pk

    @staticmethod
    def books(store, order_id, case_id, request_id, wallet_id, income_id):
        with store_context(store):
            request = AfterSaleIncomeAdjustment.objects.get(
                pk=request_id, case_id=case_id, case__order_id=order_id, original_income_id=income_id,
            )
            wallet = Wallet.objects.get(pk=wallet_id)
            columns = ('pk', 'order_id', 'tx_type', 'amount', 'coin_units_per_coin',
                       'balance_before', 'balance_after')
            return ((wallet.balance, wallet.frozen_amount), request.status, request.adjustment_id,
                    list(Transaction.objects.filter(order_id=order_id).order_by('pk').values_list(*columns)),
                    list(wallet.transactions.order_by('pk').values_list(*columns)))

    def test_review_requires_online_authentication_and_posts_once_for_xinan(self):
        shenglang = self.prepare(self.first, 'sl.esports.club')
        xinan = self.prepare(self.second, 'xa.esports.club')
        self.assertEqual(shenglang[:3], xinan[:3])
        with override_settings(DEFAULT_STORE_SLUG='xinan'):
            _, finance, _ = self._aftersale_finance_client(scope_slug='xinan')
        queue = '/api/admin/platform/aftersale-adjustments'
        xinan_review = f'{queue}/xinan/{xinan[2]}/review'
        shenglang_review = f'{queue}/shenglang/{shenglang[2]}/review'
        body = {'decision': 'APPROVE', 'reason': '财务核对原凭证一致',
                'client_request_id': 'physical-adjustment-review'}
        self.assertEqual([row['id'] for row in self.ok(finance.get(f'{queue}/xinan'))['results']], [xinan[2]])
        self.assertEqual(finance.post(shenglang_review, body, format='json').status_code, 404)

        control = self.identity('default')[:2]
        tenants = {store.database_alias: self.identity(store.database_alias)[:2]
                   for store in (self.first, self.second)}
        self.assertNotIn(control[1], {item[1] for item in tenants.values()})
        self.assertEqual(len({item[0] for item in tenants.values()}), 2)
        before_sl = self.books(self.first, *shenglang)
        before_xa = self.books(self.second, *xinan)
        for before in (before_sl, before_xa):
            self.assertEqual(before[:3], ((1395, 0), 'PENDING', None))

        with _stop_registered_control() as server:
            server.set()
            with self.assertRaises((DatabaseError, InterfaceError)) as outage:
                self.identity('default')
            self.assertIn(outage.exception.args[0], (2003, 2006, 2013))
            for alias, identity in tenants.items():
                self.assertEqual(self.identity(alias)[:2], identity)
            denied = finance.post(xinan_review, body, format='json')
            self.assertEqual(denied.status_code, 503, denied.content)
            self.assertEqual(denied.data['msg'], '平台身份服务暂不可用，请稍后重试')
            self.assertEqual(self.books(self.first, *shenglang), before_sl)
            self.assertEqual(self.books(self.second, *xinan), before_xa)

        self.assertEqual(self.identity('default')[:2], control)
        approved = self.ok(finance.post(xinan_review, body, format='json'))
        self.assertEqual(approved['status'], 'APPROVED')
        adjustment = approved['adjustment_transaction_id']
        self.assertIsNotNone(adjustment)
        self.assertEqual(self.ok(finance.post(xinan_review, body, format='json')), approved)
        self.assertEqual(finance.post(shenglang_review, body, format='json').status_code, 404)
        self.assertEqual(self.books(self.first, *shenglang), before_sl)
        self.assertEqual(self.books(self.second, *xinan), (
            (1190, 0), 'APPROVED', adjustment, before_xa[3],
            [*before_xa[4], (adjustment, None, 'ADJUST', -205, 100, 1395, 1190)],
        ))
        print(f'platform adjustment control outage={outage.exception.args[0]} tenants={tenants} '
              f'order/case/request={xinan[:3]} key={body["client_request_id"]} '
              f'xinan adjustment={adjustment} 1395-205=1190 shenglang=1395', flush=True)
