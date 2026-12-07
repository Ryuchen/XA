from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from stores.context import resolve_store, store_context
from users import test_provider_wechat_gate as fixtures
from users.models import EscortProfile


@override_settings(DEBUG=True, PROVIDER_WECHAT_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    WECHAT_H5_APPID='wx-test', WECHAT_H5_SECRET='test-secret', ALLOWED_HOSTS=['sl.esports.club'],
    WECHAT_H5_ALLOWED_ORIGINS=['http://sl.esports.club'], WECHAT_H5_AVATAR_SYNC_ENABLED=True)
class ProviderWechatGateRosterTests(APITestCase):
    setUp = fixtures.ProviderWechatGateTests.setUp
    bind = fixtures.ProviderWechatGateTests.bind
    start_sync = fixtures.ProviderWechatGateTests.start_sync
    callback = fixtures.ProviderWechatGateTests.callback

    def test_only_verified_wechat_avatar_enables_ordering_in_customer_roster(self):
        self.bind()
        self.account.avatar_url = 'https://example.com/manual-avatar.png'
        self.account.save(update_fields=['avatar_url'])
        self.profile.status = EscortProfile.Status.AVAILABLE
        self.profile.pass_tier = 'BLACK'
        self.profile.pass_expires_at = timezone.now() + timedelta(days=1)
        self.profile.save(update_fields=['status', 'pass_tier', 'pass_expires_at'])
        with store_context(resolve_store()):
            customer = ClubAccount.objects.create_account(username='roster-customer', account_type='BOSS')
            token = issue_account_tokens(customer)[0]
        browser = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        path = f'/api/users/escorts/{self.account.pk}/'
        blocked = browser.get(path)
        self.assertEqual(blocked.status_code, 200, blocked.data)
        self.assertFalse(blocked.data['data']['can_order'])
        self.assertIn('从本人微信获取头像', blocked.data['data']['order_unavailable_reason'])

        flow = self.start_sync()
        avatar = 'https://thirdwx.qlogo.cn/mmopen/authorized/132'
        with patch('users.h5_login.exchange_code', return_value={'openid': 'authorized-wechat', 'access_token': 'fixture'}), \
                patch('users.h5_login._wechat_http_get', return_value={'openid': 'authorized-wechat', 'headimgurl': avatar}), \
                patch('users.h5_login._verify_wechat_avatar_image'):
            result = self.callback(flow)
        self.assertIn('微信授权已完成'.encode(), result.content)
        approved = browser.get(path)
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertTrue(approved.data['data']['can_order'], approved.data)
        self.assertFalse(approved.data['data']['order_unavailable_reason'])
