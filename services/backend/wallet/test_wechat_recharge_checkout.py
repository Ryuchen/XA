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
from django.db import DatabaseError, InterfaceError
from django.test import override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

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

    def capabilities(self):
        return self.client.get(self.path, HTTP_HOST='sl.esports.club')

    def test_capabilities_scope_and_never_contact_wechat(self):
        self.assertFalse(self.capabilities().json()['data']['available'])
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            self.responses.reset_mock()
            data = self.capabilities().json()['data']
            self.assertEqual((data['available'], data['linked'], data['business_cycle']),
                             (True, True, intent.buyer_cycle))
            self.assertEqual(data['pending'], {'id': intent.pk, 'amount_fen': intent.amount_fen,
                                              'client_request_id': intent.client_request_id})
            self.assertEqual(data['account_id'], str(self.boss.pk))
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(buyer_cycle=intent.buyer_cycle + 1)
            self.assertIsNone(self.capabilities().json()['data']['pending'])
            other = get_or_create_account_for_legacy_user(make_user())
            self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(other)[0])
            data = self.capabilities().json()['data']
            self.assertFalse(data['linked'])
            self.assertIsNone(data['pending'])
            self.responses.assert_not_called()

    def test_only_signed_unpaid_original_with_prepay_can_resume_cashier(self):
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            url = f'{self.path}{intent.pk}/status/'
            self.responses.side_effect = TimeoutError
            response = self.client.post(url, HTTP_HOST='sl.esports.club')
            self.assertEqual(response.json()['data']['status'], 'PENDING')
            self.accept({**self.paid_payload(intent), 'trade_state': 'NOTPAY'})
            response = self.client.post(url, HTTP_HOST='sl.esports.club')
        self.assertEqual(response.json()['data']['status'], 'UNPAID')
        self.assertIsNone(response.json()['data']['payment'])

    def test_observed_refund_blocks_late_success_and_manual_credit_for_the_same_trade(self):
        self.exercise_observed_refund(callback_first=False)

    def test_staff_rechecks_the_channel_after_a_success_notice_before_posting(self):
        self.exercise_observed_refund(callback_first=True)

    def test_refund_observation_survives_optional_missing_payment_details(self):
        self.exercise_observed_refund(callback_first=False, limited_details=True)

    def test_staff_can_complete_the_trade_identity_of_an_existing_refund_observation(self):
        self.exercise_observed_refund(callback_first=False, limited_details=True, initially_missing_trade=True)

    def recharge_operator(self):
        from .models import Wallet

        employee = make_console_user(['wallet:recharge'])
        staff = get_or_create_account_for_legacy_user(employee)
        employee.admin_membership.account = staff
        employee.admin_membership.save(update_fields=['account'])
        admin = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])
        wallet = Wallet.objects.get(user_id=self.boss.legacy_mapping.legacy_user_id)
        Wallet.objects.filter(pk=wallet.pk).update(account=self.boss)
        return admin, wallet

    def manual_recharge(self, admin, trade):
        from orders.tests.test_release_flow import screenshot

        return admin.post('/api/admin/wallets/recharge/', {
            'account_id': self.boss.pk, 'amount': 123, 'coin_units_per_coin': 10,
            'trade_no': trade, 'proof_image': screenshot(), 'client_request_id': 'isolated-manual-duplicate',
        }, format='multipart')

    def exercise_observed_refund(self, *, callback_first, limited_details=False, initially_missing_trade=False):
        from engagement.models import PointFundingLot, PointLedger
        from stores.db import transaction
        from .models import Transaction

        admin, wallet = self.recharge_operator()
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            status_url = f'{self.path}{intent.pk}/status/'
            staff_url = f'/api/admin/wallets/wechat-recharge-orders/{intent.pk}/reconcile/'
            success = self.paid_payload(intent)
            if callback_first:
                self.assertEqual(self.notify(success).status_code, 204)
                self.assertEqual(admin.get(staff_url).json()['data']['status'], 'AWAITING_STAFF')
            refunded = {**success, 'trade_state': 'REFUND'}
            if callback_first:
                refunded['success_time'] = (timezone.now() + timedelta(seconds=1)).isoformat()
            if limited_details:
                for field in ('payer', 'amount', 'success_time'):
                    refunded.pop(field)
            self.accept({key: value for key, value in refunded.items() if key != 'transaction_id'}
                        if initially_missing_trade else refunded)
            observed = (admin.post(staff_url) if callback_first else
                        self.client.post(status_url, HTTP_HOST='sl.esports.club'))
            self.assertEqual(observed.json()['data']['status'], 'PENDING')
            if limited_details:
                self.assertFalse(WeChatRechargeReceipt.objects.exists())
                data = admin.get(staff_url).json()['data']
                self.assertEqual((data['status'], data['paid_fen']), ('REVIEW', None))
                if initially_missing_trade:
                    self.assertIsNone(data['wechat_transaction_id'])
                    self.accept(refunded)
                    self.assertEqual(admin.post(staff_url).json()['data']['status'], 'PENDING')
                    identified = admin.get(staff_url).json()['data']
                    self.assertEqual((identified['wechat_transaction_id'], identified['paid_fen']),
                                     (success['transaction_id'], None))
                queue = admin.get('/api/admin/wallets/wechat-recharge-receipts/').json()['data']['results']
                self.assertEqual([(row['intent_id'], row['status'], row['paid_fen']) for row in queue],
                                 [(intent.pk, 'REVIEW', None)])
                self.assertEqual(self.manual_recharge(admin, success['transaction_id']).status_code, 409)
            signature = WeChatRechargeIntent.objects.get(pk=intent.pk).refund_observation
            self.responses.reset_mock()
            self.assertEqual(self.notify(success).status_code, 204)
            self.assertEqual(self.notify(success).status_code, 204)
            status = self.client.post(status_url, HTTP_HOST='sl.esports.club').json()['data']
            self.assertEqual((status['status'], status['payment']), ('PENDING', None))
            checkout = self.checkout().json()['data']
            self.assertEqual((checkout['status'], checkout['payment']), ('PENDING', None))
            self.responses.assert_not_called()
            self.assertEqual(WeChatRechargeIntent.objects.get(pk=intent.pk).refund_observation, signature)

        receipt = WeChatRechargeReceipt.objects.get(intent=intent)
        self.assertEqual(receipt.notification_id, 'recharge-notice-1')
        self.assertIsNone(receipt.recharge_id)
        self.assertFalse(hasattr(receipt, 'closure_refund'))
        self.assertEqual(admin.get(staff_url).json()['data']['status'], 'REVIEW')
        queue = admin.get('/api/admin/wallets/wechat-recharge-receipts/').json()['data']['results']
        self.assertEqual([(row['intent_id'], row['status']) for row in queue], [(intent.pk, 'REVIEW')])
        self.assertEqual(admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/').status_code, 409)
        manual = self.manual_recharge(admin, success['transaction_id'])
        self.assertEqual(manual.status_code, 409, manual.content)
        self.assertEqual(manual.json()['errorCode'], 'WECHAT_RECHARGE_REFUND_REVIEW')
        with transaction.atomic():
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(refund_observation='invalid')
            damaged = admin.get(staff_url).json()['data']
            self.assertEqual((damaged['status'], damaged['paid_fen'], damaged['wechat_transaction_id']),
                             ('REVIEW', None, None))
            self.assertEqual(admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/').status_code, 409)
            transaction.set_rollback(True)
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        self.assertFalse(PointFundingLot.objects.exists())
        self.assertFalse(PointLedger.objects.exists())
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 0)

    def test_observed_refund_still_recovers_a_verified_credit_posted_before_the_query(self):
        from .models import Transaction

        admin, wallet = self.recharge_operator()
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            payload = self.paid_payload(intent)
            manual = self.manual_recharge(admin, payload['transaction_id'])
            self.assertEqual(manual.status_code, 200, manual.content)
            record = RechargeRecord.objects.get()
            self.accept({**payload, 'trade_state': 'REFUND'})
            self.client.post(f'{self.path}{intent.pk}/status/', HTTP_HOST='sl.esports.club')
            self.assertEqual(self.notify(payload).status_code, 204)
            url = f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/'
            original = admin.post(url)
            self.assertEqual(original.status_code, 200, original.content)
            self.assertEqual(admin.post(url).json(), original.json())
            self.assertEqual(WeChatRechargeReceipt.objects.get(intent=intent).recharge_id, record.pk)
        self.assertEqual(RechargeRecord.objects.count(), 1)
        self.assertEqual(Transaction.objects.count(), 1)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 123)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_refund_state_recovers_late_payment_without_treating_it_as_refunded(self):
        from stores.closure import NOTICE_POLICY_VERSION
        from stores.context import current_store
        from stores.models import PlatformAccount, PlatformRoleGrant, StoreClosureNotice
        from stores.platform_auth import issue_tokens
        from .models import Transaction

        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            status_url = f'{self.path}{intent.pk}/status/'
            store, started_at = current_store(), timezone.now()
            finance = PlatformAccount.objects.create(username='finance-lost-recharge-notification',
                phone='13800009885', is_phone_verified=True)
            StoreClosureNotice.objects.create(store=store, applicant=finance, reason_category='OPERATOR_REQUEST',
                reason='隔离闭店充值恢复', started_at=started_at, notice_policy_version=NOTICE_POLICY_VERSION, notice_days=30,
                earliest_settlement_at=started_at + timedelta(days=30), client_request_id='closure-original-recovery',
                request_fingerprint='a' * 64, clock_source='ISOLATED', clock_identity='ISOLATED')
            late_payment = {**self.paid_payload(intent), 'trade_state': 'REFUND'}
            self.accept({**late_payment, 'payer': {'openid': 'other-payer'}})
            self.assertEqual(self.client.post(status_url, HTTP_HOST='sl.esports.club').status_code, 409)
            self.assertFalse(WeChatRechargeReceipt.objects.exists())
            self.accept(late_payment)
            self.responses.reset_mock()
            recovered = self.client.post(status_url, HTTP_HOST='sl.esports.club')
            self.assertEqual(recovered.status_code, 202, recovered.content)
            self.assertEqual(recovered.json()['data']['status'], 'PENDING')
            self.assertEqual(self.client.post(status_url, HTTP_HOST='sl.esports.club').json(), recovered.json())
            self.responses.assert_called_once()

        receipt = WeChatRechargeReceipt.objects.get(intent=intent)
        self.assertEqual(receipt.transaction_id, late_payment['transaction_id'])
        self.assertIsNone(receipt.recharge_id)
        self.assertFalse(hasattr(receipt, 'closure_refund'))
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        blockers = {row['code'] for row in closure_obligation_readiness(store)['blockers']}
        self.assertIn('WECHAT_RECHARGE_PENDING', blockers)
        self.assertNotIn('WECHAT_RECHARGE_ORDER_UNRESOLVED', blockers)

        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=store.slug)
        finance_url = f'/api/admin/platform/wechat-recharge-refunds/{store.slug}/{receipt.pk}'
        finance_client = APIClient(HTTP_HOST='admin.esports.club',
                                   HTTP_AUTHORIZATION='Bearer ' + issue_tokens(finance, 'SMS', finance.phone)[0])
        refund_no = 'merchant-original-refund'
        verification = {'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': refund_no}
        refund = {'out_trade_no': intent.merchant_order_no, 'transaction_id': receipt.transaction_id,
                  'out_refund_no': refund_no, 'refund_id': 'external-refund-1', 'channel': 'ORIGINAL',
                  'status': 'SUCCESS', 'success_time': timezone.now().isoformat(),
                  'amount': {'total': 123, 'refund': 123, 'payer_total': 123, 'payer_refund': 123,
                             'settlement_total': 123, 'settlement_refund': 123, 'discount_refund': 0, 'currency': 'CNY'}}
        with patch('wallet.wechat_recharge_gateway.load_merchant', return_value=(self.protocol, True, intent.notify_url)):
            self.accept({**refund, 'amount': {**refund['amount'], 'refund': 122, 'payer_refund': 122, 'settlement_refund': 122}})
            self.assertEqual(finance_client.post(finance_url, verification, format='json').status_code, 409)
            self.assertIn('WECHAT_RECHARGE_PENDING',
                          {row['code'] for row in closure_obligation_readiness(store)['blockers']})
            self.accept(refund)
            self.responses.reset_mock()
            finished = finance_client.post(finance_url, verification, format='json')
            self.assertEqual(finished.status_code, 200, finished.content)
            self.assertEqual(finished.json()['data']['status'], 'SUCCESS')
            self.assertEqual(finance_client.post(finance_url, verification, format='json').json(), finished.json())
            self.responses.assert_called_once()
        self.assertEqual(self.client.post(status_url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'REFUNDED')
        self.assertNotIn('WECHAT_RECHARGE_PENDING',
                         {row['code'] for row in closure_obligation_readiness(store)['blockers']})
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())

    def test_signed_absence_closes_an_expired_original_that_never_exposed_prepay(self):
        from stores.context import current_store

        self.responses.side_effect = TimeoutError
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 202)
            intent = WeChatRechargeIntent.objects.get()
            url = f'{self.path}{intent.pk}/status/'
            self.accept({'code': 'ORDER_NOT_EXIST'}, status=404)
            self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'PENDING')
            stale = timezone.now() - timedelta(minutes=1)
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=stale)
            self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'RETRYABLE')
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(payment_expires_at=stale)
            self.responses.reset_mock()
            self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'CLOSED')
            self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'CLOSED')
            self.assertEqual(self.checkout().json()['data']['status'], 'CLOSED')
            self.responses.assert_called_once()
            self.assertEqual(self.responses.call_args.args[0], 'GET')
            intent.refresh_from_db()
        self.assertIsNone(intent.channel_closed_at)
        self.assertTrue(intent.channel_close_evidence)
        self.assertIsNone(self.capabilities().json()['data']['pending'])
        self.assertNotIn('WECHAT_RECHARGE_ORDER_UNRESOLVED',
                         {row['code'] for row in closure_obligation_readiness(current_store())['blockers']})
        self.assertFalse(WeChatRechargeReceipt.objects.exists())
        self.assertFalse(RechargeRecord.objects.exists())
        WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=None, payment_expires_at=None,
                                                                notify_url='')
        self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'PENDING')
        self.assertIn('WECHAT_RECHARGE_ORDER_UNRESOLVED',
                      {row['code'] for row in closure_obligation_readiness(current_store())['blockers']})
        WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=intent.last_submit_at,
            payment_expires_at=intent.payment_expires_at, notify_url=intent.notify_url)
        with self.credentials():
            self.assertEqual(self.notify(self.paid_payload(intent)).status_code, 204)
            self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'AWAITING_STAFF')
        self.assertIn('WECHAT_RECHARGE_PENDING',
                      {row['code'] for row in closure_obligation_readiness(current_store())['blockers']})
        self.assertFalse(RechargeRecord.objects.exists())

    def test_expired_absence_is_rechecked_when_prepay_arrives_during_query(self):
        self.responses.side_effect = TimeoutError
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 202)
            intent = WeChatRechargeIntent.objects.get()
            stale = timezone.now() - timedelta(minutes=2)
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=stale, payment_expires_at=stale)
            self.accept({'code': 'ORDER_NOT_EXIST'}, status=404)

            def receive_prepay_then_absence(*args, **kwargs):
                WeChatRechargeIntent.objects.filter(pk=intent.pk).update(prepay_id='wx-response-after-timeout')
                return self.responses.return_value

            self.responses.side_effect = receive_prepay_then_absence
            response = self.client.post(f'{self.path}{intent.pk}/status/', HTTP_HOST='sl.esports.club')
            self.assertEqual(response.json()['data']['status'], 'PENDING')
        intent.refresh_from_db()
        self.assertEqual(intent.prepay_id, 'wx-response-after-timeout')
        self.assertEqual(intent.channel_close_evidence, '')

    def test_signed_absence_cannot_close_changed_original_merchant_terms(self):
        self.responses.side_effect = TimeoutError
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 202)
            intent = WeChatRechargeIntent.objects.get()
            stale = timezone.now() - timedelta(minutes=2)
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=stale, payment_expires_at=stale)
            self.accept({'code': 'ORDER_NOT_EXIST'}, status=404)

            def change_original_terms(*args, **kwargs):
                WeChatRechargeIntent.objects.filter(pk=intent.pk).update(mchid='1234567891')
                return self.responses.return_value

            self.responses.side_effect = change_original_terms
            result = self.client.post(f'{self.path}{intent.pk}/status/', HTTP_HOST='sl.esports.club')
        self.assertEqual(result.json()['data']['status'], 'PENDING')
        self.assertEqual(WeChatRechargeIntent.objects.get(pk=intent.pk).channel_close_evidence, '')

    def test_expired_original_with_exposed_prepay_stays_pending_after_signed_absence(self):
        from stores.context import current_store

        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().json()['data']['status'], 'PAYABLE')
            intent = WeChatRechargeIntent.objects.get()
            stale = timezone.now() - timedelta(minutes=2)
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(last_submit_at=stale, payment_expires_at=stale)
            self.accept({'code': 'ORDER_NOT_EXIST'}, status=404)
            self.responses.reset_mock()
            result = self.client.post(f'{self.path}{intent.pk}/status/', HTTP_HOST='sl.esports.club')
            self.assertEqual(result.json()['data']['status'], 'PENDING')
            self.responses.assert_called_once()
            self.assertEqual(self.responses.call_args.args[0], 'GET')
        intent.refresh_from_db()
        self.assertIsNone(intent.channel_closed_at)
        self.assertIn('WECHAT_RECHARGE_ORDER_UNRESOLVED',
                      {row['code'] for row in closure_obligation_readiness(current_store())['blockers']})

    def test_original_never_submitted_expires_without_contacting_wechat(self):
        from .wechat_recharge import prepare_recharge

        intent = prepare_recharge(self.boss, **self.request)
        url = f'{self.path}{intent.pk}/status/'
        self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'UNSUBMITTED')
        WeChatRechargeIntent.objects.filter(pk=intent.pk).update(created_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.capabilities().json()['data']['pending']['id'], intent.pk)
        self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'CLOSED')
        self.assertIsNone(self.capabilities().json()['data']['pending'])
        self.responses.assert_not_called()

    def test_capabilities_keeps_unproven_older_recharge_after_newer_recharge_is_posted(self):
        from .models import Wallet
        from .wechat_recharge_posting import post_verified_recharge

        staff_user = make_console_user(['wallet:recharge'])
        staff = get_or_create_account_for_legacy_user(staff_user)
        staff_user.admin_membership.account = staff
        staff_user.admin_membership.save(update_fields=['account'])
        Wallet.objects.filter(user_id=self.boss.legacy_mapping.legacy_user_id).update(account=self.boss)
        intents = []
        with self.credentials():
            for number in range(2):
                self.accept({'prepay_id': f'wx-test-prepay-{number}'})
                result = self.checkout(client_request_id=f'checkout-pending-evidence-{number}')
                self.assertEqual(result.status_code, 200, result.content)
                intent = WeChatRechargeIntent.objects.get(pk=result.json()['data']['id'])
                intents.append(intent)
                self.accept({**self.paid_payload(intent), 'transaction_id': f'{number + 1:032d}'})
                url = f'{self.path}{intent.pk}/status/'
                self.assertEqual(self.client.post(url, HTTP_HOST='sl.esports.club').json()['data']['status'], 'AWAITING_STAFF')
                post_verified_recharge(intent.pk, actor=staff)
            self.assertIsNone(self.capabilities().json()['data']['pending'])
            WeChatRechargeReceipt.objects.filter(intent=intents[0]).update(evidence_signature='damaged-evidence')
            self.assertEqual(self.capabilities().json()['data']['pending']['id'], intents[0].pk)

    def real_credentials(self, **merchant_changes):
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
            'enabled': True, **merchant_changes}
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

    def test_owner_status_and_checkout_share_original_posted_funding_limit(self):
        from django.shortcuts import get_object_or_404
        from engagement.models import OrderPointAllocation, PointFundingLot, RechargePackage
        from engagement.services import funding_lot_in_units
        from orders.tests.factories import make_provider, make_service, make_service_category
        from stores.db import transaction

        RechargePackage.objects.create(amount=123, gift_amount=20)
        admin, wallet = self.recharge_operator()
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.real_credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            status_url = f'{self.path}{intent.pk}/status/'
            self.accept(self.paid_payload(intent))
            self.assertEqual(self.client.post(status_url, HTTP_HOST='sl.esports.club').data['data']['status'],
                             'AWAITING_STAFF')
            posted = admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/', {})
            self.assertEqual(posted.status_code, 200, posted.content)
        record = RechargeRecord.objects.get()
        lots = PointFundingLot.objects.filter(source_key=f'recharge:{record.pk}')
        lot = lots.get()
        self.assertEqual((record.amount, record.gift_amount, lot.remaining), (123, 20, 143))

        def replies():
            return self.client.post(status_url, HTTP_HOST='sl.esports.club'), self.checkout()

        with override_settings(WECHAT_RECHARGE_CREDENTIALS_FILE=''):
            self.responses.reset_mock()
            for changes in ({'business_cycle': self.boss.business_cycle + 1}, {'can_login': False},
                            {'account_type': 'STAFF'}, {'is_active': False}, {'license_membership_active': False}):
                with self.subTest(current_buyer=changes), transaction.atomic():
                    # The token resolved the original account before the original intent query runs.
                    def lookup_after_buyer_changed(*args, **kwargs):
                        type(self.boss).objects.filter(pk=self.boss.pk).update(**changes)
                        return get_object_or_404(*args, **kwargs)

                    with patch('wallet.wechat_recharge_views.get_object_or_404',
                               side_effect=lookup_after_buyer_changed) as lookup:
                        rejected = self.client.post(status_url, HTTP_HOST='sl.esports.club')
                    old_session = self.client.post(status_url, HTTP_HOST='sl.esports.club')
                    transaction.set_rollback(True)
                    lookup.assert_called_once()
                    self.assertEqual(rejected.status_code, 404, rejected.content)
                    self.assertEqual(old_session.status_code, 401, old_session.content)
            player = make_provider(is_verified=True)
            provider = get_or_create_account_for_legacy_user(player)
            player.escort_profile.account = provider
            player.escort_profile.save(update_fields=['account'])
            gift = make_service(price=50, service_category=make_service_category(is_gift=True))
            paid = self.client.post('/api/orders/gifts/send/', {'gift_service_id': gift.pk, 'provider_id': provider.pk,
                'quantity': 1, 'expected_amount': 50, 'client_request_id': 'spend-original-recharge'},
                format='json', HTTP_HOST='sl.esports.club')
            self.assertEqual(paid.data['code'], 0, paid.content)
            self.assertTrue(OrderPointAllocation.objects.filter(
                order_id=paid.data['data']['id'], lot=lot, amount=50).exists())
            for units, remaining, limit, gift_limit in ((10, 93, 143, 20), (100, 930, 1430, 200)):
                with self.subTest(coin_units_per_coin=units), transaction.atomic():
                    lot = lots.get()
                    if fields := funding_lot_in_units(lot, units):
                        lot.save(update_fields=fields)
                    self.assertEqual(lot.remaining, remaining)
                    status, checkout = replies()
                    self.assertEqual((status.status_code, checkout.status_code), (200, 200))
                    self.assertEqual(status.data, checkout.data)
                    self.assertEqual((status.data['data']['status'], status.data['data']['payment']), ('POSTED', None))
                    for balance in ({'gift_remaining': None}, {'remaining': 0, 'gift_remaining': 0}):
                        lots.update(**balance)
                        status, checkout = replies()
                        self.assertEqual((status.status_code, checkout.status_code), (200, 200))
                        self.assertEqual(status.data, checkout.data)
                        self.assertEqual(status.data['data']['status'], 'POSTED')
                    for invalid in ({'remaining': remaining, 'gift_remaining': gift_limit + 1},
                                    {'remaining': limit + 1, 'gift_remaining': gift_limit},
                                    {'kind': PointFundingLot.Kind.GIFT, 'gift_remaining': None},
                                    {'kind': PointFundingLot.Kind.COMPENSATION, 'gift_remaining': None}):
                        with self.subTest(batch=invalid), transaction.atomic():
                            lots.update(**invalid)
                            status, checkout = replies()
                            self.assertEqual((status.status_code, checkout.status_code), (409, 409))
                            self.assertEqual(status.data, checkout.data)
                            transaction.set_rollback(True)
                    transaction.set_rollback(True)
            self.responses.assert_not_called()
        self.assertEqual(lots.get().remaining, 93)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 93)
        self.assertEqual(RechargeRecord.objects.count(), 1)

    def test_owner_reads_posted_recharge_after_merchant_changes(self):
        from stores.db import transaction

        from .models import Transaction
        from .wechat_recharge_gateway import load_merchant

        admin, wallet = self.recharge_operator()
        unpaid_key = 'original-unpaid-recharge'
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.real_credentials():
            self.assertEqual(self.checkout(client_request_id=unpaid_key).status_code, 200)
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get(client_request_id=self.request['client_request_id'])
            status_url = f'{self.path}{intent.pk}/status/'
            self.accept(self.paid_payload(intent))
            status = self.client.post(status_url, HTTP_HOST='sl.esports.club')
            self.assertEqual(status.data['data']['status'], 'AWAITING_STAFF')
            posted = admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/', {})
            self.assertEqual(posted.status_code, 200, posted.content)
            original = self.client.post(status_url, HTTP_HOST='sl.esports.club')
        self.assertEqual((original.status_code, original.data['data']['status']), (200, 'POSTED'))
        self.assertIsNone(original.data['data']['payment'])
        record = RechargeRecord.objects.get()
        wallet.refresh_from_db()
        balance = wallet.balance
        self.responses.reset_mock()

        for changes, expected_enabled, unpaid_status in (
            ({'mchid': '9876543210'}, True, 409),
            ({'appid': 'wx-rotated-recharge'}, False, 409),
            ({'enabled': False}, False, 503),
        ):
            with self.subTest(merchant=changes), self.real_credentials(**changes):
                protocol, enabled, _ = load_merchant(resolve_store())
                self.assertEqual(protocol.merchant_id, changes.get('mchid', intent.mchid))
                self.assertEqual(protocol.app_id, changes.get('appid', intent.appid))
                self.assertEqual(enabled, expected_enabled)
                status = self.client.post(status_url, HTTP_HOST='sl.esports.club')
                retry = self.checkout()
                self.assertEqual((status.status_code, retry.status_code), (200, 200), retry.content)
                self.assertEqual(status.data, original.data)
                self.assertEqual(retry.data, original.data)
                self.assertEqual(self.checkout(amount_fen=124).status_code, 409)
                unpaid = self.checkout(client_request_id=unpaid_key)
                self.assertEqual(unpaid.status_code, unpaid_status, unpaid.content)
                if not enabled:
                    self.assertEqual(self.checkout(client_request_id='new-after-disabled').status_code, 503)
                for rows, damage in (
                    (WeChatRechargeReceipt.objects.filter(intent=intent), {'evidence_signature': 'damaged'}),
                    (Transaction.objects.filter(pk=record.recharge_tx_id), {'amount': record.amount + 1}),
                ):
                    with self.subTest(damage=damage), transaction.atomic():
                        self.assertEqual(rows.update(**damage), 1)
                        status = self.client.post(status_url, HTTP_HOST='sl.esports.club')
                        retry = self.checkout()
                        self.assertEqual((status.status_code, retry.status_code), (409, 409))
                        self.assertEqual(status.data, retry.data)
                        transaction.set_rollback(True)
        self.responses.assert_not_called()
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, balance), (123, 123))
        self.assertEqual(RechargeRecord.objects.count(), 1)
        self.assertEqual(WeChatRechargeReceipt.objects.count(), 1)
        self.assertEqual(WeChatRechargeIntent.objects.count(), 2)
        self.assertEqual(list(Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.TOPUP)
                              .values_list('pk', 'amount')), [(record.recharge_tx_id, 123)])

    def test_checkout_verifies_funding_if_recharge_posts_after_original_lookup(self):
        from engagement.models import PointFundingLot
        from stores.db import transaction

        from .models import Transaction
        from .wechat_recharge_views import _owned_intent, _receipt_reply

        admin, wallet = self.recharge_operator()
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            status_url = f'{self.path}{intent.pk}/status/'
            paid = self.paid_payload(intent)
            self.responses.reset_mock()
            for lookup in (1, 2, 3, 4):
                for damaged in (False, True):
                    with self.subTest(lookup=lookup, damaged=damaged), transaction.atomic():
                        self.assertFalse(WeChatRechargeReceipt.objects.exists())
                        lookups = 0

                        def publish_original_receipt():
                            self.assertEqual(self.notify(paid).status_code, 204)
                            posted = admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/', {})
                            self.assertEqual(posted.status_code, 200, posted.content)
                            record = RechargeRecord.objects.get()
                            self.assertEqual(record.amount, 123)
                            if damaged:
                                self.assertEqual(PointFundingLot.objects.filter(
                                    source_key=f'recharge:{record.pk}', remaining=123).update(remaining=124), 1)

                        def read_intent(*args, **kwargs):
                            nonlocal lookups
                            lookups += 1
                            if lookups == lookup and lookup % 2:
                                publish_original_receipt()
                            return _owned_intent(*args, **kwargs)

                        def read_receipt(*args, **kwargs):
                            result = _receipt_reply(*args, **kwargs)
                            # Publish between the unlocked read and the next atomic block.
                            if lookups == lookup - 1 and lookup % 2 == 0:
                                self.assertIsNone(result)
                                publish_original_receipt()
                            return result

                        with (patch('wallet.wechat_recharge_views._owned_intent', side_effect=read_intent),
                              patch('wallet.wechat_recharge_views._receipt_reply', side_effect=read_receipt)):
                            first = self.checkout()
                        self.assertEqual(lookups, lookup)
                        status = self.client.post(status_url, HTTP_HOST='sl.esports.club')
                        retry = self.checkout()
                        expected = 409 if damaged else 200
                        self.assertEqual((first.status_code, status.status_code, retry.status_code),
                                         (expected, expected, expected), (first.data, status.data, retry.data))
                        self.assertEqual(first.data, status.data)
                        self.assertEqual(first.data, retry.data)
                        if not damaged:
                            self.assertEqual((first.data['data']['status'], first.data['data']['payment']),
                                             ('POSTED', None))
                        wallet.refresh_from_db()
                        self.assertEqual(wallet.balance, 123)
                        self.assertEqual(list(Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.TOPUP)
                                              .values_list('amount', flat=True)), [123])
                        transaction.set_rollback(True)
        self.responses.assert_not_called()

    def test_posted_owner_receipts_recheck_current_payment_session(self):
        from django.db.models import F
        from stores.db import transaction

        from .models import Transaction
        from .wechat_recharge_views import _verify_posted_funding_lot

        admin, wallet = self.recharge_operator()
        self.boss.phone = '13800000401'
        self.boss.is_phone_verified = True
        self.boss.save(update_fields=['phone', 'is_phone_verified'])

        def use_phone_session(buyer):
            token, _ = issue_account_tokens(buyer, auth_method='password_sms')
            self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

        use_phone_session(self.boss)
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.real_credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            status_url = f'{self.path}{intent.pk}/status/'
            self.accept(self.paid_payload(intent))
            self.assertEqual(self.client.post(status_url, HTTP_HOST='sl.esports.club').data['data']['status'],
                             'AWAITING_STAFF')
            posted = admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/', {})
            self.assertEqual(posted.status_code, 200, posted.content)

        def status():
            return self.client.post(status_url, HTTP_HOST='sl.esports.club')

        def replies():
            return status(), self.checkout()

        def assert_denied(response, status_code):
            self.assertEqual(response.status_code, status_code, response.content)
            self.assertNotIn('data', response.data)

        def assert_posted():
            first, retry = replies()
            self.assertEqual((first.status_code, retry.status_code), (200, 200))
            self.assertEqual(first.data, retry.data)
            self.assertEqual((first.data['data']['id'], first.data['data']['status'], first.data['data']['payment']),
                             (intent.pk, 'POSTED', None))

        accounts = type(self.boss).objects
        self.responses.reset_mock()
        with override_settings(WECHAT_RECHARGE_CREDENTIALS_FILE=''):
            assert_posted()
            for entry in (status, self.checkout):
                for error in (DatabaseError, InterfaceError):
                    with self.subTest(entry=entry.__name__, error=error.__name__):
                        with patch('wallet.wechat_recharge_views.account_for_claims', side_effect=error) as resolve:
                            unavailable = entry()
                        resolve.assert_called_once()
                        assert_denied(unavailable, 503)
                        self.assertEqual(unavailable.data['errors']['detail'].code, 'club_account_auth_unavailable')
                for changes in ({'boss_session_generation': F('boss_session_generation') + 1},
                                {'phone': '13800000402'}):
                    with self.subTest(entry=entry.__name__, change=next(iter(changes))), transaction.atomic():
                        def revoke_after_proof(*args):
                            _verify_posted_funding_lot(*args)
                            accounts.filter(pk=self.boss.pk).update(**changes)

                        with patch('wallet.wechat_recharge_views._verify_posted_funding_lot',
                                   side_effect=revoke_after_proof) as verified:
                            assert_denied(entry(), 401)
                        verified.assert_called_once()
                        for rejected in replies():
                            assert_denied(rejected, 401)
                        transaction.set_rollback(True)

            self.boss.phone = '13800000402'
            self.boss.save(update_fields=['phone'])
            for rejected in replies():
                assert_denied(rejected, 401)
            use_phone_session(self.boss)
            assert_posted()

            other = get_or_create_account_for_legacy_user(make_user())
            other.phone, other.is_phone_verified = '13800000401', True
            other.save(update_fields=['phone', 'is_phone_verified'])
            use_phone_session(other)
            for rejected, expected in zip(replies(), (404, 503), strict=True):
                assert_denied(rejected, expected)

            use_phone_session(self.boss)
            accounts.filter(pk=self.boss.pk).update(business_cycle=F('business_cycle') + 1)
            for rejected in replies():
                assert_denied(rejected, 401)
            self.boss.refresh_from_db()
            use_phone_session(self.boss)
            for rejected, expected in zip(replies(), (404, 409), strict=True):
                assert_denied(rejected, expected)
        self.responses.assert_not_called()
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 123)
        self.assertEqual(RechargeRecord.objects.count(), 1)
        self.assertEqual(list(Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.TOPUP)
                              .values_list('amount', flat=True)), [123])

    def test_owner_can_read_verified_deferred_gift_in_separate_lot(self):
        from engagement.models import PointFundingLot, RechargePackage

        RechargePackage.objects.create(amount=123, gift_amount=20)
        admin, wallet = self.recharge_operator()
        approver = make_console_user(['recharge:view', 'recharge:gift_approve'])
        actor = get_or_create_account_for_legacy_user(approver)
        approver.admin_membership.account = actor
        approver.admin_membership.save(update_fields=['account'])
        manager = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(actor)[0])
        self.accept({'prepay_id': 'wx-test-prepay'})
        with self.real_credentials():
            self.assertEqual(self.checkout().status_code, 200)
            intent = WeChatRechargeIntent.objects.get()
            status_url = f'{self.path}{intent.pk}/status/'
            paid = self.paid_payload(intent)
            self.accept(paid)
            self.assertEqual(self.client.post(status_url, HTTP_HOST='sl.esports.club').data['data']['status'],
                             'AWAITING_STAFF')
        manual = admin.post('/api/admin/wallets/recharge/', {
            'account_id': self.boss.pk, 'amount': 123, 'coin_units_per_coin': 10, 'gift_amount': 21,
            'trade_no': paid['transaction_id'], 'client_request_id': 'deferred-wechat-gift'}, format='json')
        self.assertTrue(manual.data['data']['gift_approval_pending'], manual.content)
        record = RechargeRecord.objects.get()
        decision = manager.post(f'/api/admin/recharge-records/{record.pk}/gift-decision/',
                                {'decision': 'REJECTED', 'reason': '按原档位发放'}, format='json')
        self.assertEqual(decision.status_code, 200, decision.content)
        posted = admin.post(f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/', {})
        self.assertEqual(posted.status_code, 200, posted.content)
        record.refresh_from_db()
        wallet.refresh_from_db()
        principal_lot = PointFundingLot.objects.get(source_key=f'recharge:{record.pk}')
        gift_lot = PointFundingLot.objects.get(source_key=f'wallet-adjust:{record.gift_tx_id}')
        self.assertEqual((wallet.balance, principal_lot.remaining, principal_lot.gift_remaining,
                          gift_lot.kind, gift_lot.remaining), (143, 123, None, PointFundingLot.Kind.GIFT, 20))
        with override_settings(WECHAT_RECHARGE_CREDENTIALS_FILE=''):
            self.responses.reset_mock()
            status = self.client.post(status_url, HTTP_HOST='sl.esports.club')
            checkout = self.checkout()
            self.assertEqual((status.status_code, checkout.status_code), (200, 200))
            self.assertEqual(status.data, checkout.data)
            self.assertEqual(status.data['data']['status'], 'POSTED')
            self.responses.assert_not_called()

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
