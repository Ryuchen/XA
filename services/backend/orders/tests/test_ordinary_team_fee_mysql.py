from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from common.mysql_test_support import require_disposable_mysql
from orders.models import Order, OrderPointsFundingAllocation
from orders.tests import test_ordinary_refund_without_addon_funding as refund_fixture
from orders.tests import test_release_flow as flow
from stores import test_platform_pass_repayment as repayment_fixture
from stores.context import store_context
from stores.models import PlatformPassRepaymentClaim, PlatformPointsFundingOperation, StoreDomain
from users.models import PassRefundRepaymentReceipt
from wallet.models import Transaction, Wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys()
            and all(connections[alias].vendor == 'mysql' for alias in ('default', 'store_a', 'store_b')),
            'Requires a disposable MySQL control schema and two MySQL stores')
@override_settings(**(refund_fixture.OrdinaryRefundWithoutAddonFundingTest._overridden_settings | {
    'ORDINARY_SERVICE_FUNDING_ENABLED': True,
    'RECEIPT_USAGE_LEDGER_ENABLED': True,
    'ALLOWED_HOSTS': ['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
}))
class OrdinaryTeamFeeMySQLTest(APITransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        self.finance = repayment_fixture.PlatformPassRepaymentTests(
            methodName='test_scoped_registration_and_cross_store_duplicate')
        self.finance.setUp()
        self.addCleanup(self.finance.doCleanups)
        first, second = self.finance.first, self.finance.second
        self.assertEqual((first.slug, first.database_alias, second.slug, second.database_alias),
                         ('shenglang', 'store_a', 'xinan', 'store_b'))
        for store, host in ((first, 'sl.esports.club'), (second, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        self.other = second
        self.enterContext(store_context(first))
        flow.ReleaseFlowTest.setUp(self)

    def login(self, user):
        self.client.defaults['HTTP_HOST'] = 'admin.esports.club' if user == self.admin else 'sl.esports.club'
        flow.ReleaseFlowTest.login(self, user)

    def exercise_refund_funding(self, **kwargs):
        return refund_fixture.OrdinaryRefundWithoutAddonFundingTest.exercise_refund_funding(
            self, funding_finance=self.finance, **kwargs)

    def test_refunded_team_fee_uses_original_store(self):
        def other_store_state():
            with store_context(self.other):
                return (Order.objects.count(), list(Wallet.objects.order_by('pk').values_list('pk', 'balance')),
                        Transaction.objects.count(), PassRefundRepaymentReceipt.objects.count(),
                        OrderPointsFundingAllocation.objects.count())

        before = other_store_state()
        refund_fixture.OrdinaryRefundWithoutAddonFundingTest.test_production_double_partial_refund_settles_individually(self)
        self.assertEqual(other_store_state(), before)

        order = Order.objects.get()
        self.assertEqual(order._state.db, 'store_a')
        allocations = list(order.service_funding_allocations.select_related('receipt').order_by('pk'))
        self.assertEqual([row.amount for row in allocations], [300, 500])
        self.assertEqual({row.receipt._state.db for row in allocations}, {'store_a'})
        receipt = allocations[0].receipt
        self.assertEqual({row.receipt_id for row in allocations}, {receipt.pk})
        claim = PlatformPassRepaymentClaim.objects.get()
        self.assertEqual((claim.store_id, claim.tenant_receipt_id), (self.store.pk, receipt.pk))
        operations = PlatformPointsFundingOperation.objects.order_by('created_at')
        self.assertEqual(list(operations.values_list('claim_id', 'tenant_action_id')),
                         [(claim.pk, row.platform_action.pk) for row in allocations])
        self.assertFalse(operations.filter(completed_at__isnull=True).exists())
        queue = self.ok(self.finance.client.get(
            f'/api/admin/platform/points-funding/{self.other.slug}/orders',
            HTTP_AUTHORIZATION='Bearer ' + self.finance.token))
        self.assertEqual(queue['list'], [])
