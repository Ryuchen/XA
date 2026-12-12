"""Exercise one real store recharge race on disposable MySQL."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from unittest import skipUnless

from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from engagement.models import RechargePackage
from engagement.recharge_pricing import lock_recharge_packages
from orders.tests.factories import make_console_user, make_user
from stores.db import transaction
from wallet.models import RechargeRecord, Transaction, Wallet
from wallet.services import get_wallet


@skipUnless(connection.vendor == 'mysql', 'Requires disposable MySQL row locks')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class RechargeReceiptMySQLTest(TransactionTestCase):
    def test_observed_refund_blocks_both_credits_waiting_for_the_store_lock(self):
        from django.utils import timezone
        from club_accounts.models import WechatIdentity
        from integrations.test_wechatpay_payment_evidence import PaymentEvidenceTest
        from integrations.wechatpay_payment_evidence import payment_from_authenticated_query
        from stores.context import resolve_store, store_context
        from wallet.wechat_recharge import prepare_recharge
        from wallet.wechat_recharge_posting import record_authenticated_refund, register_verified_receipt

        require_disposable_mysql(connection)
        self.enterContext(store_context(resolve_store()))
        buyer = make_user()
        boss = get_or_create_account_for_legacy_user(buyer)
        get_wallet(user=buyer, account=boss)
        employee = make_console_user(['wallet:recharge'])
        staff = get_or_create_account_for_legacy_user(employee)
        employee.admin_membership.account = staff
        employee.admin_membership.save(update_fields=['account'])
        token = issue_account_tokens(staff)[0]
        PaymentEvidenceTest.setUpClass()
        channel = PaymentEvidenceTest()
        channel.setUp()
        WechatIdentity.objects.create(account=boss, channel='OFFICIAL_H5', appid=channel.protocol.app_id, openid='buyer')
        intent = prepare_recharge(boss, appid=channel.protocol.app_id, mchid=channel.protocol.merchant_id,
                                  amount_fen=123, client_request_id='isolated-wechat-race')
        payload = {**channel.payload(), 'out_trade_no': intent.merchant_order_no,
                   'success_time': timezone.now().isoformat(), 'payer': {'openid': intent.openid},
                   'promotion_detail': [], 'amount': {'total': 123, 'payer_total': 123, 'currency': 'CNY',
                                                       'payer_currency': 'CNY'}}
        channel.set_response(payload)
        register_verified_receipt(payment_from_authenticated_query(channel.gateway.query_order(intent.merchant_order_no)))
        channel.set_response({**payload, 'trade_state': 'REFUND'})
        observed = channel.gateway.query_order(intent.merchant_order_no)

        def post(path, data):
            close_old_connections()
            try:
                client = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                return client.post(path, data, format='json')
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic():
                lock_recharge_packages()
                online = pool.submit(post, f'/api/admin/wallets/wechat-recharge-receipts/{intent.pk}/post/', {})
                manual = pool.submit(post, '/api/admin/wallets/recharge/', {
                    'account_id': str(boss.pk), 'amount': 123, 'trade_no': payload['transaction_id'],
                    'client_request_id': 'isolated-manual-after-refund',
                })
                deadline = monotonic() + 8
                while monotonic() < deadline and not (online.done() or manual.done()):
                    if len(mysql_locking_sessions(connection, 'wallet_systemconfig')) == 2:
                        break
                    sleep(0.05)
                else:
                    self.fail('Both credit paths must wait on the store recharge lock')
                record_authenticated_refund(intent.pk, observed)
            for attempt in (online, manual):
                result = attempt.result(timeout=15)
                self.assertEqual(result.status_code, 409, result.content)
        self.assertFalse(RechargeRecord.objects.exists())
        self.assertFalse(Transaction.objects.exists())
        self.assertEqual(Wallet.objects.get(account=boss).balance, 0)

    def test_two_staff_recover_one_recharge_with_distinct_request_ids(self):
        require_disposable_mysql(connection)
        boss = get_or_create_account_for_legacy_user(make_user())
        RechargePackage.objects.create(amount=10000, gift_amount=2000, active=True)
        tokens = []
        for _ in range(2):
            user = make_console_user(['wallet:recharge'])
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            tokens.append(issue_account_tokens(account)[0])
        path = '/api/admin/wallets/recharge/'
        payload = {'account_id': boss.pk, 'amount': 10000, 'gift_amount': 2000, 'trade_no': 'shared-bank-receipt'}

        def post(index):
            close_old_connections()
            try:
                client = APIClient(HTTP_AUTHORIZATION='Bearer ' + tokens[index])
                result = client.post(path, {**payload, 'client_request_id': f'recharge-race-{index}'}, format='json')
                return result.status_code, result.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic():
                lock_recharge_packages()
                attempts = [pool.submit(post, index) for index in range(2)]
                deadline = monotonic() + 8
                while monotonic() < deadline and not any(attempt.done() for attempt in attempts):
                    if len(mysql_locking_sessions(connection, 'wallet_systemconfig')) == 2:
                        break
                    sleep(0.05)
                else:
                    self.fail('Both recharge requests must wait on the store recharge lock')
            results = [attempt.result(timeout=15) for attempt in attempts]

        for status, data in results:
            self.assertEqual((status, data['code']), (200, 0), data)
        receipts = [data['data'] for _, data in results]
        self.assertEqual(sum(result.get('replayed', False) for result in receipts), 1)
        self.assertEqual(receipts[0]['record'], receipts[1]['record'])
        self.assertEqual(RechargeRecord.objects.get().trade_no, payload['trade_no'])
        wallet = Wallet.objects.get(account=boss)
        self.assertEqual((wallet.balance, wallet.total_recharge, wallet.total_gift), (12000, 10000, 2000))
        self.assertEqual(list(Transaction.objects.filter(wallet=wallet).order_by('pk').values_list('tx_type', 'amount')),
                         [('TOPUP', 10000), ('GIFT', 2000)])
