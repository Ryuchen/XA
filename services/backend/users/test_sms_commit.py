"""SMS transport failures must not roll back rate limits or code records."""
from unittest.mock import patch

from django.db import transaction
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from stores.models import PlatformAccount, PlatformLoginChallenge, PlatformRoleGrant
from stores.platform_auth import PlatformAuthError, start_challenge
from stores.tests_foundation import admin
from users.models import PasswordLoginChallenge
from users.password_login import PasswordSmsError, start_password_sms
from users.sms_transport import SmsUnavailable


class SmsCommitTests(TransactionTestCase):
    def assert_sms_cooldown(self, response):
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data['errorCode'], 'SMS_RATE_LIMITED')
        self.assertRegex(response.data['msg'], r'^请在 (?:[1-9]|[1-5][0-9]|60) 秒后再获取验证码$')

    @override_settings(SMS_SECRET_ID='', SMS_SECRET_KEY='', SMS_APP_ID='', SMS_TEMPLATE_ID='', SMS_SIGN_NAME='')
    def test_unconfigured_login_then_retry_reports_only_the_wait(self):
        account = ClubAccount.objects.create_account(
            username='sms-unconfigured', password='test-password', account_type='BOSS', phone='0' * 11)
        client = APIClient(HTTP_HOST='sl.esports.club')
        data = {'audience': 'boss', 'username': account.username, 'password': 'test-password'}
        with patch('urllib.request.urlopen') as outbound:
            first = client.post('/api/users/password-login/', data, format='json')
            self.assertEqual(first.status_code, 503)
            self.assertEqual(first.data['errorCode'], 'SMS_UNAVAILABLE')
            self.assert_sms_cooldown(client.post('/api/users/password-login/', data, format='json'))
        outbound.assert_not_called()
        self.assertEqual(PasswordLoginChallenge.objects.filter(account=account).count(), 1)

    @patch('users.password_login.send_verification_code')
    def test_accepted_sms_resend_reports_the_wait_on_all_three_login_entries(self, send):
        for audience in ('boss', 'provider'):
            ClubAccount.objects.create_account(username=f'sms-{audience}', password='test-password',
                                               account_type=audience.upper(), phone='0' * 11)
        admin('sms-staff')
        entries = (
            ('sl.esports.club', '/api/users/password-login/', {'audience': 'boss', 'username': 'sms-boss'}),
            ('sl.esports.club', '/api/users/password-login/', {'audience': 'provider', 'username': 'sms-provider'}),
            ('admin.esports.club', '/api/admin/auth/password-login', {'username': 'shenglang/sms-staff'}),
        )
        for host, url, fields in entries:
            with self.subTest(username=fields['username']):
                client = APIClient(HTTP_HOST=host)
                data = {**fields, 'password': 'test-password'}
                first = client.post(url, data, format='json')
                self.assertEqual(first.status_code, 200)
                self.assertTrue(first.data['data']['requiresSms'])
                resend = {**data, 'resend': True, 'smsChallenge': first.data['data']['smsChallenge']}
                self.assert_sms_cooldown(client.post(url, resend, format='json'))
        self.assertEqual(send.call_count, len(entries))

    def assert_persisted_then_fail(self, model):
        def fail(phone, code):
            self.assertFalse(transaction.get_connection().in_atomic_block)
            self.assertEqual(model.objects.count(), 1)
            raise SmsUnavailable('发送结果不明')
        return fail

    def test_store_sms_failure_keeps_committed_cooldown(self):
        account = ClubAccount.objects.create_account(username='sms-owner', password='test-password',
            account_type='BOSS', phone='13800001111')
        with patch('users.password_login.send_verification_code', side_effect=self.assert_persisted_then_fail(PasswordLoginChallenge)) as send:
            with self.assertRaises(SmsUnavailable):
                start_password_sms(account, 'boss')
            self.assertTrue(PasswordLoginChallenge.objects.get(account=account).sms_hash)
            with self.assertRaises(PasswordSmsError) as result:
                start_password_sms(account, 'boss')
            self.assertEqual(result.exception.error_code, 'SMS_RATE_LIMITED')
            self.assertEqual(send.call_count, 1)

    def test_platform_sms_failure_keeps_committed_cooldown(self):
        account = PlatformAccount(username='sms-platform', phone='13800002222')
        account.set_password('test-password')
        account.save()
        PlatformRoleGrant.objects.create(account=account, role='SUPER_ADMIN')
        with patch('stores.platform_auth.send_verification_code', side_effect=self.assert_persisted_then_fail(PlatformLoginChallenge)) as send:
            with self.assertRaises(SmsUnavailable):
                start_challenge(account)
            self.assertTrue(PlatformLoginChallenge.objects.get(account=account).code_hash)
            with self.assertRaises(PlatformAuthError) as result:
                start_challenge(account)
            self.assertEqual(result.exception.code, 'SMS_RATE_LIMITED')
            self.assertEqual(send.call_count, 1)

    def test_stale_password_check_cannot_issue_a_challenge(self):
        account = ClubAccount.objects.create_account(username='sms-stale', password='old-password',
            account_type='BOSS', phone='13800001111')
        changed = ClubAccount.objects.get(pk=account.pk)
        changed.set_password('new-password')
        changed.save(update_fields=['password'])
        with patch('users.password_login.send_verification_code') as send:
            with self.assertRaises(PasswordSmsError) as result:
                start_password_sms(account, 'boss')
            self.assertEqual(result.exception.error_code, 'ACCOUNT_CHANGED')
            self.assertFalse(PasswordLoginChallenge.objects.exists())
            send.assert_not_called()
