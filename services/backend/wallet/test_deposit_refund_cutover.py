from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_settlement_time, require_disposable_mysql
from orders.tests.factories import make_console_user, make_provider
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import (CashDepositTopup, DepositRefundApplication, IdempotencyKey, Transaction, Wallet,
                           WalletBookWriteGate, get_platform_wallet)
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
class DepositRefundCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def test_staff_deposit_returns_wait_for_the_book_and_recover_the_original_posting(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        left, right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))
        operators, profiles, due = {}, {}, {}
        for store, host, count in ((left, 'sl.esports.club', 2), (right, 'xa.esports.club', 1)):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                staff = make_console_user(['escort:view', 'escort:deposit_topup', 'escort:deposit_refund'])
                account = get_or_create_account_for_legacy_user(staff)
                staff.admin_membership.account = account
                staff.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(account)
                operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                operators[store.slug] = operator
                profiles[store.slug] = []
                for index in range(count):
                    user = make_provider(pk=62001 + index, deposit_mode='CASH', deposit_paid=0)
                    owner = get_or_create_account_for_legacy_user(user)
                    profile = user.escort_profile
                    profile.account = owner
                    profile.save(update_fields=['account'])
                    get_wallet(account=owner, user=user)
                    if store == left and index == 1:
                        token, _ = issue_account_tokens(owner)
                        applicant = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                    profiles[store.slug].append(profile)
                    posted = operator.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                        'amount': profile.effective_deposit_required, 'reason': '隔离测试现金押金收据',
                        'reference': f'deposit-cutover-receipt-{index}', 'client_request_id': f'deposit-cutover-paid-{index}',
                    }, format='json')
                    self.assertEqual(posted.data['code'], 0, posted.data)
                last = CashDepositTopup.objects.order_by('-created_at').first()
                due[store.slug] = last.created_at + timedelta(days=7, seconds=1)

        direct = {'amount': 9, 'coin_units_per_coin': 100, 'reason': '隔离测试退还本人押金',
                  'client_request_id': 'deposit-cutover-direct'}
        approval = {'request_id': 'deposit-cutover-approval', 'reason': '按原申请退还本人押金' + '已' * 245}
        left_profile = profiles[left.slug][0]
        left_path = f'/api/admin/escorts/{left_profile.pk}/deposit-refund/'
        with store_context(left), mysql_settlement_time(due[left.slug]):
            opened = applicant.post('/api/wallet/deposit-applications/', {
                'amount': 11, 'request_id': 'deposit-cutover-original-application',
            }, format='json')
            self.assertEqual(opened.data['code'], 0, opened.data)
            application = DepositRefundApplication.objects.get(pk=opened.data['data']['id'])
            process = f'/api/admin/deposit-applications/{application.pk}/process/'
            self.assertTrue(pause_wallet_writes('deposit-cutover-pause'))
            self.assertTrue(convert_live_wallets(pause_request_id='deposit-cutover-pause')['changed'])
            left_staff = operators[left.slug]
            blocked_direct = left_staff.post(left_path, direct, format='json')
            blocked_application = left_staff.post(process, approval, format='json')
            for blocked in (blocked_direct, blocked_application):
                self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=(direct['client_request_id'], approval['request_id'])).exists())
            self.assertFalse(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).exists())
            application.refresh_from_db()
            self.assertEqual((application.status, application.coin_units_per_coin, application.amount), ('PENDING', 10, 11))

        with store_context(right), mysql_settlement_time(due[right.slug]):
            profile = profiles[right.slug][0]
            path = f'/api/admin/escorts/{profile.pk}/deposit-refund/'
            posted = operators[right.slug].post(path, {**direct, 'amount': 1, 'coin_units_per_coin': 10}, format='json')
            self.assertEqual(posted.data['code'], 0, posted.data)
            self.assertEqual(Wallet.objects.get(account=profile.account).balance, 1)

        with store_context(left), mysql_settlement_time(due[left.slug] + timedelta(seconds=1)):
            self.assertTrue(resume_wallet_writes('deposit-cutover-pause', expected_coin_units=100))
            result = left_staff.post(left_path, direct, format='json')
            payer_wallet = Wallet.objects.get(account_id=application.account_id)
            before = (payer_wallet.balance, get_platform_wallet().balance)
            with patch('wallet.deposit_applications.save_processing_receipt', side_effect=RuntimeError('隔离回执失败')):
                with self.assertRaisesMessage(RuntimeError, '隔离回执失败'):
                    left_staff.post(process, approval, format='json')
            application.refresh_from_db()
            payer_wallet.refresh_from_db()
            self.assertEqual((application.status, application.refund_transaction_id), ('PENDING', None))
            self.assertFalse(IdempotencyKey.objects.filter(request_id=approval['request_id']).exists())
            self.assertEqual((payer_wallet.balance, get_platform_wallet().balance), before)
            processed = left_staff.post(process, approval, format='json')
            for outcome in (result, processed):
                self.assertEqual(outcome.data['code'], 0, outcome.data)
            self.assertEqual(processed.data['data']['amount'], 11)
            application.refresh_from_db()
            self.assertEqual(application.processing_request.request_id, approval['request_id'])
            for tx_id, amount in ((result.data['data']['refund_transaction_id'], 9),
                                  (application.refund_transaction_id, 110)):
                refund = Transaction.objects.get(pk=tx_id)
                debit = Transaction.objects.get(deposit_pair=refund)
                self.assertEqual((refund.amount, debit.amount, refund.coin_units_per_coin, debit.coin_units_per_coin),
                                 (amount, -amount, 100, 100))
            self.assertTrue(pause_wallet_writes('deposit-cutover-replay'))
            self.assertEqual(left_staff.post(left_path, direct, format='json').data['fundResult'], result.data)
            for changed in ({**approval, 'reason': approval['reason'][:-1] + '改'},
                            {**approval, 'request_id': 'deposit-cutover-other-approval'}):
                conflict = left_staff.post(process, changed, format='json')
                self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_CONFLICT'), conflict.data)
            self.assertFalse(IdempotencyKey.objects.filter(request_id='deposit-cutover-other-approval').exists())
            self.assertEqual(left_staff.post(process, approval, format='json').data, processed.data)
            DepositRefundApplication.objects.filter(pk=application.pk).update(resolution=approval['reason'][:-1] + '改')
            try:
                invalid = left_staff.post(process, approval, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), invalid.data)
            finally:
                DepositRefundApplication.objects.filter(pk=application.pk).update(resolution=approval['reason'])
            application_row = DepositRefundApplication.objects.filter(pk=application.pk)
            application_row.update(processing_request=None)
            try:
                missing = left_staff.post(process, approval, format='json')
                self.assertEqual((missing.status_code, missing.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), missing.data)
            finally:
                application_row.update(processing_request_id=application.processing_request_id)
            direct_pair = Transaction.objects.filter(deposit_pair_id=result.data['data']['refund_transaction_id'])
            direct_pair.update(coin_units_per_coin=10)
            try:
                invalid = left_staff.post(left_path, direct, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_REFUND_RECEIPT_REVIEW'), invalid.data)
            finally:
                direct_pair.update(coin_units_per_coin=100)
            direct_credit = Transaction.objects.get(pk=result.data['data']['refund_transaction_id'])
            direct_postings = Transaction.objects.filter(pk__in=(direct_credit.pk, direct_pair.get().pk))
            direct_postings.update(deposit_business_cycle=None)
            try:
                invalid = left_staff.post(left_path, direct, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_REFUND_RECEIPT_REVIEW'), invalid.data)
            finally:
                direct_postings.update(deposit_business_cycle=direct_credit.deposit_business_cycle)
            application_pair = Transaction.objects.get(deposit_pair_id=application.refund_transaction_id)
            application_postings = Transaction.objects.filter(pk__in=(application.refund_transaction_id, application_pair.pk))
            application_postings.update(coin_units_per_coin=10)
            try:
                self.assertEqual(left_staff.post(process, approval, format='json').data['code'], 409)
            finally:
                application_postings.update(coin_units_per_coin=100)
            self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).count(), 2)
            self.assertTrue(resume_wallet_writes('deposit-cutover-replay', expected_coin_units=100))
            application_row.update(status='PENDING')
            try:
                new_id = 'deposit-cutover-invalid-pending'
                invalid = left_staff.post(process, {**approval, 'request_id': new_id}, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), invalid.data)
                self.assertFalse(IdempotencyKey.objects.filter(request_id=new_id).exists())
                self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).count(), 2)
            finally:
                application_row.update(status='REFUNDED')
