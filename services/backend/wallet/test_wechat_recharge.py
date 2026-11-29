from rest_framework.test import APITestCase
from unittest.mock import patch

from club_accounts.models import WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from engagement.models import RechargePackage
from orders.tests.factories import make_user
from stores.context import resolve_store, store_context

from .models import RechargeRecord, Transaction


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
