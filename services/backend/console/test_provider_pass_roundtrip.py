"""A valid pass configuration round-trips; invalid QA fixtures remain rejected."""
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user
from wallet.models import (PASS_DAILY_PRICE_KEY_PREFIX, PASS_DELAY_SECONDS_KEY_PREFIX,
                           SystemConfig, Transaction, Wallet)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class ProviderPassConfigurationRoundtripTest(APITestCase):
    url = '/api/admin/config/provider-pass'

    def setUp(self):
        staff = make_console_user(['escort:view', 'escort:edit'])
        account = get_or_create_account_for_legacy_user(staff)
        self.account = account
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        SystemConfig.objects.filter(key__startswith=PASS_DELAY_SECONDS_KEY_PREFIX).delete()
        SystemConfig.objects.filter(key__startswith=PASS_DAILY_PRICE_KEY_PREFIX).delete()

    def current(self):
        response = self.client.get(self.url)
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        return response.data['data']

    def funds(self):
        return (list(Wallet.objects.order_by('pk').values_list('pk', 'balance', 'frozen_amount')),
                Transaction.objects.count())

    def test_default_get_payload_can_be_saved_unchanged_without_moving_funds(self):
        snapshot = self.current()
        self.assertEqual([row['delay_seconds'] for row in snapshot['products']], [0, 30, 60, 120])
        self.assertEqual(snapshot['no_pass_delay_seconds'], 300)
        before = self.funds()
        saved = self.client.put(self.url, snapshot, format='json')
        self.assertEqual((saved.status_code, saved.data['code']), (200, 0), saved.data)
        self.assertEqual(self.current(), saved.data['data'])
        self.assertEqual(saved.data['data']['products'], snapshot['products'])
        self.assertEqual(self.funds(), before)

    def test_zero_delay_qa_fixture_sets_all_five_tiers_and_round_trips_without_changing_prices(self):
        original = self.current()
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.create(key=PASS_DELAY_SECONDS_KEY_PREFIX + tier, value='0')
        snapshot = self.current()
        self.assertEqual([row['delay_seconds'] for row in snapshot['products']], [0, 0, 0, 0])
        self.assertEqual(snapshot['no_pass_delay_seconds'], 0)
        self.assertEqual([row['daily_price'] for row in snapshot['products']],
                         [row['daily_price'] for row in original['products']])
        saved = self.client.put(self.url, snapshot, format='json')
        self.assertEqual((saved.status_code, saved.data['code']), (200, 0), saved.data)
        self.assertEqual(self.current(), saved.data['data'])
        self.assertEqual(saved.data['data']['products'], snapshot['products'])

    def test_only_changing_no_pass_to_zero_is_not_a_valid_fixture_and_cannot_silently_rewrite_rules(self):
        SystemConfig.objects.create(key=PASS_DELAY_SECONDS_KEY_PREFIX + 'NONE', value='0')
        malformed = self.current()
        before = list(SystemConfig.objects.order_by('key').values_list('key', 'value'))
        denied = self.client.put(self.url, malformed, format='json')
        self.assertEqual((denied.status_code, denied.data['code']), (400, 400), denied.data)
        self.assertIn('可见延迟', denied.data['msg'])
        self.assertEqual(list(SystemConfig.objects.order_by('key').values_list('key', 'value')), before)

    def test_legacy_wallet_price_edit_rejects_a_stale_configuration_version(self):
        original = self.current()
        self.assertEqual(len(original.get('version', '')), 64)
        price = {**original, 'products': [{**original['products'][0], 'daily_price': 5010}, *original['products'][1:]]}
        saved = self.client.put(self.url, price, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        stale = self.client.put(self.url, {**original, 'no_pass_delay_seconds': 301}, format='json')
        self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'CONFIG_CHANGED'))
        self.assertEqual(self.current(), saved.data['data'])

    def test_price_edit_rechecks_permissions_after_acquiring_the_configuration_lock(self):
        from unittest.mock import patch
        from console.models import AdminMembership
        from users.pass_rules import lock_pass_config

        original = self.current()

        def revoke_then_lock():
            AdminMembership.objects.filter(account=self.account).update(is_active=False)
            return lock_pass_config()

        with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
              patch('wallet.book_write_gate.admit_wallet_write'),
              patch('users.pass_rules.lock_pass_config', side_effect=revoke_then_lock)):
            response = self.client.put(self.url, {**original, 'no_pass_delay_seconds': 301}, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(SystemConfig.objects.filter(key=PASS_DELAY_SECONDS_KEY_PREFIX + 'NONE').exists())

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_invalid_wallet_unit_blocks_price_reads_and_writes(self):
        from wallet.models import WALLET_COIN_UNITS_KEY

        original = self.current()
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': 'unknown'})
        edited = {**original, 'no_pass_delay_seconds': 301}
        for response in (self.client.get(self.url), self.client.put(self.url, edited, format='json')):
            self.assertEqual((response.status_code, response.data['errorCode']), (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
        self.assertFalse(SystemConfig.objects.filter(key=PASS_DELAY_SECONDS_KEY_PREFIX + 'NONE').exists())

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_price_edits_follow_the_current_wallet_unit_and_original_rule_version(self):
        from orders.tests.factories import make_provider
        from wallet.models import WALLET_COIN_UNITS_KEY

        old = self.current()
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        current = self.current()
        self.assertEqual((current['coin_units_per_coin'], current['products'][0]['daily_price']), (100, 50000))
        self.assertEqual(len(current['version']), 64)
        stale = self.client.put(self.url, old, format='json')
        self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
        edited = {**current, 'products': [{**current['products'][0], 'daily_price': 51001}, *current['products'][1:]]}
        self.assertEqual(self.client.put(self.url, edited, format='json').status_code, 400)
        self.assertEqual(self.current(), current)
        edited['products'][0]['daily_price'] = 51000
        before = self.funds()
        saved = self.client.put(self.url, edited, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        fresh = self.current()
        self.assertEqual(fresh['products'][0]['daily_price'], 51000)
        self.assertNotEqual(fresh['version'], current['version'])
        response = self.client.put(self.url, edited, format='json')
        self.assertEqual((response.status_code, response.data['errorCode']), (409, 'CONFIG_CHANGED'))
        self.assertEqual(SystemConfig.objects.get(key=PASS_DAILY_PRICE_KEY_PREFIX + 'BLACK').value, '5100')
        self.assertEqual(self.funds(), before)

        provider = make_provider(deposit_mode='EARNINGS')
        account = get_or_create_account_for_legacy_user(provider)
        provider.escort_profile.account = account
        provider.escort_profile.save(update_fields=['account'])
        buyer = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        offers = buyer.get('/api/users/provider-pass/').data['data']
        self.assertEqual((offers['coin_units_per_coin'], offers['products'][0]['daily_price']), (100, 51000))
