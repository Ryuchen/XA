"""T221: A fractional ordinary single-provider payout keeps its accounting precision."""
from datetime import timedelta

from django.test import override_settings
from rest_framework.test import APITestCase

from engagement.confirmation import aftersale_deadline, process_order
from orders.tests import test_release_flow as release
from wallet.models import Transaction, Wallet
from wallet.money import convert_coin_units


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False)
class FractionalSinglePayoutTest(APITestCase):
    setUp = release.ReleaseFlowTest.setUp
    login = release.ReleaseFlowTest.login
    ok = release.ReleaseFlowTest.ok
    recharge = release.ReleaseFlowTest.recharge
    new_order = release.ReleaseFlowTest.new_order
    finish = release.ReleaseFlowTest.finish

    def test_fractional_payout_preserves_money_and_receipt(self):
        self.service.price = 2530  # 253 store coins, 10 original units per coin.
        self.service.save(update_fields=['price'])
        order = self.new_order()
        self.assertEqual((order.original_amount, order.amount), (2530, 2530))
        report = self.finish(order)
        url = f'/api/wallet/reports/{report.pk}/'
        self.ok(self.client.post(url + 'images/', {'kind': 'RESULT', 'image': release.screenshot()}, format='multipart'))
        self.ok(self.client.post(url + 'submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        report.refresh_from_db()
        self.assertEqual((report.commission_rate, report.payout_amount), (20, 2024))

        order.refresh_from_db()
        deadline = max(aftersale_deadline(order), order.consumption_ready_at)
        with release.settlement_time(deadline + timedelta(seconds=1)):
            self.assertTrue(process_order(order.pk))
            self.assertFalse(process_order(order.pk))

        entries = list(Transaction.objects.filter(order=order).order_by('pk')
                       .values_list('tx_type', 'amount', 'coin_units_per_coin'))
        self.assertEqual(entries, [('PAY', -2530, 10), ('INCOME', 2024, 10), ('SHOP_INCOME', 506, 10)])
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 2024)
        self.login(self.provider)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual(detail['expected_income'], 2024)
        _, posted, unit = entries[1]
        self.assertEqual(convert_coin_units(posted, unit, 100), 20240)
