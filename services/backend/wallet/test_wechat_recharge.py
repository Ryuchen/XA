from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase

from club_accounts.models import WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from engagement.models import RechargePackage
from orders.tests.factories import make_console_user, make_user
from stores.context import resolve_store, store_context

from .models import RechargeRecord, Transaction, Wallet


class WeChatRechargeTest(APITestCase):
    def setUp(self):
        self.enterContext(store_context(resolve_store()))
        self.boss = get_or_create_account_for_legacy_user(make_user())
        WechatIdentity.objects.create(account=self.boss, channel='OFFICIAL_H5',
                                     appid='wx-isolated-recharge', openid='isolated-payer')
        self.offer = RechargePackage.objects.create(amount=100, gift_amount=8, points_rate=120, active=True)
        self.request = dict(appid='wx-isolated-recharge', mchid='1234567890', amount_fen=123,
                            client_request_id='recharge-fen-original')

    def test_original_request_keeps_its_signed_payer_amount_and_offer(self):
        from .wechat_recharge import RechargeIntentConflict, prepare_recharge

        original = prepare_recharge(self.boss, **self.request)
        self.assertEqual((original.amount_fen, original.openid, original.buyer_cycle), (123, 'isolated-payer', 1))
        self.assertEqual((original.recharge_quote['amount'], original.recharge_quote['gift_amount'],
                          original.points_rate), (123, 8, 120))
        self.offer.gift_amount = 20
        self.offer.save(update_fields=['gift_amount'])
        resumed = prepare_recharge(self.boss, **self.request)
        self.assertEqual((resumed.pk, resumed.merchant_order_no, resumed.recharge_quote),
                         (original.pk, original.merchant_order_no, original.recharge_quote))
        with self.assertRaises(RechargeIntentConflict):
            prepare_recharge(self.boss, **{**self.request, 'amount_fen': 124})
        with self.assertRaises(RechargeIntentConflict):
            prepare_recharge(self.boss, **{**self.request, 'mchid': '2222222222'})
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())

    def test_missing_official_app_identity_or_amount_never_creates_an_intent(self):
        from .wechat_recharge import RechargeIntentConflict, prepare_recharge
        from .wechat_recharge_models import WeChatRechargeIntent

        for changes in ({'appid': 'wx-other'}, {'amount_fen': False}, {'amount_fen': 0},
                        {'amount_fen': 2_147_483_647}, {'client_request_id': ''}):
            with self.subTest(changes=changes), self.assertRaises(RechargeIntentConflict):
                prepare_recharge(self.boss, **{**self.request, **changes})
        self.assertFalse(WeChatRechargeIntent.objects.exists())

    def test_recorded_intent_is_readable_when_wallet_writes_are_paused(self):
        from .book_write_gate import WalletBookWritePaused
        from .wechat_recharge import prepare_recharge

        original = prepare_recharge(self.boss, **self.request)
        with patch('wallet.wechat_recharge.admit_wallet_write', side_effect=WalletBookWritePaused):
            self.assertEqual(prepare_recharge(self.boss, **self.request).pk, original.pk)
            with self.assertRaises(WalletBookWritePaused):
                prepare_recharge(self.boss, **{**self.request, 'client_request_id': 'unposted-intent'})

    def test_verified_wechat_receipt_requires_staff_before_single_current_unit_credit(self):
        from django.test import override_settings
        from club_accounts.tokens import issue_account_tokens
        from engagement.models import PointFundingLot
        from integrations.wechatpay_gateway import WeChatPayGateway
        from integrations.wechatpay_payment_evidence import query_payment_evidence
        from integrations.test_wechatpay_payment_evidence import PaymentEvidenceTest
        from .wechat_recharge import RechargeIntentConflict, prepare_recharge
        from .wechat_recharge_posting import post_verified_recharge, register_verified_receipt

        staff_user = make_console_user(['wallet:recharge'])
        staff = get_or_create_account_for_legacy_user(staff_user)
        staff_user.admin_membership.account = staff
        staff_user.admin_membership.save(update_fields=['account'])
        buyer_user_id = self.boss.legacy_mapping.legacy_user_id
        wallet = Wallet.objects.get(user_id=buyer_user_id)
        Wallet.objects.filter(pk=wallet.pk).update(account=self.boss, coin_units_per_coin=100)
        intent = prepare_recharge(self.boss, **self.request)

        # Isolated channel transport. Responses carry a real signature from a
        # disposable provider key and go through the existing gateway verifier.
        PaymentEvidenceTest.setUpClass()
        channel = PaymentEvidenceTest()
        channel.setUp()
        gateway = WeChatPayGateway(channel.protocol, transport=channel.transport)
        payload = channel.payload()
        payload.update(out_trade_no=intent.merchant_order_no, appid=intent.appid, mchid=intent.mchid,
                       payer={'openid': intent.openid}, success_time=timezone.now().isoformat(),
                       amount={'total': 123, 'payer_total': 123, 'currency': 'CNY', 'payer_currency': 'CNY'},
                       promotion_detail=[])
        channel.protocol.app_id, channel.protocol.merchant_id = intent.appid, intent.mchid
        options = dict(intent_mchid=intent.mchid, intent_appid=intent.appid, out_trade_no=intent.merchant_order_no)
        channel.set_response({**payload, 'payer': {'openid': 'other-payer'}})
        with self.assertRaises(RechargeIntentConflict):
            register_verified_receipt(query_payment_evidence(gateway, **options))
        self.assertFalse(RechargeRecord.objects.exists())
        channel.set_response(payload)
        evidence = query_payment_evidence(gateway, **options)
        receipt = register_verified_receipt(evidence)
        self.assertEqual(register_verified_receipt(evidence).pk, receipt.pk)
        self.assertFalse(Transaction.objects.exists())
        with self.assertRaises(RechargeIntentConflict):
            post_verified_recharge(intent.pk, actor=self.boss)
        with patch('wallet.wechat_recharge_posting.get_account_permissions',
                   side_effect=({'wallet:recharge'}, set())):
            with self.assertRaises(RechargeIntentConflict):
                post_verified_recharge(intent.pk, actor=staff)
        receipt.refresh_from_db()
        self.assertIsNone(receipt.recharge_id)
        self.assertFalse(Transaction.objects.exists())
        from stores.closure import ClosureError
        from stores.closure_obligations import closure_obligation_readiness
        from stores.context import current_store

        with patch('wallet.wechat_recharge_posting.assert_new_activity_allowed', side_effect=ClosureError('已公示')):
            with self.assertRaisesMessage(RechargeIntentConflict, '财务核对结清'):
                post_verified_recharge(intent.pk, actor=staff)
        pending = {'code': 'WECHAT_RECHARGE_PENDING', 'resource': 'wechat_recharge_receipt',
                   'reference': f'wechat_recharge_receipt:{receipt.pk}'}
        self.assertIn(pending, closure_obligation_readiness(current_store())['blockers'])
        self.offer.gift_amount, self.offer.points_rate = 20, 180
        self.offer.save(update_fields=['gift_amount', 'points_rate'])

        posted = post_verified_recharge(intent.pk, actor=staff)
        self.assertEqual(post_verified_recharge(intent.pk, actor=staff).pk, posted.pk)
        self.assertEqual((posted.amount, posted.gift_amount, posted.paid_fen, posted.operator_account_id),
                         (1230, 80, 123, staff.pk))
        self.assertNotIn(pending, closure_obligation_readiness(current_store())['blockers'])
        lot = PointFundingLot.objects.get(source_key=f'recharge:{posted.pk}')
        self.assertEqual((lot.remaining, lot.gift_remaining, lot.points_rate), (1310, 80, 120))
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 1310)
        self.assertEqual(list(Transaction.objects.filter(wallet=wallet).order_by('pk').values_list('amount', flat=True)),
                         [1230, 80])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])
        admin_recharge = '/api/admin/wallets/recharge/'
        manual = dict(account_id=self.boss.pk, amount=1230, gift_amount=200, coin_units_per_coin=100)
        with override_settings(REQUIRE_RECHARGE_PROOF=False):
            duplicate = self.client.post(admin_recharge, {**manual, 'gift_amount': 80,
                'trade_no': posted.trade_no, 'client_request_id': 'repeat-through-console'}, format='json')
            self.assertEqual(duplicate.status_code, 409, duplicate.data)
            second = prepare_recharge(self.boss, **{**self.request, 'client_request_id': 'manual-first-wechat'})
            manual_result = self.client.post(admin_recharge, {**manual, 'trade_no': 'wx-manual-first',
                'client_request_id': 'original-through-console'}, format='json')
            self.assertEqual(manual_result.data['code'], 0, manual_result.data)
        payload.update(out_trade_no=second.merchant_order_no, transaction_id='wx-manual-first',
                       success_time=timezone.now().isoformat())
        channel.set_response(payload)
        register_verified_receipt(query_payment_evidence(gateway, **{**options,
                                                                    'out_trade_no': second.merchant_order_no}))
        linked = post_verified_recharge(second.pk, actor=staff)
        self.assertEqual(linked.pk, manual_result.data['data']['record']['id'])
        self.assertEqual((RechargeRecord.objects.count(), Transaction.objects.filter(wallet=wallet).count()), (2, 4))
