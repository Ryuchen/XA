from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_escort_profile, make_user, make_wallet
from users.models import CustomUser


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class WithdrawConfigRealTest(APITestCase):
    def client_for(self, account):
        client = APIClient()
        token, _ = issue_account_tokens(account)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        return client

    def test_rule_changes_do_not_rewrite_real_withdrawal_snapshot(self):
        staff = make_console_user(['withdraw:view', 'withdraw:config'])
        staff_account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        admin = self.client_for(staff_account)
        config = '/api/admin/config/withdraw'
        first = admin.put(config, {'min_amount': 10000, 'tax_rate': 2}, format='json')
        self.assertEqual(first.data['code'], 0, first.data)
        provider = make_user(role=CustomUser.Role.PROVIDER)
        make_escort_profile(provider)
        account = get_or_create_account_for_legacy_user(provider)
        provider.escort_profile.account = account
        provider.escort_profile.save(update_fields=['account'])
        make_wallet(provider, balance=50000)
        submitted = self.client_for(account).post('/api/wallet/withdraw/', {
            'amount': 20000, 'payee_method': 'WECHAT', 'payee_account': 'LOCAL_TEST_ONLY',
            'payee_name': '隔离收款人', 'client_request_id': str(uuid4()),
        }, format='json')
        self.assertEqual(submitted.data['code'], 0, submitted.data)
        withdrawal_id = submitted.data['data']['request']['id']
        changed = admin.put(config, {'min_amount': 15000, 'tax_rate': 3}, format='json')
        self.assertEqual(changed.data['code'], 0, changed.data)
        current = admin.get(config).data['data']
        self.assertEqual((current['min_amount'], current['tax_rate'], current['balance_threshold']), (15000, 3, None))
        self.assertEqual(len(current['version']), 64)
        details = admin.get(f'/api/admin/withdrawals/{withdrawal_id}/').data['data']
        self.assertEqual((details['status'], details['tax_rate'], details['tax_amount'], details['actual_amount']),
                         ('PENDING', 2, 400, 19600))

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_precise_rule_applies_to_provider_quote_and_freeze_without_reinterpreting_legacy_values(self):
        from wallet.models import SystemConfig, WALLET_COIN_UNITS_KEY
        from wallet.withdraw_rules import BALANCE_THRESHOLD_KEY, RULES_COIN_UNITS_KEY

        staff = make_console_user(['withdraw:view', 'withdraw:config'])
        staff_account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        admin = self.client_for(staff_account)
        config = '/api/admin/config/withdraw'
        old = admin.put(config, {'min_amount': 125, 'balance_threshold': 500, 'tax_rate': 2}, format='json').data['data']
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        current = admin.get(config).data['data']
        self.assertEqual((current['min_amount'], current['balance_threshold'], current['coin_units_per_coin']),
                         (1250, 5000, 100))
        stale = admin.put(config, {'min_amount': 125, 'tax_rate': 2, 'expected_version': old['version']}, format='json')
        self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WITHDRAW_CONFIG_CHANGED'))
        threshold = SystemConfig.objects.filter(key=BALANCE_THRESHOLD_KEY)
        threshold.update(value='2147483650')
        invalid_version = admin.get(config).data['data']['version']
        refused = admin.put(config, {'min_amount': 1251, 'tax_rate': 2, 'coin_units_per_coin': 100,
                                     'expected_version': invalid_version}, format='json')
        self.assertEqual((refused.status_code, refused.data['errorCode']), (409, 'WITHDRAW_CONFIG_CHANGED'))
        self.assertFalse(SystemConfig.objects.filter(key=RULES_COIN_UNITS_KEY).exists())
        threshold.update(value='500')
        changed = admin.put(config, {'min_amount': 1251, 'tax_rate': 2, 'coin_units_per_coin': 100,
                                     'expected_version': current['version']}, format='json').data['data']
        self.assertEqual((changed['min_amount'], changed['balance_threshold']), (1251, 5000))

        provider = make_user(role=CustomUser.Role.PROVIDER)
        make_escort_profile(provider)
        account = get_or_create_account_for_legacy_user(provider)
        provider.escort_profile.account = account
        provider.escort_profile.save(update_fields=['account'])
        wallet = make_wallet(provider, balance=5000)
        self.assertEqual(wallet.coin_units_per_coin, 100)
        client = self.client_for(account)
        endpoint = '/api/wallet/withdraw/'
        quote = client.get(endpoint, {'amount': 1251, 'coin_units_per_coin': 100}).data['data']
        self.assertEqual((quote['min_amount'], quote['balance_threshold'], quote['config_version'], quote['can_withdraw']),
                         (1251, 5000, changed['version'], False))
        payload = {'amount': 1251, 'coin_units_per_coin': 100, 'expected_config_version': quote['config_version'],
                   'payee_method': 'WECHAT', 'payee_account': 'LOCAL_TEST_ONLY', 'payee_name': '隔离收款人',
                   'client_request_id': 'threshold-accurate-to-hundredths'}
        denied = client.post(endpoint, payload, format='json')
        self.assertEqual(denied.data['code'], 400, denied.data)
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, wallet.frozen_amount), (5000, 0))
        wallet.balance = 5001
        wallet.save(update_fields=['balance'])
        missing_quote = client.post(endpoint, {**payload, 'expected_config_version': None}, format='json')
        self.assertEqual(missing_quote.data['errorCode'], 'WITHDRAW_QUOTE_CHANGED')
        below_minimum = client.post(endpoint, {**payload, 'amount': 1250}, format='json')
        self.assertEqual(below_minimum.data['msg'], '申请金额低于本店单笔最低提现额，请重新试算')
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, wallet.frozen_amount), (5001, 0))
        accepted = client.post(endpoint, payload, format='json')
        self.assertEqual(accepted.data['code'], 0, accepted.data)
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, wallet.frozen_amount), (3750, 1251))
