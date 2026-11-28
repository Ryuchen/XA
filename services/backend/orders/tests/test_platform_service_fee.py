from datetime import timedelta
from unittest.mock import patch

from django.db import InterfaceError
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from engagement.confirmation import process_order
from orders.models import Order
from orders.tests import test_provider_aftersale_status as fixture
from orders.tests.factories import make_boss_type
from stores.context import resolve_store, store_context
from stores.license_codes import _activate_after_verified_store_auth, issue
from stores.models import PlatformAccount, PlatformRoleGrant
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin
from wallet.models import Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, PLATFORM_IDENTITY_ENABLED=True,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
class PlatformServiceFeeTests(APITransactionTestCase):
    login = fixture.ProviderAfterSaleStatusTest.login
    ok = fixture.ProviderAfterSaleStatusTest.ok
    prepare = fixture.ProviderAfterSaleStatusTest.prepare

    def setUp(self):
        self.store = resolve_store()
        with store_context(self.store):
            fixture.ProviderAfterSaleStatusTest.setUp(self)

    def settle(self, order_id):
        from common.mysql_test_support import mysql_settlement_time
        from stores.db import transaction

        mature_at = timezone.now() + timedelta(hours=73)
        with store_context(self.store):
            clock = (mysql_settlement_time(mature_at) if transaction.get_connection().vendor == 'mysql'
                     else patch('django.utils.timezone.now', return_value=mature_at))
            with clock:
                self.assertTrue(process_order(order_id))

    def authorize_store(self):
        store = self.store
        actor = PlatformAccount.objects.create(username='service-fee-owner', phone='13800001115', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role=PlatformRoleGrant.Role.SUPER_ADMIN, scope_slug='*')
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        with store_context(store):
            owner = admin('service-fee-store-owner', super_admin=True)
        now = timezone.now()
        license_, code = issue(AccessToken(token), store_slug=store.slug, tier='PRO', kind='INITIAL',
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=30), backdate_reason='隔离测试')
        _activate_after_verified_store_auth(store=store, actor_id=owner.pk, code=code)
        from stores.license_status import status_for_store
        status = status_for_store(store, now=now + timedelta(days=4))
        self.assertEqual(status['status'], 'ACTIVE', (status['status'], status['current'], status['scheduled']))
        return license_

    def test_real_settlement_records_fee_precision_without_reducing_wallet_credits(self):
        license_ = self.authorize_store()
        self.service.price = 10100  # 1010 whole coins, fee is 10.10.
        self.service.save(update_fields=['price'])
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = make_boss_type(discount_rate=90)
        buyer.save(update_fields=['boss_type'])
        order_id, _ = self.prepare()
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.original_amount, order.amount), (10100, 9090))
        self.assertIsNone(order.settled_at)
        self.settle(order_id)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)

        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        path = f'/api/admin/orders/{order_id}/platform-service-fee/'
        displayed = self.ok(self.client.get(path))
        self.assertEqual((displayed['status'], displayed['original_coins'], displayed['fee_coins']),
                         ('ACCRUED', 1010, 10), displayed)

        from orders.models import PlatformServiceFeeAccrual
        fee = PlatformServiceFeeAccrual.objects.get(order=order)
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths), (101000, 1010))
        self.assertEqual(fee.license_reference, str(license_.pk))
        self.assertEqual(fee.payment_id, order.transactions.get(tx_type='PAY').pk)
        self.assertEqual(Wallet.objects.get(account=buyer).balance, 40910)
        self.assertEqual(Wallet.objects.get(account=self.accounts[self.provider.pk]).balance, order.provider_income)
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, order.shop_income)

        self.login(self.provider)
        self.assertEqual(self.client.get(path).status_code, 403)
        with store_context(self.store), patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(hours=73)):
            self.assertFalse(process_order(order_id))
        self.assertEqual(order.platform_service_fees.count(), 1)

    def test_missing_authority_keeps_exact_basis_and_unknown_fee(self):
        self.service.price = 10100
        self.service.save(update_fields=['price'])
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        self.assertIsNotNone(order.settled_at)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason), ('REVIEW', 'LICENSE_UNCONFIRMED'))
        self.assertEqual(fee.original_coin_hundredths, 101000)
        self.assertIsNone(fee.fee_coin_hundredths)

    def test_directory_interface_failure_does_not_roll_back_core_settlement(self):
        self.authorize_store()
        order_id, _ = self.prepare()
        with patch('orders.platform_service_fee.status_for_store', side_effect=InterfaceError('隔离控制库断开')):
            self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        self.assertIsNotNone(order.settled_at)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason), ('REVIEW', 'LICENSE_UNAVAILABLE'))
        self.assertIsNone(fee.fee_coin_hundredths)
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, order.shop_income)

    def test_fee_keeps_two_places_and_floors_only_display(self):
        from orders.platform_service_fee import fee_hundredths, whole_coins

        self.assertEqual(fee_hundredths(25600), 256)
        self.assertEqual(whole_coins(256), 2)
        self.assertEqual(whole_coins(fee_hundredths(25600) * 2), 5)
