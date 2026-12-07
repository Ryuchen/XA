from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from users import test_closure_h5_rejoin as fixtures


@override_settings(DEBUG=True, LEGACY_FORCE_AUTH_COMPAT=False, WECHAT_H5_APPID='wx-h5-closure-test',
    WECHAT_H5_SECRET='fixture', ALLOWED_HOSTS=['sl.esports.club', 'admin.esports.club'],
    WECHAT_H5_ALLOWED_ORIGINS=['http://sl.esports.club'])
class BossReentryH5ProfileTests(TestCase):
    start = fixtures.ClosureH5AndProviderRejoinTests.start
    callback = fixtures.ClosureH5AndProviderRejoinTests.callback
    status = fixtures.ClosureH5AndProviderRejoinTests.status
    assert_callback_success = fixtures.ClosureH5AndProviderRejoinTests.assert_callback_success
    existing_boss = fixtures.ClosureH5AndProviderRejoinTests.existing_boss

    def test_confirmed_h5_poll_cannot_issue_credentials_after_retirement_or_fresh_login(self):
        store = resolve_store()
        openid = 'synthetic-boss-h5'
        buyer = self.existing_boss(store, 'boss-h5-reentry-profile', openid=openid)
        browser = APIClient(HTTP_HOST='sl.esports.club')
        with store_context(store):
            user = make_console_user(['user:view', 'user:retire'])
            operator = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = operator
            user.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST='admin.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(operator)[0])
        with patch('users.h5_login.exchange_code', return_value={'openid': openid}):
            old_flow = self.start(browser)
            self.assert_callback_success(self.callback(browser, old_flow))
            self.assertEqual(self.status(browser, old_flow).data['data']['status'], 'CONFIRMED')

            path = f'/api/admin/users/{buyer.pk}/'
            preview = admin.get(path + 'retire-preview/').data['data']
            self.assertTrue(preview['can_retire'], preview)
            retired = admin.post(path + 'retire/', {'confirm': True, 'reason': '隔离测试旧微信登录',
                                 'confirmation_token': preview['confirmation_token']}, format='json')
            self.assertEqual(retired.status_code, 200, retired.data)
            self.assertEqual(self.status(browser, old_flow).data['data'], {'status': 'EXPIRED'})

            new_flow = self.start(browser)
            self.assert_callback_success(self.callback(browser, new_flow))
            resumed = self.status(browser, new_flow)
            self.assertEqual(resumed.status_code, 200, resumed.data)
            self.assertEqual(resumed.data['data']['userInfo']['id'], str(buyer.pk))
            self.assertEqual(self.status(browser, old_flow).data['data'], {'status': 'EXPIRED'})

        reader = APIClient(HTTP_HOST='sl.esports.club',
            HTTP_AUTHORIZATION='Bearer ' + resumed.data['data']['token'])
        profile = reader.get('/api/users/me/')
        self.assertEqual(profile.status_code, 200, profile.data)
        self.assertEqual(profile.data['data']['username'], buyer.username)
        with store_context(store):
            self.assertEqual(ClubAccount.objects.filter(account_type='BOSS').count(), 1)
            self.assertEqual(WechatIdentity.objects.get().account_id, buyer.pk)
