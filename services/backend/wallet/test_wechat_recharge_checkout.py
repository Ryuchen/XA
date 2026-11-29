import base64
import io
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.core.handlers.asgi import ASGIRequest
from django.db import DatabaseError
from django.test import override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APITestCase

from club_accounts.models import WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from integrations.wechatpay_gateway import TransportResponse
from orders.tests.factories import make_console_user, make_user
from stores.closure_obligations import closure_obligation_readiness
from stores.context import resolve_store, store_context
from stores.middleware import StoreMiddleware

from .models import RechargeRecord
from .wechat_recharge_models import WeChatRechargeIntent, WeChatRechargeReceipt


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class WeChatRechargeCheckoutTest(APITestCase):
    path = '/api/wallet/wechat-recharges/'

    def setUp(self):
        from integrations.test_wechatpay_payment_evidence import PaymentEvidenceTest

        self.enterContext(store_context(resolve_store()))
        self.boss = get_or_create_account_for_legacy_user(make_user())
        self.request = dict(appid='wx-isolated-recharge', mchid='1234567890', amount_fen=123,
                            client_request_id='wx-checkout-replay-1')
        WechatIdentity.objects.create(account=self.boss, channel='OFFICIAL_H5',
                                      appid=self.request['appid'], openid='isolated-payer')
        PaymentEvidenceTest.setUpClass()
        self.channel = PaymentEvidenceTest()
        self.channel.setUp()
        self.protocol = self.channel.protocol
        self.protocol.app_id, self.protocol.merchant_id = self.request['appid'], self.request['mchid']
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss)[0])
        self.responses = self.enterContext(patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send'))

    def accept(self, data, status=200):
        body = json.dumps(data).encode()
        self.responses.side_effect = None
        self.responses.return_value = TransportResponse(status, self.channel.sign(body), body)

    def checkout(self, **changes):
        payload = {key: self.request[key] for key in ('amount_fen', 'client_request_id')}
        return self.client.post(self.path, {**payload, **changes}, format='json', HTTP_HOST='sl.esports.club')

    def credentials(self):
        return patch('wallet.wechat_recharge_views.load_merchant',
            return_value=(self.protocol, True, 'https://sl.esports.club/api/wallet/wechat-recharges/notify/'))

    def real_credentials(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        private_key, platform_key = root / 'merchant.pem', root / 'platform.pem'
        private_key.write_bytes(self.channel.merchant.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        platform_key.write_bytes(self.channel.platform.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        config = root / 'merchants.json'
        merchant = {'appid': self.protocol.app_id, 'mchid': self.protocol.merchant_id,
            'serial': self.protocol.merchant_serial, 'api_v3_key': self.channel.key.decode(),
            'private_key_file': str(private_key), 'platform_key_files': {'PUB_KEY_ID_test': str(platform_key)},
            'enabled': True}
        config.write_text(json.dumps({'shenglang': merchant}), encoding='utf-8')
        return override_settings(WECHAT_RECHARGE_CREDENTIALS_FILE=str(config), WECHAT_H5_APPID=self.protocol.app_id)

    def test_original_prepay_and_authenticated_status(self):
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.real_credentials():
            first = self.checkout()
            repeat = self.checkout()
            conflict = self.checkout(amount_fen=321)
        self.assertEqual((first.status_code, repeat.status_code, conflict.status_code), (200, 200, 409))
        self.responses.assert_called_once()
        intent = WeChatRechargeIntent.objects.get()
        payload = json.loads(self.responses.call_args.args[3])
        self.assertEqual((payload['out_trade_no'], payload['payer'], payload['amount']),
                         (intent.merchant_order_no, {'openid': intent.openid}, {'total': 123, 'currency': 'CNY'}))
        self.assertEqual(payload['notify_url'], 'https://sl.esports.club/api/wallet/wechat-recharges/notify/')
        self.assertEqual(first.json()['data']['payment']['package'], 'prepay_id=wx-test-prepay')
        self.assertEqual(repeat.json()['data']['payment']['package'], 'prepay_id=wx-test-prepay')

        self.accept(self.paid_payload(intent))
        with self.real_credentials():
            status = self.client.post(f'{self.path}{intent.pk}/status/', {}, format='json', HTTP_HOST='sl.esports.club')
        self.assertEqual(status.json()['data']['status'], 'AWAITING_STAFF')
        self.assertTrue(self.responses.call_args.args[1].startswith('/v3/pay/transactions/out-trade-no/'))
        self.assertEqual(WeChatRechargeReceipt.objects.get().intent_id, intent.pk)
        self.assertFalse(RechargeRecord.objects.exists())

    def test_lost_response_tracks_exposure_and_recovers_original_out_trade_no(self):
        from stores.context import current_store

        self.responses.side_effect = TimeoutError
        with self.credentials():
            pending = self.checkout()
        self.assertEqual(pending.status_code, 202)
        intent = WeChatRechargeIntent.objects.get()
        self.assertIn('WECHAT_RECHARGE_ORDER_UNRESOLVED',
                      {row['code'] for row in closure_obligation_readiness(current_store())['blockers']})
        WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=timezone.now() - timedelta(minutes=1))
        no_order = json.dumps({'code': 'ORDER_NOT_EXIST'}).encode()
        body = json.dumps({'prepay_id': 'wx-replayed-prepay'}).encode()
        self.responses.side_effect = [TransportResponse(404, self.channel.sign(no_order), no_order),
                                      TransportResponse(200, self.channel.sign(body), body)]
        with self.credentials():
            recovered = self.checkout()
        self.assertEqual(recovered.status_code, 200)
        calls = self.responses.call_args_list
        self.assertEqual([call.args[0] for call in calls], ['POST', 'GET', 'POST'])
        self.assertEqual(json.loads(calls[0].args[3]), json.loads(calls[2].args[3]))

    def paid_payload(self, intent):
        return {**self.channel.payload(), 'out_trade_no': intent.merchant_order_no, 'appid': intent.appid,
            'mchid': intent.mchid, 'payer': {'openid': intent.openid}, 'success_time': timezone.now().isoformat(),
            'promotion_detail': [], 'amount': {'total': 123, 'payer_total': 123, 'currency': 'CNY',
                                                'payer_currency': 'CNY'}}

    def notify(self, payload, *, duplicate_header=False):
        ciphertext = AESGCM(self.channel.key).encrypt(b'123456789012', json.dumps(payload).encode(), b'pay')
        body = json.dumps({'id': 'recharge-notice-1', 'event_type': 'TRANSACTION.SUCCESS',
            'resource_type': 'encrypt-resource', 'resource': {'original_type': 'transaction',
                'algorithm': 'AEAD_AES_256_GCM', 'nonce': '123456789012', 'associated_data': 'pay',
                'ciphertext': base64.b64encode(ciphertext).decode()}}).encode()
        headers = [(key.lower().encode(), value.encode()) for key, value in self.channel.sign(body).items()]
        if duplicate_header:
            headers.append(headers[0])
        path = f'{self.path}notify/'
        request = ASGIRequest({'method': 'POST', 'type': 'http', 'path': path, 'scheme': 'https',
                              'headers': [(b'host', b'sl.esports.club'), *headers]}, io.BytesIO(body))
        return StoreMiddleware(resolve(path).func)(request)

    def test_callback_rejects_duplicates_and_wrong_payer_and_persists_once(self):
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            valid = self.paid_payload(WeChatRechargeIntent.objects.get())
            self.assertEqual(self.notify(valid, duplicate_header=True).status_code, 400)
            self.assertEqual(self.notify({**valid, 'payer': {'openid': 'different-buyer'}}).status_code, 400)
            self.assertFalse(WeChatRechargeReceipt.objects.exists())
            with patch('wallet.wechat_recharge_views.register_verified_receipt', side_effect=DatabaseError):
                self.assertEqual(self.notify(valid).status_code, 503)
            self.assertEqual(self.notify(valid).status_code, 204)
            self.assertEqual(self.notify(valid).status_code, 204)
        self.assertEqual(WeChatRechargeReceipt.objects.get().notification_id, 'recharge-notice-1')
        self.assertFalse(RechargeRecord.objects.exists())

    def test_payer_binding_rechecked_after_remote_response(self):
        self.accept({'prepay_id': 'wx-test-prepay'})
        signed_response = self.responses.return_value

        def unbind_during_payment(*args, **kwargs):
            self.boss.wechat_identities.all().delete()
            return signed_response

        self.responses.side_effect = unbind_during_payment
        with self.credentials():
            result = self.checkout()
        self.assertEqual(result.status_code, 409)
        self.assertEqual(WeChatRechargeIntent.objects.get().prepay_id, 'wx-test-prepay')

    def test_new_payment_rechecks_closure_after_wallet_gate(self):
        from stores.closure import ClosureError

        published = False

        def wait_for_gate():
            nonlocal published
            published = True

        def require_open(store):
            if published:
                raise ClosureError('门店已公示', 409)

        with (self.credentials(),
              patch('wallet.wechat_recharge_views.admit_wallet_write', side_effect=wait_for_gate),
              patch('wallet.wechat_recharge_views.assert_new_activity_allowed', side_effect=require_open)):
            result = self.checkout()
        self.assertEqual(result.status_code, 409)
        self.responses.assert_not_called()
        self.assertIsNone(WeChatRechargeIntent.objects.get().last_submit_at)

    def test_staff_can_reconcile_original_unpaid_order_without_the_buyer(self):
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
        intent = WeChatRechargeIntent.objects.get()
        stale = timezone.now() - timedelta(minutes=2)
        WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=stale, payment_expires_at=stale)
        type(self.boss).objects.filter(pk=self.boss.pk).update(can_login=False)
        staff_user = make_console_user(['wallet:recharge'])
        staff = get_or_create_account_for_legacy_user(staff_user)
        staff_user.admin_membership.account = staff
        staff_user.admin_membership.save(update_fields=['account'])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])
        body = json.dumps({**self.paid_payload(intent), 'trade_state': 'NOTPAY'}).encode()
        self.responses.side_effect = [TransportResponse(200, self.channel.sign(body), body),
                                      TransportResponse(204, self.channel.sign(b''), b'')]
        url = f'/api/admin/wallets/wechat-recharge-orders/{intent.pk}/reconcile/'
        with self.credentials():
            closed = self.client.post(url, {}, format='json', HTTP_HOST='sl.esports.club')
        self.assertEqual(closed.status_code, 200, closed.content)
        self.assertEqual(closed.json()['data']['status'], 'CLOSED')
        self.assertIsNotNone(WeChatRechargeIntent.objects.get().channel_closed_at)
        self.assertFalse(WeChatRechargeReceipt.objects.exists())
