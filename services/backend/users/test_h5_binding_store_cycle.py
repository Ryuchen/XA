from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, WechatIdentity
from club_accounts.tokens import issue_account_tokens
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store


@override_settings(DEBUG=True, LEGACY_FORCE_AUTH_COMPAT=False, WECHAT_H5_APPID='wx-h5-test', WECHAT_H5_SECRET='fixture',
                   ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
                   WECHAT_H5_ALLOWED_ORIGINS=['http://sl.esports.club', 'http://xa.esports.club'])
class H5BindingStoreCycleTests(TestCase):
    databases = {'default', 'store_b'}

    def start_binding(self, store, host):
        with store_context(store):
            account = ClubAccount.objects.create_account(
                id=6100, username='same-provider', account_type='PROVIDER',
                phone='13800001111', is_phone_verified=True,
            )
            token = issue_account_tokens(account, auth_method='password_sms')[0]
        client = APIClient(HTTP_HOST=host)
        start = client.post('/api/users/h5-login/start/', {
            'audience': 'provider', 'purpose': 'bind_wechat', 'return_origin': 'http://' + host,
        }, format='json', HTTP_AUTHORIZATION='Bearer ' + token)
        self.assertEqual(start.status_code, 200, start.data)
        flow = start.data['data']
        state = parse_qs(urlsplit(flow['authorization_url']).query)['state'][0]
        return account, client, {'code': 'stub-wechat-code', 'state': state}, {
            'ticket': flow['ticket'], 'poll_token': flow['poll_token'],
        }

    def test_old_cycle_and_cross_store_callbacks_cannot_bind_same_numbered_account(self):
        first, second = resolve_store(), xinan_store()
        first_account, first_client, old_callback, first_poll = self.start_binding(first, 'sl.esports.club')
        second_account, second_client, local_callback, second_poll = self.start_binding(second, 'xa.esports.club')
        self.assertEqual((first_account.pk, first_account.phone), (second_account.pk, second_account.phone))
        with store_context(first):
            ClubAccount.objects.filter(pk=first_account.pk).update(business_cycle=first_account.business_cycle + 1)

        callback, status = '/api/users/h5-login/callback/', '/api/users/h5-login/status/'
        with patch('users.h5_login.exchange_code', return_value={'openid': 'same-stub-wechat-openid'}) as exchange:
            crossed = second_client.get(callback, old_callback)
            self.assertEqual(crossed.status_code, 400)
            exchange.assert_not_called()
            stale = first_client.get(callback, old_callback)
            self.assertIn('周期已变化'.encode(), stale.content)
            self.assertEqual(first_client.get(status, first_poll).data['data'], {'status': 'PENDING'})

            accepted = second_client.get(callback, local_callback)
            self.assertIn('微信授权已完成'.encode(), accepted.content)
            self.assertEqual(second_client.get(status, second_poll).data['data']['status'], 'CONFIRMED')
            exchange.reset_mock()
            self.assertIn('微信授权未完成'.encode(), second_client.get(callback, local_callback).content)
            exchange.assert_not_called()

        with store_context(first):
            first_account.refresh_from_db()
            self.assertFalse(first_account.is_openid_bound)
            self.assertFalse(WechatIdentity.objects.exists())
            self.assertEqual(ClubAccount.objects.filter(account_type='PROVIDER').count(), 1)
        with store_context(second):
            second_account.refresh_from_db()
            self.assertTrue(second_account.is_openid_bound)
            self.assertEqual(WechatIdentity.objects.get().account_id, second_account.pk)
            self.assertEqual(ClubAccount.objects.filter(account_type='PROVIDER').count(), 1)
