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


@skipUnless(connection.vendor == 'mysql', 'Requires disposable MySQL row locks')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class RechargeReceiptMySQLTest(TransactionTestCase):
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
