from datetime import timedelta
from unittest.mock import patch

from django.db import InterfaceError
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from engagement.confirmation import process_order
from orders.models import Order, OrderRefund
from orders.tests import test_provider_aftersale_status as fixture
from orders.tests.factories import make_boss_type
from stores.context import resolve_store, store_context
from stores.license_codes import _activate_after_verified_store_auth, issue
from stores.models import PlatformAccount, PlatformRoleGrant
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin
from wallet.models import Transaction, Wallet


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
        actor = PlatformAccount.objects.create(username=f'service-fee-owner-{store.slug}',
                                               phone='13800001115', is_phone_verified=True)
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

    def exercise_late_legacy_refund(self, *, separate_refund_month=False):
        from engagement.confirmation import aftersale_deadline
        from stores.db import transaction

        self.authorize_store()
        self.service.price = 10100
        self.service.save(update_fields=['price'])
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = make_boss_type(discount_rate=90)
        buyer.save(update_fields=['boss_type'])
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:refund', 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths), (101000, 1010))
        # Use a separate refund month. The controlled settlement clock created
        # original legacy credits. A timely original case models overlap in
        # historical records without bypassing either refund authorization.
        fee_month = timezone.localtime(fee.settled_at).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        first_of_refund_month = (fee_month + timedelta(days=32)).replace(day=1)
        base = f'/api/admin/orders/{order_id}/'
        partial_request = {'reason': '按原售后退部分店币', 'refund_amount': 40000,
                           'coin_units_per_coin': 100, 'client_request_id': 'platform-fee-partial'}
        with patch('django.utils.timezone.now', return_value=first_of_refund_month):
            self.assertNotEqual(self.client.post(base + 'refund/', partial_request, format='json').data['code'], 0)
        self.assertFalse(order.refund_records.exists())
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order_id}/aftersale/', {
            'reason': '原售后期内提交的核对申请', 'client_request_id': 'platform-fee-original-case',
        }, format='json'))
        self.assertLess(order.aftersales.get(pk=case['id']).created_at, aftersale_deadline(order))

        self.login(self.staff)
        refund_time_default = OrderRefund._meta.get_field('created_at')
        for offset, amount, net, retained, reversed_fee, request_id in (
            (0, 40000, 61000, 610, 400, 'platform-fee-partial'),
            (1, 50900, 0, 0, 610, 'platform-fee-final'),
        ):
            refund_at = first_of_refund_month + timedelta(seconds=offset)
            if offset and separate_refund_month:
                refund_at = (first_of_refund_month + timedelta(days=32)).replace(day=1)
            with (patch('django.utils.timezone.now', return_value=refund_at),
                  patch.object(refund_time_default, '_get_default', return_value=refund_at)):
                preview = self.ok(self.client.get(base + 'refund-preview/', {
                    'refund_amount': amount, 'coin_units_per_coin': 100,
                }))
                self.assertTrue(preview['eligible'], preview)
                payload = {**partial_request, 'refund_amount': amount, 'client_request_id': request_id,
                           'plan_token': preview['plan_token']}
                self.ok(self.client.post(base + 'refund/', payload, format='json'))
                self.ok(self.client.post(base + 'refund/', payload, format='json'))
            refund = order.refund_records.get(client_request_id=request_id)
            reversal = fee.reversals.get(order_refund=refund)
            self.assertEqual((reversal.net_original_coin_hundredths, reversal.retained_fee_coin_hundredths,
                              reversal.reversed_fee_coin_hundredths), (net, retained, reversed_fee))
            self.assertEqual((reversal.refunded_at, reversal.refund_month),
                             (refund.customer_transaction.created_at, refund_at.date().replace(day=1)))
            self.assertEqual(reversal.refund_transaction_id, refund.customer_transaction_id)
            data = self.ok(self.client.get(base + 'platform-service-fee/'))
            self.assertEqual((data['status'], data['fee_coins'], data['fee_coin_hundredths']),
                             ('ACCRUED', retained // 100, retained))
            with transaction.atomic():
                fee.reversals.filter(pk=reversal.pk).update(refund_month=fee_month.date())
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
            with transaction.atomic():
                fee.reversals.filter(pk=reversal.pk).delete()
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
            with transaction.atomic():
                order.platform_service_fees.update(original_coin_hundredths=fee.original_coin_hundredths + 40000)
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
        fee.refresh_from_db()
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths, fee.reversals.count()),
                         (101000, 1010, 2))
        return fee, fee_month.date(), first_of_refund_month.date()

    def test_late_legacy_refund_with_original_case_reverses_only_the_retained_fee(self):
        self.exercise_late_legacy_refund()

    def test_period_fee_keeps_original_charge_and_separate_actual_refund_month(self):
        from stores.db import transaction

        fee, charged_month, refunded_month = self.exercise_late_legacy_refund()
        url = '/api/admin/orders/platform-service-fees/'
        charged = self.ok(self.client.get(url, {'month': charged_month.strftime('%Y-%m')}))
        refunded = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
        self.assertEqual((charged['status'], charged['accrued_coin_hundredths'],
                          charged['reversed_coin_hundredths'], charged['net_coins']),
                         ('VERIFIED', 1010, 0, 10))
        self.assertEqual((refunded['status'], refunded['accrued_coin_hundredths'],
                          refunded['reversed_coin_hundredths'], refunded['net_coins']),
                         ('VERIFIED', 0, 1010, -11))
        with transaction.atomic():
            fee.reversals.order_by('pk').first().delete()
            missing = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
            self.assertEqual((missing['status'], missing['net_coin_hundredths']), ('REVIEW', None))
            existing = self.ok(self.client.get(url, {'month': charged_month.strftime('%Y-%m')}))
            self.assertEqual((existing['status'], existing['net_coin_hundredths']), ('VERIFIED', 1010))
            transaction.set_rollback(True)
        with transaction.atomic():
            fee.reversals.all().delete()
            Transaction.objects.filter(pk__in=fee.order.refund_records.values('customer_transaction_id')).update(
                status=Transaction.Status.FAILED)
            missing = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
            self.assertEqual((missing['status'], missing['reversed_coin_hundredths'],
                              missing['pending_refund_order_ids']), ('REVIEW', None, [fee.order_id]))
            transaction.set_rollback(True)
        with transaction.atomic():
            fee.reversals.all().delete()
            Transaction.objects.filter(pk__in=fee.order.refund_records.values('customer_transaction_id')).update(
                created_at=fee.settled_at)
            misplaced = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
            self.assertEqual((misplaced['status'], misplaced['reversed_coin_hundredths'],
                              misplaced['pending_refund_order_ids']), ('REVIEW', None, [fee.order_id]))
            transaction.set_rollback(True)

    def test_period_fee_floors_only_after_sum_and_marks_a_missing_charge_unknown(self):
        from stores.db import transaction

        self.authorize_store()
        self.service.price = 2560
        self.service.save(update_fields=['price'])
        orders = []
        for _ in range(2):
            order_id, _ = self.prepare()
            self.settle(order_id)
            orders.append(Order.objects.get(pk=order_id))
        month = timezone.localtime(orders[-1].settled_at).strftime('%Y-%m')
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        url = '/api/admin/orders/platform-service-fees/'
        detail = self.ok(self.client.get(url, {'month': month}))
        self.assertEqual((detail['status'], detail['net_coin_hundredths'], detail['net_coins']),
                         ('VERIFIED', 512, 5))
        with transaction.atomic():
            orders[0].platform_service_fees.all().delete()
            missing = self.ok(self.client.get(url, {'month': month}))
            self.assertEqual((missing['status'], missing['net_coin_hundredths'], missing['verified_accrued_coin_hundredths'],
                              missing['pending_accrual_order_ids']), ('REVIEW', None, 256, [orders[0].pk]))
            transaction.set_rollback(True)
        self.login(self.provider)
        self.assertEqual(self.client.get(url, {'month': month}).status_code, 403)

    def test_period_fee_proves_prior_refund_without_relying_on_later_refund_receipt(self):
        from stores.db import transaction

        fee, _, first_month = self.exercise_late_legacy_refund(separate_refund_month=True)
        latest = fee.reversals.order_by('refunded_at').last()
        path = '/api/admin/orders/platform-service-fees/'
        with transaction.atomic():
            latest.delete()
            prior = self.ok(self.client.get(path, {'month': first_month.strftime('%Y-%m')}))
            self.assertEqual((prior['status'], prior['net_coin_hundredths']), ('VERIFIED', -400))
            later = (first_month + timedelta(days=32)).replace(day=1)
            missing = self.ok(self.client.get(path, {'month': later.strftime('%Y-%m')}))
            self.assertEqual((missing['status'], missing['net_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    def test_period_fee_rejects_a_new_settlement_between_candidate_reads(self):
        from orders.platform_service_fee_period import _period_candidates

        self.authorize_store()
        order_id, _ = self.prepare()
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        month = timezone.localtime(timezone.now() + timedelta(hours=73)).strftime('%Y-%m')

        def candidates_then_settle(*args):
            batch = _period_candidates(*args)
            if not Order.objects.get(pk=order_id).settled_at:
                self.settle(order_id)
            return batch

        path = '/api/admin/orders/platform-service-fees/'
        with patch('orders.platform_service_fee_period._period_candidates', side_effect=candidates_then_settle):
            report = self.ok(self.client.get(path, {'month': month}))
        self.assertEqual((report['status'], report['snapshot_changed'], report['net_coin_hundredths']),
                         ('REVIEW', True, None))
        report = self.ok(self.client.get(path, {'month': month}))
        self.assertEqual((report['status'], report['snapshot_changed'], report['net_coin_hundredths']),
                         ('VERIFIED', False, 1000))
