"""The same manual recharge receipt may be posted once per store."""
from tempfile import TemporaryDirectory

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_user
from orders.tests.test_release_flow import screenshot
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from wallet.models import RechargeRecord, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class ManualRechargeStoresTest(TestCase):
    databases = {'default', 'store_b'}

    def test_receipt_replays_within_store_but_is_independent_between_stores(self):
        media = self.enterContext(TemporaryDirectory(prefix='xa-manual-recharge-'))
        self.enterContext(override_settings(MEDIA_ROOT=media))
        stores = (resolve_store(), xinan_store())
        buyers = []

        def staff_client():
            staff = make_console_user(['wallet:recharge'])
            account = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = account
            staff.admin_membership.save(update_fields=['account'])
            return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

        for store, amount in zip(stores, (12000, 24000)):
            with self.subTest(store=store.slug), store_context(store):
                buyer = get_or_create_account_for_legacy_user(make_user())
                buyers.append(buyer.pk)
                first, second = staff_client(), staff_client()

                def post(client, key, value=amount, receipt='SAMPLE-RECEIPT'):
                    return client.post('/api/admin/wallets/recharge/', {
                        'account_id': buyer.pk, 'amount': value, 'trade_no': receipt,
                        'client_request_id': key, 'proof_image': screenshot(),
                    }, format='multipart')

                credited = post(first, 'first-recharge')
                self.assertEqual((credited.status_code, credited.data['code']), (200, 0), credited.data)
                replay = post(second, 'second-recharge', receipt=' sample-receipt ')
                self.assertEqual((replay.status_code, replay.data['code']), (200, 0), replay.data)
                self.assertTrue(replay.data['data']['replayed'])
                self.assertEqual(replay.data['data']['record'], credited.data['data']['record'])
                self.assertEqual(post(second, 'conflicting-recharge', value=amount + 1).status_code, 409)

        for store, buyer_id, amount in zip(stores, buyers, (12000, 24000)):
            with self.subTest(store=store.slug), store_context(store):
                wallet = Wallet.objects.get(account_id=buyer_id)
                self.assertEqual((wallet.balance, wallet.total_recharge), (amount, amount))
                self.assertEqual(RechargeRecord.objects.count(), 1)
                self.assertEqual(list(Transaction.objects.filter(wallet=wallet)
                                      .values_list('tx_type', 'amount')), [('TOPUP', amount)])
