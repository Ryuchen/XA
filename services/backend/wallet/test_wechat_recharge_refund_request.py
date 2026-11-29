import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.models import WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from integrations.wechatpay_gateway import TransportResponse
from integrations.wechatpay_payment_evidence import query_payment_evidence
from orders.tests.factories import make_user
from stores.closure import NOTICE_POLICY_VERSION
from stores.closure_obligations import closure_obligation_readiness
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, PlatformRoleGrant, StoreClosureNotice
from stores.platform_auth import issue_tokens

from .models import RechargeRecord, Transaction
from .wechat_recharge import prepare_recharge
from .wechat_recharge_posting import record_authenticated_refund, register_verified_receipt
from .wechat_recharge_models import WeChatRechargeExternalRefund, WeChatRechargeRefundRequest


class RechargeRefundFixture:
    submission = {'action': 'SUBMIT', 'client_request_id': 'closure-refund-request-01', 'reason': '闭店原路退回'}
    closes_store = True

    def setUp(self):
        from integrations.test_wechatpay_payment_evidence import PaymentEvidenceTest

        self.store = resolve_store()
        self.enterContext(store_context(self.store))
        boss = get_or_create_account_for_legacy_user(make_user())
        WechatIdentity.objects.create(account=boss, channel='OFFICIAL_H5', appid='wx-closure-test', openid='buyer')
        self.intent = prepare_recharge(boss, appid='wx-closure-test', mchid='1234567890', amount_fen=123,
                                      client_request_id='closure-original-payment')
        now = timezone.now()
        self.finance = PlatformAccount.objects.create(username='closure-refund-request-finance',
            phone='13800009885', is_phone_verified=True)
        self.grant = PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=self.store.slug)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_tokens(self.finance, 'SMS', self.finance.phone)[0])
        self.notice = StoreClosureNotice(store=self.store, applicant=self.finance, reason_category='OPERATOR_REQUEST',
            reason='隔离退款申请', started_at=now, notice_policy_version=NOTICE_POLICY_VERSION, notice_days=30,
            earliest_settlement_at=now + timedelta(days=30), client_request_id='start-closure-refund-request',
            request_fingerprint='a' * 64, clock_source='ISOLATED', clock_identity='ISOLATED')
        if self.closes_store:
            self.notice.save()
        PaymentEvidenceTest.setUpClass()
        self.channel = PaymentEvidenceTest()
        self.channel.setUp()
        self.channel.protocol.app_id, self.channel.protocol.merchant_id = self.intent.appid, self.intent.mchid
        self.paid = {**self.channel.payload(), 'out_trade_no': self.intent.merchant_order_no,
            'appid': self.intent.appid, 'mchid': self.intent.mchid, 'payer': {'openid': 'buyer'},
            'success_time': timezone.now().isoformat(), 'promotion_detail': [],
            'amount': {'total': 123, 'payer_total': 123, 'currency': 'CNY', 'payer_currency': 'CNY'}}
        self.channel.set_response(self.paid)
        self.receipt = register_verified_receipt(query_payment_evidence(self.channel.gateway,
            intent_appid=self.intent.appid, intent_mchid=self.intent.mchid, out_trade_no=self.intent.merchant_order_no))
        self.url = f'/api/admin/platform/wechat-recharge-refunds/{self.store.slug}/{self.receipt.pk}'

    def response(self, payload, code=200):
        body = json.dumps(payload).encode()
        return TransportResponse(code, self.channel.sign(body), body)

    def refund_payload(self, refund_no, *, status='SUCCESS', channel='ORIGINAL'):
        result = {'out_trade_no': self.intent.merchant_order_no, 'transaction_id': self.receipt.transaction_id,
            'out_refund_no': refund_no, 'refund_id': 'wechat-closure-final-refund', 'status': status, 'channel': channel,
            'amount': {'total': 123, 'refund': 123, 'payer_total': 123, 'payer_refund': 123, 'settlement_total': 123,
                       'settlement_refund': 123, 'discount_refund': 0, 'currency': 'CNY'}}
        if status == 'SUCCESS':
            result['success_time'] = timezone.now().isoformat()
        return result

    def post(self, payload=None):
        return self.client.post(self.url, payload if payload is not None else self.submission,
                                format='json', HTTP_HOST='admin.esports.club')

    def merchant(self):
        return patch('wallet.wechat_recharge_gateway.load_merchant',
            return_value=(self.channel.protocol, False, 'https://sl.esports.club/api/wallet/wechat-recharges/notify/'))

    def observe_operating_refund(self):
        self.channel.set_response({**self.paid, 'trade_state': 'REFUND'})
        record_authenticated_refund(self.intent.pk, self.channel.gateway.query_order(self.intent.merchant_order_no))


@override_settings(ALLOWED_HOSTS=['*'], PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False)
class OperatingRechargeRefundTest(RechargeRefundFixture, APITestCase):
    closes_store = False

    def test_unknown_refund_number_cannot_inherit_concurrent_full_reconciliation(self):
        self.observe_operating_refund()
        known = 'operating-confirmed-original'
        unknown = 'operating-unconfirmed-other'
        confirmed = self.response(self.refund_payload(known))

        def send(method, path, *args, **kwargs):
            if path.endswith('/' + known):
                return confirmed
            verified = self.post({'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': known})
            self.assertEqual(verified.status_code, 200, verified.content)
            raise TimeoutError

        with self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=send):
            result = self.post({'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': unknown})
        self.assertEqual(result.status_code, 409, result.content)
        self.assertEqual(list(WeChatRechargeExternalRefund.objects.values_list('merchant_refund_no', flat=True)), [known])

    def test_operating_external_refunds_reconcile_each_cash_return_and_close_only_at_full_total(self):
        self.observe_operating_refund()
        buyer = APIClient(HTTP_HOST='sl.esports.club',
                          HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.intent.buyer)[0])
        status_url = f'/api/wallet/wechat-recharges/{self.intent.pk}/status/'
        first = self.refund_payload('operating-partial-a')
        first['amount'].update(refund=50, payer_refund=50, settlement_refund=50)
        second = self.refund_payload('operating-partial-b')
        second['refund_id'] = 'wechat-operating-partial-b'
        second['amount'].update(refund=73, payer_refund=73, settlement_refund=73)

        def lookup(payload):
            return {'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': payload['out_refund_no']}

        with self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send') as send:
            list_url = self.url.rsplit('/', 1)[0]
            self.assertEqual(self.client.get(list_url, HTTP_HOST='admin.esports.club').data['data']['results'], [])
            listing = self.client.get(list_url, {'scope': 'OPERATING'}, HTTP_HOST='admin.esports.club')
            self.assertEqual(listing.status_code, 200, listing.content)
            self.assertEqual([row['receipt_id'] for row in listing.data['data']['results']], [self.receipt.pk])
            self.assertEqual(self.post().status_code, 409)
            send.assert_not_called()
            send.return_value = self.response(first)
            partial = self.post(lookup(first))
            self.assertEqual(partial.status_code, 202, partial.content)
            self.assertIs(partial.data['data']['can_submit'], False)
            self.assertEqual((partial.data['data']['refunded_fen'], partial.data['data']['remaining_fen']), (50, 73))
            self.assertEqual(buyer.post(status_url).data['data']['status'], 'PENDING')
            self.assertEqual(self.post(lookup(first)).json(), partial.json())
            send.assert_called_once()
            send.return_value = self.response({**second, 'channel': 'BALANCE'})
            self.assertEqual(self.post(lookup(second)).status_code, 409)
            too_much = {**second, 'amount': {**second['amount'], 'refund': 74, 'payer_refund': 74, 'settlement_refund': 74}}
            send.return_value = self.response(too_much)
            self.assertEqual(self.post(lookup(second)).status_code, 409)
            send.return_value = self.response(second)
            full = self.post(lookup(second))
            self.assertEqual(full.status_code, 200, full.content)
            self.assertEqual((full.data['data']['status'], full.data['data']['refunded_fen'], full.data['data']['remaining_fen']),
                             ('SUCCESS', 123, 0))
            self.assertEqual(buyer.post(status_url).data['data']['status'], 'REFUNDED')
            send.reset_mock()
            self.assertEqual(self.post(lookup(second)).json(), full.json())
            self.assertEqual(self.post(lookup(first)).data['data']['refunded_fen'], 123)
            send.assert_not_called()
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        self.notice.started_at = timezone.now()
        self.notice.earliest_settlement_at = self.notice.started_at + timedelta(days=30)
        self.notice.save(force_insert=True)
        self.assertEqual(self.client.get(self.url, HTTP_HOST='admin.esports.club').data['data']['refunded_fen'], 123)
        self.assertNotIn('WECHAT_RECHARGE_PENDING',
                         {row['code'] for row in closure_obligation_readiness(self.store)['blockers']})
        WeChatRechargeExternalRefund.objects.filter(merchant_refund_no=first['out_refund_no']).update(
            evidence_signature='invalid')
        self.assertEqual(self.client.get(self.url, HTTP_HOST='admin.esports.club').status_code, 409)
        self.assertEqual(buyer.post(status_url).status_code, 409)
        self.assertIn('WECHAT_RECHARGE_PENDING',
                      {row['code'] for row in closure_obligation_readiness(self.store)['blockers']})


@skipUnless(connection.vendor == 'mysql', 'Requires disposable MySQL row locks')
@override_settings(ALLOWED_HOSTS=['*'], PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False)
class OperatingRechargeRefundMySQLTest(RechargeRefundFixture, APITransactionTestCase):
    closes_store = False

    def test_concurrent_verified_refunds_cannot_exceed_the_original_cash(self):
        require_disposable_mysql(connection)
        self.observe_operating_refund()
        token = issue_tokens(self.finance, 'SMS', self.finance.phone)[0]
        signed = {}
        for number in ('operating-race-a', 'operating-race-b'):
            payload = self.refund_payload(number)
            payload['refund_id'] = f'wx-{number}'
            payload['amount'].update(refund=74, payer_refund=74, settlement_refund=74)
            signed[number] = self.response(payload)
        channel_barrier = Barrier(2, timeout=8)

        def send(method, path, *args, **kwargs):
            channel_barrier.wait()
            return signed[path.rsplit('/', 1)[-1]]

        def post(number):
            close_old_connections()
            try:
                client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                return client.post(self.url, {'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': number}, format='json')
            finally:
                close_old_connections()

        with self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=send):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(post, signed))
        self.assertCountEqual([r.status_code for r in results], [202, 409], [r.content for r in results])
        self.assertEqual(list(WeChatRechargeExternalRefund.objects.values_list('amount_fen', flat=True)), [74])
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())


@override_settings(ALLOWED_HOSTS=['*'], PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False)
class ClosureRechargeRefundRequestTest(RechargeRefundFixture, APITestCase):
    def test_finance_finds_original_receipt_during_closure_notice_without_calling_wechat(self):
        listing = self.url.rsplit('/', 1)[0]
        with patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send') as send:
            response = self.client.get(listing, HTTP_HOST='admin.esports.club')
            operating = self.client.get(listing, {'scope': 'OPERATING'}, HTTP_HOST='admin.esports.club')
        self.assertEqual(operating.data['data']['results'], [])
        self.assertEqual(response.status_code, 200, response.content)
        page = response.data['data']
        self.assertEqual(page['total'], 1)
        self.assertEqual([(row['receipt_id'], row['intent_id'], row['amount_fen'], row['status']) for row in page['results']],
                         [(self.receipt.pk, self.intent.pk, 123, 'READY')])
        denied = self.client.get(listing.replace(f'/{self.store.slug}', '/xinan'), HTTP_HOST='admin.esports.club')
        self.assertEqual(denied.status_code, 404)
        send.assert_not_called()

    def test_finance_revoked_during_list_read_cannot_receive_snapshot(self):
        from stores.platform_wechat_recharge_refunds import _list_original_receipts

        def revoke(store, page, scope):
            result = _list_original_receipts(store, page, scope)
            self.grant.is_active = False
            self.grant.save(update_fields=['is_active'])
            return result

        with patch('stores.platform_wechat_recharge_refunds._list_original_receipts', side_effect=revoke):
            response = self.client.get(self.url.rsplit('/', 1)[0], HTTP_HOST='admin.esports.club')
        self.assertIn(response.status_code, (401, 403), response.content)
        self.assertNotIn('results', response.data)

    def test_finance_can_resume_reserved_original_without_reentering_key_or_reason(self):
        from .wechat_recharge_refund_requests import reserve_refund

        original = reserve_refund(self.receipt.pk, key=self.submission['client_request_id'],
                                  reason=self.submission['reason'], authorize=lambda _permission: self.finance)
        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send',
                side_effect=[self.response(self.paid), TimeoutError]) as send):
            self.assertEqual(self.post({'action': 'RESUME', 'merchant_refund_no': 'mismatched-original'}).status_code, 409)
            send.assert_not_called()
            response = self.post({'action': 'RESUME', 'merchant_refund_no': original.merchant_refund_no})
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.data['data']['merchant_refund_no'], original.merchant_refund_no)
        self.assertEqual(WeChatRechargeRefundRequest.objects.get().pk, original.pk)
        body = json.loads(send.call_args.args[3])
        self.assertEqual((body['out_refund_no'], body['reason'], body['amount']['refund']),
                         (original.merchant_refund_no, self.submission['reason'], 123))

    def test_lost_submission_queries_original_refund_number_then_closes_once(self):
        requests = []

        def channel(method, path, headers, body, **kwargs):
            requests.append((method, path, body))
            if method == 'POST':
                raise TimeoutError
            if '/transactions/' in path:
                return self.response(self.paid)
            number = json.loads(requests[1][2])['out_refund_no']
            self.assertTrue(path.endswith('/' + number))
            return self.response(self.refund_payload(number))

        with (self.merchant(),
              patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel)):
            first = self.post()
            self.assertEqual(first.status_code, 202, first.content)
            number = first.json()['data']['merchant_refund_no']
            self.assertEqual(json.loads(requests[1][2])['out_refund_no'], number)
            self.assertEqual(json.loads(requests[1][2])['amount'], {'refund': 123, 'total': 123, 'currency': 'CNY'})
            self.assertFalse(hasattr(self.receipt, 'closure_refund'))
            other = self.post({**self.submission, 'client_request_id': 'different-client-request'})
            self.assertEqual(other.status_code, 409, other.content)
            confirmed = self.post({'action': 'RECONCILE'})
            self.assertEqual(confirmed.status_code, 200, confirmed.content)
            self.assertEqual((confirmed.json()['data']['status'], confirmed.json()['data']['merchant_refund_no']),
                             ('SUCCESS', number))
            self.assertEqual(self.post().status_code, 200)
        self.assertEqual([method for method, _, _ in requests], ['GET', 'POST', 'GET'])
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        self.assertNotIn('WECHAT_RECHARGE_PENDING',
                         {row['code'] for row in closure_obligation_readiness(self.store)['blockers']})

    def test_only_signed_closed_query_allows_a_new_refund_number(self):
        sent = []
        answer = 'PROCESSING'
        trade_status = 'SUCCESS'

        def channel(method, path, headers, body, **kwargs):
            if '/transactions/' in path:
                return self.response({**self.paid, 'trade_state': trade_status})
            if method == 'POST':
                number = json.loads(body)['out_refund_no']
                sent.append(number)
                return self.response(self.refund_payload(number))
            return self.response(self.refund_payload(path.rsplit('/', 1)[-1], status=answer))

        replacement = {**self.submission, 'client_request_id': 'closure-refund-replacement'}
        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel)):
            accepted = self.post()
            self.assertEqual(accepted.status_code, 202, accepted.content)
            self.assertEqual(accepted.json()['data']['status'], 'PENDING')
            self.assertEqual(self.post({'action': 'RECONCILE'}).json()['data']['status'], 'PROCESSING')
            self.assertEqual(self.post(replacement).status_code, 409)
            answer = 'CLOSED'
            self.assertEqual(self.post({'action': 'RECONCILE'}).json()['data']['status'], 'CLOSED')
            self.assertEqual(self.post({**replacement, 'previous_merchant_refund_no': None}).status_code, 409)
            self.assertEqual(WeChatRechargeRefundRequest.objects.count(), 1)
            replacement['previous_merchant_refund_no'] = sent[0]
            trade_status = 'NOTPAY'
            self.assertEqual(self.post(replacement).status_code, 202)
            answer = 'SUCCESS'
            stale = self.post({'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': sent[0]})
            self.assertEqual(stale.status_code, 409, stale.content)
            trade_status = 'REFUND'
            retry = self.post(replacement)
            self.assertEqual(retry.status_code, 202, retry.content)
            mismatched_replay = self.post({**replacement, 'previous_merchant_refund_no': None})
            self.assertEqual(mismatched_replay.status_code, 409)
            answer = 'SUCCESS'
            self.assertEqual(self.post({'action': 'RECONCILE'}).json()['data']['status'], 'SUCCESS')
            old = self.post().json()['data']
            self.assertEqual((old['status'], old['merchant_refund_no']), ('CLOSED', sent[0]))
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(*sent)
        self.assertEqual(WeChatRechargeRefundRequest.objects.count(), 2)
        self.assertEqual(type(self.receipt).objects.get(pk=self.receipt.pk).closure_refund.merchant_refund_no, sent[1])

    def test_absent_refund_then_repeat_submits_same_number_and_original_body(self):
        sent = []

        def channel(method, path, headers, body, **kwargs):
            if '/transactions/' in path:
                return self.response(self.paid)
            if method == 'GET':
                return self.response({'code': 'RESOURCE_NOT_EXISTS'}, 404)
            sent.append(json.loads(body))
            raise TimeoutError

        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel)):
            self.assertEqual(self.post().status_code, 202)
            self.assertEqual(self.post().status_code, 202)
            self.assertEqual(len(sent), 1)
            WeChatRechargeRefundRequest.objects.update(last_send_at=timezone.now() - timedelta(minutes=1))
            self.assertEqual(self.post().status_code, 202)
        self.assertEqual(len(sent), 2)
        self.assertEqual(*sent)
        self.assertEqual(WeChatRechargeRefundRequest.objects.count(), 1)

    def test_revocation_during_payment_query_prevents_outbound_refund(self):
        def channel(method, path, *args, **kwargs):
            self.assertEqual(method, 'GET')
            self.assertIn('/transactions/', path)
            self.grant.is_active = False
            self.grant.save(update_fields=['is_active'])
            return self.response(self.paid)

        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel) as send):
            denied = self.post()
        self.assertIn(denied.status_code, (401, 403), denied.content)
        send.assert_called_once()
        self.assertIsNone(WeChatRechargeRefundRequest.objects.get().last_send_at)

    def test_can_register_external_refund_when_reserved_request_never_sent(self):
        calls = []

        def channel(method, path, *args, **kwargs):
            calls.append((method, path))
            if '/transactions/' in path:
                return self.response({**self.paid, 'trade_state': 'REFUND'})
            return self.response(self.refund_payload('external-merchant-refund'))

        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel)):
            self.assertEqual(self.post().status_code, 202)
            self.assertIsNone(WeChatRechargeRefundRequest.objects.get().last_send_at)
            registered = self.post({'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': 'external-merchant-refund'})
        self.assertEqual(registered.status_code, 200, registered.content)
        self.assertEqual((registered.json()['data']['status'], registered.json()['data']['merchant_refund_no']),
                         ('SUCCESS', 'external-merchant-refund'))
        self.assertEqual([method for method, _ in calls], ['GET', 'GET'])

    def test_malformed_reason_or_wrong_store_is_rejected_before_reservation(self):
        with patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send') as send:
            self.assertEqual(self.post({**self.submission, 'reason': '闭店\n原路退回'}).status_code, 409)
            denied = self.client.post(self.url.replace(f'/{self.store.slug}/', '/xinan/'),
                self.submission, format='json', HTTP_HOST='admin.esports.club')
            self.assertEqual(denied.status_code, 404, denied.content)
        send.assert_not_called()
        self.assertFalse(WeChatRechargeRefundRequest.objects.exists())

    def test_external_verification_cannot_replace_local_channel_identity(self):
        observed_status = 'PROCESSING'

        def channel(method, path, headers, body, **kwargs):
            if '/transactions/' in path:
                return self.response(self.paid)
            if method == 'POST':
                return self.response(self.refund_payload(json.loads(body)['out_refund_no']))
            payload = self.refund_payload(path.rsplit('/', 1)[-1], status=observed_status)
            if observed_status == 'SUCCESS':
                payload['refund_id'] = 'different-provider-refund'
            return self.response(payload)

        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel)):
            number = self.post().json()['data']['merchant_refund_no']
            self.assertEqual(self.post({'action': 'RECONCILE'}).json()['data']['status'], 'PROCESSING')
            observed_status = 'SUCCESS'
            checked = self.post({'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': number})
        self.assertEqual(checked.status_code, 409, checked.content)
        self.assertFalse(hasattr(self.receipt, 'closure_refund'))

    def test_verified_external_pending_blocks_new_submission_and_is_queryable(self):
        state = 'PROCESSING'
        number = 'external-processing-refund'

        def channel(method, path, headers, body, **kwargs):
            self.assertEqual(method, 'GET')
            self.assertTrue(path.endswith('/' + number))
            return self.response(self.refund_payload(number, status=state))

        with (self.merchant(), patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send', side_effect=channel) as send):
            pending = self.post({'action': 'VERIFY_EXTERNAL', 'merchant_refund_no': number})
            self.assertEqual(pending.json()['data']['status'], 'PROCESSING')
            self.assertEqual(self.post().status_code, 409)
            self.assertEqual(send.call_count, 1)
            state = 'SUCCESS'
            self.assertEqual(self.post({'action': 'RECONCILE'}).json()['data']['status'], 'SUCCESS')
        self.assertEqual(WeChatRechargeRefundRequest.objects.get().merchant_refund_no, number)
