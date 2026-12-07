from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import RetirementAudit
from orders.tests.factories import make_console_user
from site_messages.models import Message
from stores.context import resolve_store, store_context


@override_settings(ALLOWED_HOSTS=['sl.esports.club', 'admin.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
class BossReentryMessageHistoryTests(TestCase):
    def test_staff_retirement_and_new_login_preserve_but_label_old_received_messages(self):
        store = resolve_store()
        password = 'Synthetic-Password-2026'
        with store_context(store):
            account = ClubAccount.objects.create_account(
                username='reentry-message-boss', password=password, account_type='BOSS',
                phone='13800001111', is_phone_verified=True,
            )
            previous_cycle = account.business_cycle
            old_access, old_refresh = issue_account_tokens(account)
            reviewer_user = make_console_user(['user:view', 'user:retire'])
            reviewer = get_or_create_account_for_legacy_user(reviewer_user)
            reviewer_user.admin_membership.account = reviewer
            reviewer_user.admin_membership.save(update_fields=['account'])
            reviewer_token = issue_account_tokens(reviewer)[0]
            old_message = Message.objects.create(recipient_account=account, recipient_business_cycle=previous_cycle,
                                                 title='原周期已收到的合成消息')
            unknown_message = Message.objects.create(recipient_account=account, title='未记录来源周期的合成消息')

        browser = APIClient(HTTP_HOST='sl.esports.club')
        older = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + old_access)
        admin = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + reviewer_token)
        self.assertEqual(older.get(f'/api/messages/{old_message.pk}/').data['data']['cycle_relation'], 'CURRENT')
        manage = f'/api/admin/users/{account.pk}/'
        preview = admin.get(manage + 'retire-preview/')
        self.assertTrue(preview.data['data']['can_retire'], preview.data)
        retired = admin.post(manage + 'retire/', {
            'confirm': True, 'reason': '隔离测试退店', 'confirmation_token': preview.data['data']['confirmation_token'],
        }, format='json')
        self.assertEqual(retired.data['data']['business_cycle'], previous_cycle + 1)

        credentials = {'audience': 'boss', 'username': account.username, 'password': password}
        sent = []
        login_url = '/api/users/password-login/'
        with patch('users.password_login.send_verification_code', side_effect=lambda phone, code: sent.append(code)):
            started = browser.post(login_url, credentials, format='json')
            self.assertEqual(started.status_code, 200, started.data)
            logged = browser.post(login_url, {**credentials, 'smsChallenge': started.data['data']['smsChallenge'],
                                               'smsCode': sent[-1]}, format='json')
        self.assertEqual(logged.status_code, 200, logged.data)
        self.assertEqual(int(logged.data['data']['userInfo']['id']), account.pk)
        fresh = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + logged.data['data']['token'])
        self.assertEqual(older.get('/api/messages/').status_code, 401)
        self.assertEqual(browser.post('/api/users/refresh/', {'refresh': old_refresh}, format='json').status_code, 401)

        result = fresh.get('/api/messages/')
        self.assertEqual(result.status_code, 200, result.data)
        labels = {row['id']: row['cycle_relation'] for row in result.data['data']['messages']}
        self.assertEqual(labels, {old_message.pk: 'PREVIOUS', unknown_message.pk: 'UNKNOWN'})
        with store_context(store):
            account.refresh_from_db()
            self.assertTrue(account.license_membership_active)
            self.assertEqual(account.business_cycle, previous_cycle + 1)
            self.assertEqual(RetirementAudit.objects.filter(account=account, business_cycle=previous_cycle).count(), 1)
