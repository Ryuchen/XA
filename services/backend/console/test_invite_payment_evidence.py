"""Prove a store's invitation receipt and its ordinary payment independently."""
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings

from club_accounts.services import get_or_create_account_for_legacy_user
from console.test_invite_attribution_lookup import LookupFixture
from console.test_invite_referral_binding import ADMIN_HOST, FIRST_HOST, SECOND_HOST, _client, _profile, _staff, _store
from engagement.models import OrderFundingAllocation, PointFundingLot, PointLedger, RewardClaim
from orders.models import Order
from orders.tests.factories import make_provider, make_service
from stores.context import store_context
from wallet.models import Transaction
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import get_wallet


TXN_URL = '/api/admin/transactions/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_b' in settings.DATABASES, 'Requires two isolated store databases')
@override_settings(ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST], LEGACY_FORCE_AUTH_COMPAT=False,
                   LOGIN_OTP_REQUIRED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class InvitePaymentEvidenceTests(LookupFixture, TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}
    reset_sequences = True

    def result(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def paid_order(self, store, host, price):
        operator, _, _, owner, inviter, code, receipt = self.bind(store, host)
        with store_context(store):
            self.assertFalse(Transaction.objects.exists())
            self.assertFalse(PointLedger.objects.exists())
            self.assertFalse(RewardClaim.objects.exists())
            owner.refresh_from_db()
            self.assertEqual(owner.inviter_commission_rate, 0)
            legacy_owner = get_user_model().objects.get(username=owner.username)
            wallet = get_wallet(user=legacy_owner, account=owner)
            wallet.balance = 2000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=owner, source_key='qa-opening-principal',
                                           kind=PointFundingLot.Kind.PREPAID, remaining=2000)
            service = make_service(price=price)
            provider_user = make_provider(deposit_mode='CASH', deposit_paid=40000)
            provider = get_or_create_account_for_legacy_user(provider_user)
            provider_user.escort_profile.account = provider
            provider_user.escort_profile.save(update_fields=['account'])
            buyer = _client(owner, host)
            finance, _, _ = _staff('order:view', 'transaction:view')

        # Use the existing per-account setting to supply a rate independently of the signed invitation.
        self.result(operator.patch(_profile(owner), {'inviter_commission_rate': 10}, format='json'))
        created = self.result(buyer.post('/api/orders/create/', {'service_id': service.pk, 'provider_id': provider.pk,
                              'client_request_id': 'qa-invitation-wallet-order'}, format='json'))
        with store_context(store):
            order = Order.objects.get(pk=created['id'])
            self.assertEqual((order.customer_account_id, order.inviter_account_id), (owner.pk, inviter.pk))
            units = wallet.coin_units_per_coin
            amount = order.amount
            self.assertEqual(amount, price)
            self.assertEqual((order.inviter_commission_rate_snapshot, order.inviter_commission), (10, amount // 10))
            paid = Transaction.objects.get(order=order, tx_type=Transaction.TxType.PAY)
            wallet_amount = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
            self.assertEqual((paid.wallet_id, paid.status, paid.amount, paid.coin_units_per_coin),
                             (wallet.pk, Transaction.Status.SUCCESS, -wallet_amount, units))
            self.assertEqual(paid.balance_after - paid.balance_before, paid.amount)
            self.assertEqual(OrderFundingAllocation.objects.get(order=order, kind='PREPAID').amount, amount)
            self.assertFalse(Transaction.objects.filter(order=order, remark__startswith='推荐分佣：').exists())
            self.assertFalse(RewardClaim.objects.exists())

        checked = self.lookup(operator, owner, code, receipt)
        self.assert_lookup(checked, 'CONFIRMED', self.shown_receipt(receipt))
        self.result(operator.patch(_profile(owner), {'inviter_commission_rate': 12}, format='json'))
        with store_context(store):
            order.refresh_from_db()
            self.assertEqual((order.inviter_commission_rate_snapshot, order.inviter_commission), (10, amount // 10))
        return finance, order, paid

    def test_same_numeric_order_and_payment_ids_resolve_own_ledger(self):
        first, second = _store('shenglang', 'store_a'), _store('xinan', 'store_b')
        client_a, order_a, paid_a = self.paid_order(first, FIRST_HOST, 1000)
        client_b, order_b, paid_b = self.paid_order(second, SECOND_HOST, 1300)
        self.assertEqual((order_a.pk, paid_a.pk), (order_b.pk, paid_b.pk))
        self.assertNotEqual(order_a.order_no, order_b.order_no)
        self.assertNotEqual(paid_a.amount, paid_b.amount)
        path = f'/api/admin/orders/{order_a.pk}/'
        for client, order, paid, foreign in ((client_a, order_a, paid_a, order_b), (client_b, order_b, paid_b, order_a)):
            self.assertEqual(self.result(client.get(path))['order_no'], order.order_no)
            own = self.result(client.get(TXN_URL, {'order_no_exact': order.order_no}))['list']
            self.assertEqual([(row['id'], row['amount'], row['coin_units_per_coin']) for row in own],
                             [(paid.pk, paid.amount, paid.coin_units_per_coin)])
            foreign_rows = self.result(client.get(TXN_URL, {'order_no_exact': foreign.order_no}))['list']
            self.assertEqual(foreign_rows, [])
        self.assertEqual(client_a.get(path, HTTP_HOST=SECOND_HOST).status_code, 401)
        self.assertEqual(client_a.get(path, HTTP_X_STORE_SLUG=second.slug).status_code, 400)
