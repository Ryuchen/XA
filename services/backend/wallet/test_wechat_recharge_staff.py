from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from club_accounts.models import WechatIdentity
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_user
from stores.context import resolve_store, store_context

from .wechat_recharge import prepare_recharge
from .wechat_recharge_models import WeChatRechargeIntent


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class WeChatRechargeStaffTest(APITestCase):
    def setUp(self):
        self.enterContext(store_context(resolve_store()))
        self.boss = get_or_create_account_for_legacy_user(make_user())
        WechatIdentity.objects.create(account=self.boss, channel='OFFICIAL_H5', appid='wx-staff-query', openid='isolated')
        self.intent = prepare_recharge(self.boss, appid='wx-staff-query', mchid='1234567890', amount_fen=123,
                                       client_request_id='wx-staff-read-original')
        self.path = f'/api/admin/wallets/wechat-recharge-orders/{self.intent.pk}/reconcile/'

    def login_staff(self, *permissions):
        user = make_console_user(list(permissions))
        staff = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = staff
        user.admin_membership.save(update_fields=['account'])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])

    def test_lookup_requires_recharge_grant_and_exposes_only_original_status(self):
        self.login_staff('wallet:view')
        self.assertEqual(self.client.get(self.path, HTTP_HOST='sl.esports.club').status_code, 403)
        self.login_staff('wallet:recharge')
        with patch('integrations.wechatpay_gateway.OfficialHTTPTransport.send') as send:
            response = self.client.get(self.path, HTTP_HOST='sl.esports.club')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data['data'], {'id': self.intent.pk, 'amount_fen': 123,
            'status': 'UNSUBMITTED', 'buyer_account_no': self.boss.account_no, 'wechat_transaction_id': None,
            'paid_fen': None})
        send.assert_not_called()

    def test_head_reads_submitted_original_without_doing_channel_reconciliation(self):
        self.login_staff('wallet:recharge')
        sent = timezone.now() - timedelta(minutes=20)
        WeChatRechargeIntent.objects.filter(pk=self.intent.pk).update(last_submit_at=sent,
            payment_expires_at=sent + timedelta(minutes=15), prepay_id='wx-staff-original')
        with patch('wallet.wechat_recharge_views.reconcile_wechat_recharge') as reconcile:
            response = self.client.head(self.path, HTTP_HOST='sl.esports.club')
        self.assertEqual(response.status_code, 200)
        reconcile.assert_not_called()
        self.intent.refresh_from_db()
        self.assertIsNone(self.intent.channel_closed_at)
