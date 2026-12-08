"""跨菜单资金闭环与后台任务的过时状态回归。"""
from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase, APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from console.permissions import ALL_PERMISSIONS
from orders.models import Order
from orders.tasks import auto_cancel_pending_order
from orders.state_machine import transition
from orders.tests.factories import make_console_user, make_provider, make_user, make_order, make_wallet
from users.models import ProviderPassPurchase, Achievement
from wallet.models import Transaction, RechargeRecord, get_platform_wallet, SystemConfig
from wallet.services import get_wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=True)
class BusinessClosureTest(APITestCase):
    def setUp(self):
        self.staff = make_console_user(ALL_PERMISSIONS)
        self.provider = make_provider(deposit_required=1000)
        self.boss = make_user()
        self.accounts = {}
        for user in (self.staff, self.provider, self.boss):
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            self.accounts[user.pk] = account
        membership = self.staff.admin_membership
        membership.account = self.accounts[self.staff.pk]
        membership.save(update_fields=['account'])
        profile = self.provider.escort_profile
        profile.account = self.accounts[self.provider.pk]
        profile.save(update_fields=['account'])
        self.provider_client = self.login(self.provider)
        self.client = self.login(self.staff)
        self.media = TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.media.name)
        self.media_override.enable()
        self.addCleanup(self.media.cleanup)
        self.addCleanup(self.media_override.disable)

    def login(self, user):
        client = APIClient()
        token, _ = issue_account_tokens(self.accounts[user.pk])
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        return client

    def ok(self, result):
        self.assertIn(result.status_code, (200, 201), result.data)
        self.assertEqual(result.data['code'], 0, result.data)
        return result.data.get('data')

    def recharge_payload(self, user=None):
        content = BytesIO()
        Image.new('RGB', (10, 10), 'green').save(content, format='PNG')
        return {
            'account_id': self.accounts[(user or self.provider).pk].pk,
            'amount': 10000, 'trade_no': 'CLOSURE-RECEIPT-001',
            'client_request_id': 'closure-topup',
            'proof_image': SimpleUploadedFile('receipt.png', content.getvalue(), content_type='image/png'),
        }

    @override_settings(REQUIRE_CLIENT_REQUEST_ID=True, REQUIRE_RECHARGE_PROOF=True)
    def test_provider_adjust_deposit_pass_and_admin_records_close(self):
        self.assertEqual(self.client.post('/api/admin/wallets/recharge/', self.recharge_payload(), format='multipart').status_code, 403)
        wallet = get_wallet(account=self.accounts[self.provider.pk])
        adjustment = {'amount': 10000, 'remark': '核对后调账', 'client_request_id': 'closure-adjust-provider'}
        self.ok(self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', adjustment, format='json'))
        rows = self.ok(self.client.get('/api/admin/wallets/', {'account_type': 'PROVIDER'}))['list']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['boss_no'], self.accounts[self.provider.pk].account_no)
        self.assertEqual(rows[0]['balance'], 10000)
        replay = self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', adjustment, format='json')
        self.assertTrue(replay.data['replayed'], replay.data)
        platform_before = get_platform_wallet().balance
        self.ok(self.provider_client.post('/api/wallet/deposit/', {'amount': 1000, 'client_request_id': 'closure-deposit'}, format='json'))
        payload = {'tier': 'BRONZE', 'days': 1, 'client_request_id': 'closure-pass'}
        self.ok(self.provider_client.post('/api/users/provider-pass/', payload, format='json'))
        self.assertEqual(self.provider_client.post('/api/users/provider-pass/', payload, format='json').data['code'], 409)
        wallet = get_wallet(account=self.accounts[self.provider.pk])
        self.assertEqual(wallet.balance, 8800)
        self.assertEqual(get_platform_wallet().balance - platform_before, 1200)
        purchase = ProviderPassPurchase.objects.get(provider=self.provider)
        platform_tx = Transaction.objects.get(tx_type='PASS_INCOME', external_tx_id=purchase.transaction.tx_no)
        self.assertEqual(platform_tx.amount + purchase.transaction.amount, 0)
        rows = self.ok(self.client.get('/api/admin/pass-purchases/', {'keyword': self.accounts[self.provider.pk].account_no}))['list']
        self.assertEqual(rows[0]['tx_no'], purchase.transaction.tx_no)
        self.assertEqual(RechargeRecord.objects.filter(user=self.provider).count(), 0)
        self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='ADJUST').count(), 1)

    def test_recharge_rejects_staff_and_missing_proof(self):
        result = self.client.post('/api/admin/wallets/recharge/', self.recharge_payload(self.staff), format='multipart')
        self.assertEqual(result.status_code, 403)
        self.assertEqual(RechargeRecord.objects.count(), 0)
        payload = self.recharge_payload(self.boss)
        payload.pop('proof_image')
        self.assertEqual(self.client.post('/api/admin/wallets/recharge/', payload).data['code'], 400)

    def test_recharge_cannot_use_legacy_id_to_credit_provider_account(self):
        # A stale legacy role cannot override the mapped business account.
        self.provider.role = 'CUSTOMER'
        self.provider.save(update_fields=['role'])
        wallet = get_wallet(account=self.accounts[self.provider.pk])
        result = self.client.post('/api/admin/wallets/recharge/', {
            'user_id': self.provider.pk, 'amount': 10000, 'trade_no': 'STALE-ROLE',
            'client_request_id': 'stale-role',
            'proof_image': self.recharge_payload(self.boss)['proof_image'],
        }, format='multipart')
        self.assertEqual(result.status_code, 403)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 0)
        self.assertFalse(RechargeRecord.objects.filter(account=self.accounts[self.provider.pk]).exists())
        self.assertFalse(Transaction.objects.filter(wallet=wallet, tx_type='TOPUP').exists())

    def test_account_only_provider_adjustment_is_audited_without_boss_funding_lots(self):
        from engagement.models import PointFundingLot
        account = ClubAccount.objects.create(username='adjust-account-only-provider', account_type='PROVIDER')
        wallet = get_wallet(account=account)
        url = f'/api/admin/wallets/{wallet.pk}/adjust/'
        blocked = self.client.post('/api/admin/wallets/recharge/', {'account_id': account.pk, 'amount': 400}, format='json')
        self.assertEqual(blocked.status_code, 403)
        payload = {'amount': 400, 'remark': '更正历史收益', 'client_request_id': 'account-only-provider-adjust'}
        self.ok(self.client.post(url, payload, format='json'))
        replay = self.client.post(url, payload, format='json')
        self.assertTrue(replay.data['replayed'], replay.data)
        self.assertEqual(self.client.post(url, {**payload, 'balance_kind': 'GIFT',
            'client_request_id': 'provider-adjust-gift'}, format='json').status_code, 400)
        wallet.refresh_from_db()
        self.assertEqual((wallet.balance, wallet.total_recharge, wallet.total_gift), (400, 0, 0))
        tx = Transaction.objects.get(wallet=wallet, tx_type='ADJUST')
        self.assertEqual((tx.amount, tx.remark, tx.operator_account_id),
                         (400, '更正历史收益', self.accounts[self.staff.pk].pk))
        self.assertFalse(PointFundingLot.objects.filter(account=account).exists())
        self.assertFalse(RechargeRecord.objects.filter(account=account).exists())
        role = self.staff.admin_membership.roles.get()
        role.permissions = ['wallet:recharge']
        role.save(update_fields=['permissions'])
        self.assertEqual(self.client.post(url, {**payload, 'client_request_id': 'no-adjust-permission'}, format='json').status_code, 403)

    @override_settings(REQUIRE_CLIENT_REQUEST_ID=True, REQUIRE_RECHARGE_PROOF=True)
    def test_recharge_history_wallet_scope_and_receipt_filter(self):
        self.provider.nickname = self.boss.nickname = '同名充值账户'
        self.provider.save(update_fields=['nickname'])
        self.boss.save(update_fields=['nickname'])
        self.assertEqual(self.client.post('/api/admin/wallets/recharge/', self.recharge_payload(self.provider), format='multipart').status_code, 403)
        payload = self.recharge_payload(self.boss)
        payload.update(trade_no='OTHER-RECEIPT', client_request_id='other-topup')
        self.ok(self.client.post('/api/admin/wallets/recharge/', payload, format='multipart'))
        wallet = get_wallet(account=self.accounts[self.provider.pk])
        # Older imported records may not have account or transaction links.
        old = RechargeRecord.objects.create(user=self.provider, amount=100, trade_no='OLD-RECEIPT')
        prior = RechargeRecord.objects.create(user=self.provider, account=self.accounts[self.provider.pk], amount=10000,
                                              trade_no='CLOSURE-RECEIPT-001')
        url = '/api/admin/recharge-records/'
        rows = self.ok(self.client.get(url, {'wallet_id': wallet.pk}))['list']
        self.assertEqual({row['user'] for row in rows}, {self.provider.pk})
        self.assertEqual({row['trade_no'] for row in rows}, {prior.trade_no, old.trade_no})
        rows = self.ok(self.client.get(url, {'wallet_id': wallet.pk, 'trade_no': 'closure-receipt-001'}))['list']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['user'], self.provider.pk)
        self.assertEqual(self.ok(self.client.get(url, {'wallet_id': wallet.pk, 'trade_no': 'OTHER-RECEIPT'}))['list'], [])
        self.assertEqual(self.ok(self.client.get(url, {'wallet_id': wallet.pk, 'trade_no': 'closure'}))['list'], [])
        self.assertEqual(self.ok(self.client.get(url, {'wallet_id': 999999999}))['list'], [])
        for invalid in ('-1', 'abc', '999999999999999999999'):
            self.assertEqual(self.client.get(url, {'wallet_id': invalid}).status_code, 400)
        role = self.staff.admin_membership.roles.get()
        role.permissions = ['wallet:view']
        role.save(update_fields=['permissions'])
        self.assertEqual(self.client.get(url, {'wallet_id': wallet.pk}).status_code, 403)

    @override_settings(REQUIRE_CLIENT_REQUEST_ID=True)
    def test_customer_adjustment_keeps_wallet_and_ledger_consistent_on_replay(self):
        from wallet.models import IdempotencyKey

        wallet = make_wallet(self.boss, balance=5000)
        wallet.account = self.accounts[self.boss.pk]
        wallet.save(update_fields=['account'])
        url = f'/api/admin/wallets/{wallet.pk}/adjust/'
        payload = {'amount': -1000, 'remark': '隔离调账核对', 'client_request_id': 'closure-adjust-1'}
        first = self.ok(self.client.post(url, payload, format='json'))
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 4000)
        replay = self.client.post(url, payload, format='json')
        self.assertTrue(replay.data['replayed'], replay.data)
        self.assertEqual(replay.data['data']['transaction_id'], first['transaction_id'])
        IdempotencyKey.objects.create(account=self.accounts[self.staff.pk], request_id='historical-adjust',
                                      scope='admin.adjust')
        historical = self.client.post(url, {**payload, 'client_request_id': 'historical-adjust'}, format='json')
        self.assertEqual(historical.status_code, 409, historical.data)
        self.assertIn('未保存可核对回执', historical.data['msg'])
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 4000)
        tx = Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.ADJUST)
        self.assertEqual(tx.count(), 1)
        self.assertEqual((tx.get().amount, tx.get().balance_before, tx.get().balance_after), (-1000, 5000, 4000))
        other_wallet = make_wallet(self.provider, balance=3000)
        Transaction.objects.create(wallet=other_wallet, amount=100, tx_type=Transaction.TxType.ADJUST,
                                   balance_before=2900, balance_after=3000, remark='其他钱包')
        rows = self.ok(self.client.get('/api/admin/transactions/', {'wallet_id': wallet.pk}))['list']
        self.assertEqual([row['wallet'] for row in rows], [wallet.pk])
        for invalid in ('-1', 'abc', '999999999999999999999'):
            self.assertEqual(self.client.get('/api/admin/transactions/', {'wallet_id': invalid}).status_code, 400)
        refused = self.client.post(url, {'amount': -5000, 'remark': '余额不足', 'client_request_id': 'closure-adjust-2'}, format='json')
        self.assertEqual(refused.data['code'], 400)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 4000)
        self.assertEqual(tx.count(), 1)

    @override_settings(VIP_SAFE_BOX_SUBSIDY_ENABLED=True, REQUIRE_CLIENT_REQUEST_ID=True)
    def test_platform_cash_topup_posts_whole_fen_to_precise_funds_and_keeps_deposits_reserved(self):
        from wallet.models import get_platform_wallet

        wallet = get_platform_wallet()
        Transaction.objects.create(wallet=wallet, amount=20, tx_type='DEPOSIT_INCOME',
                                   balance_before=0, balance_after=20)
        wallet.coin_units_per_coin, wallet.balance = 100, 203
        wallet.save(update_fields=['coin_units_per_coin', 'balance'])
        Transaction.objects.create(wallet=wallet, amount=3, coin_units_per_coin=100, tx_type='DEPOSIT_INCOME',
                                   balance_before=200, balance_after=203)
        get_url, post_url = '/api/admin/wallets/platform-funds/', '/api/admin/wallets/platform-topup/'
        funds = self.ok(self.client.get(get_url))
        self.assertEqual((funds['coin_units_per_coin'], funds['balance'], funds['deposits'], funds['available']),
                         (100, 203, 203, 0))
        payload = {'reference': 'isolated-shop-cash-001', 'client_request_id': 'precise-platform-topup-1'}
        stale = self.client.post(post_url, {**payload, 'amount': 1}, format='json')
        self.assertEqual((stale.status_code, stale.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
        fraction = self.client.post(post_url, {**payload, 'amount': 9, 'coin_units_per_coin': 100}, format='json')
        self.assertNotEqual(fraction.data['code'], 0)
        self.assertFalse(wallet.transactions.filter(tx_type='ADJUST').exists())
        current = {**payload, 'amount': 10, 'coin_units_per_coin': 100}
        result = self.ok(self.client.post(post_url, current, format='json'))
        self.assertEqual((result['balance'], result['coin_units_per_coin']), (213, 100))
        credit = Transaction.objects.get(pk=result['transaction_id'])
        self.assertEqual((credit.amount, credit.balance_before, credit.balance_after, credit.coin_units_per_coin),
                         (10, 203, 213, 100))
        self.assertEqual(self.ok(self.client.post(post_url, current, format='json')), result)
        self.assertEqual(self.client.post(post_url, {**current, 'amount': 20}, format='json').status_code, 409)
        self.assertEqual(self.client.post(post_url, {**current, 'client_request_id': 'platform-topup-duplicate'},
                                          format='json').status_code, 409)
        funds = self.ok(self.client.get(get_url))
        self.assertEqual((funds['balance'], funds['deposits'], funds['available']), (213, 203, 10))
        Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10)
        self.assertEqual(self.client.post(post_url, current, format='json').status_code, 409)
        self.assertEqual(wallet.transactions.filter(tx_type='ADJUST').count(), 1)

    def test_adjust_uses_linked_business_role_when_legacy_role_differs(self):
        boss_wallet = make_wallet(self.boss, balance=5000)
        boss_wallet.account = self.accounts[self.boss.pk]
        boss_wallet.save(update_fields=['account'])
        provider_wallet = make_wallet(self.provider, balance=5000)
        provider_wallet.account = self.accounts[self.provider.pk]
        provider_wallet.save(update_fields=['account'])
        self.boss.role = 'PROVIDER'; self.boss.save(update_fields=['role'])
        self.provider.role = 'CUSTOMER'; self.provider.save(update_fields=['role'])
        payload = {'amount': -1000, 'remark': '隔离迁移身份核对', 'client_request_id': 'identity-adjust'}
        allowed = self.client.post(f'/api/admin/wallets/{boss_wallet.pk}/adjust/', payload, format='json')
        self.assertEqual(allowed.data['code'], 0, allowed.data)
        self.assertEqual(allowed.data['data']['user_role'], 'CUSTOMER')
        provider_result = self.client.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/',
                                           {**payload, 'client_request_id': 'provider-identity-adjust'}, format='json')
        self.assertEqual(provider_result.data['code'], 0, provider_result.data)
        self.assertEqual(provider_result.data['data']['user_role'], 'PROVIDER')
        boss_wallet.refresh_from_db(); provider_wallet.refresh_from_db()
        self.assertEqual((boss_wallet.balance, provider_wallet.balance), (4000, 4000))
        self.assertEqual(Transaction.objects.filter(wallet=boss_wallet, tx_type='ADJUST').count(), 1)
        self.assertEqual(Transaction.objects.filter(wallet=provider_wallet, tx_type='ADJUST').count(), 1)

    def test_provider_wallet_is_not_exposed_as_boss(self):
        rows = self.ok(self.client.get('/api/admin/wallets/'))['list']
        self.assertFalse(any(row['user'] == self.provider.pk for row in rows))
        self.assertEqual(self.client.get('/api/admin/wallets/?account_type=STAFF').status_code, 400)

    def test_pass_active_repurchase_blocked_and_failed_attempt_can_retry(self):
        payload = {'tier': 'BLACK', 'days': 1, 'client_request_id': 'insufficient-first'}
        self.assertEqual(self.provider_client.post('/api/users/provider-pass/', payload).data['code'], 400)
        make_wallet(self.provider, balance=20000)
        self.ok(self.provider_client.post('/api/users/provider-pass/', payload))
        first = ProviderPassPurchase.objects.get(provider=self.provider)
        self.assertEqual(self.provider_client.post('/api/users/provider-pass/', {**payload, 'client_request_id': 'intentional-renewal'}).data['code'], 400)
        self.assertEqual(ProviderPassPurchase.objects.filter(provider=self.provider).count(), 1)
        self.assertEqual((first.expires_at - first.starts_at).total_seconds(), 86400)

    def test_pass_missing_request_id_never_debits(self):
        wallet = make_wallet(self.provider, balance=20000)
        payload = {'tier': 'BLACK', 'days': 1}
        for _ in range(2):
            response = self.provider_client.post('/api/users/provider-pass/', payload)
            self.assertEqual((response.status_code, response.data['code']), (200, 409), response.data)
            self.assertEqual(response.data['msg'], '缺少 client_request_id')
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 20000)
        self.assertFalse(wallet.transactions.exists())
        self.assertFalse(ProviderPassPurchase.objects.filter(provider=self.provider).exists())

    def test_pass_rejects_fractional_days_and_changed_price(self):
        make_wallet(self.provider, balance=20000)
        for index, extra in enumerate(({'days': 1.9}, {'days': True}, {'expected_daily_price': 1})):
            with self.subTest(extra=extra):
                response = self.provider_client.post('/api/users/provider-pass/', {
                    'tier': 'BLACK', 'days': 1, 'client_request_id': f'invalid-pass-{index}', **extra}, format='json')
                self.assertEqual(response.data['code'], 400, response.data)
        self.assertFalse(ProviderPassPurchase.objects.exists())

    def test_pass_config_validation_permission_and_purchase_snapshot(self):
        url = '/api/admin/config/provider-pass'
        config = self.ok(self.client.get(url))
        config['products'][0]['daily_price'] = 1200
        self.ok(self.client.put(url, config, format='json'))
        make_wallet(self.provider, balance=5000)
        self.ok(self.provider_client.post('/api/users/provider-pass/', {'tier': 'BLACK', 'client_request_id': 'priced-pass'}))
        config = self.ok(self.client.get(url))
        config['products'][0]['daily_price'] = 1500
        self.ok(self.client.put(url, config, format='json'))
        self.assertEqual(ProviderPassPurchase.objects.get(provider=self.provider).paid_amount, 1200)
        self.assertEqual(self.ok(self.provider_client.get('/api/users/provider-pass/'))['products'][0]['daily_price'], 1500)
        config['products'][0]['delay_seconds'] = 500
        self.assertEqual(self.client.put(url, config, format='json').status_code, 400)
        self.assertEqual(SystemConfig.objects.get(key='provider_pass_delay_seconds_BLACK').value, '0')
        role = self.staff.admin_membership.roles.get()
        role.permissions = ['escort:view']
        role.save()
        self.ok(self.client.get(url))
        self.assertEqual(self.client.put(url, config, format='json').status_code, 403)
        self.assertEqual(self.provider_client.get(url).status_code, 403)

    def test_pass_failure_rolls_back_both_wallets_and_purchase(self):
        make_wallet(self.provider, balance=10000)
        before = get_platform_wallet().balance
        with patch('users.views_escort.ProviderPassPurchase.objects.create', side_effect=RuntimeError('simulate storage failure')):
            with self.assertRaises(RuntimeError):
                self.provider_client.post('/api/users/provider-pass/', {'tier': 'BLACK', 'client_request_id': 'rollback'})
        self.assertEqual(get_wallet(account=self.accounts[self.provider.pk]).balance, 10000)
        self.assertEqual(get_platform_wallet().balance, before)
        self.assertFalse(Transaction.objects.filter(tx_type__in=['PASS_INCOME', 'PASS_PURCHASE']).exists())
        self.ok(self.provider_client.post('/api/users/provider-pass/', {'tier': 'BLACK', 'client_request_id': 'rollback'}))

    def expired_order(self, **kwargs):
        return make_order(self.boss, customer_account=self.accounts[self.boss.pk],
                          auto_cancel_at=timezone.now() - timedelta(minutes=1), **kwargs)

    def test_timeout_cancels_and_refunds_only_once(self):
        from engagement.models import ClubOperationConfig, PointFundingLot
        from engagement.services import allocate_order_points
        ClubOperationConfig.objects.get_or_create(pk=1)
        boss_account = self.accounts[self.boss.pk]
        wallet = get_wallet(account=boss_account, user=self.boss)
        wallet.balance = 100000
        wallet.save(update_fields=['balance'])
        PointFundingLot.objects.create(account=boss_account, source_key='closure-timeout-prepaid',
            kind=PointFundingLot.Kind.PREPAID, remaining=100000)
        order = self.expired_order(payment_status='PAID')
        # 现行超时退款须有真实付款来源快照：先按资金来源契约扣款并登记积分快照。
        with transaction.atomic():
            paid_before = wallet.balance
            wallet.balance -= order.amount
            wallet.save(update_fields=['balance'])
            Transaction.objects.create(wallet=wallet, order=order, tx_type='PAY', amount=-order.amount,
                balance_before=paid_before, balance_after=wallet.balance)
            allocate_order_points(order, wallet, paid_before)
        before = get_wallet(account=boss_account).balance
        self.assertEqual(auto_cancel_pending_order(order.pk), 'cancelled')
        auto_cancel_pending_order(order.pk)
        self.assertEqual(get_wallet(account=boss_account).balance, before + order.amount)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='REFUND').count(), 1)

    def test_unpaid_timeout_never_credits_customer(self):
        order = self.expired_order(payment_status='UNPAID')
        self.assertEqual(auto_cancel_pending_order(order.pk), 'cancelled')
        self.assertFalse(Transaction.objects.filter(order=order, tx_type='REFUND').exists())

    def test_timeout_rechecks_locked_order_after_scan(self):
        for update in ({'status': 'GRABBED', 'auto_cancel_at': None},
                       {'auto_cancel_at': timezone.now() + timedelta(minutes=30)}):
            with self.subTest(update=update):
                order = self.expired_order(payment_status='PAID')
                def changed_before_lock(*args, **kwargs):
                    Order.objects.filter(pk=order.pk).update(**update)
                    return transition(*args, **kwargs)
                with patch('orders.state_machine.transition', side_effect=changed_before_lock):
                    self.assertEqual(auto_cancel_pending_order(order.pk), 'skip')
                self.assertFalse(Transaction.objects.filter(order=order, tx_type='REFUND').exists())
                order.refresh_from_db()
                self.assertNotEqual(order.status, 'CANCELLED')

    def test_missing_timeout_deadline_is_not_cancelled(self):
        order = make_order(self.boss, auto_cancel_at=None)
        self.assertEqual(auto_cancel_pending_order(order.pk), 'skip')
        order.refresh_from_db()
        self.assertEqual(order.status, 'PENDING')

    def test_achievement_provides_metric_for_correct_frontend_units(self):
        Achievement.objects.create(code='closure-amount', title='消费成就', metric='amount', target=10000)
        rows = self.ok(self.login(self.boss).get('/api/users/achievements/'))
        item = next(row for row in rows if row['code'] == 'closure-amount')
        self.assertEqual(item['metric'], 'amount')
        self.assertEqual(item['target'], 10000)

    def test_wallet_income_covers_history_and_pagination_has_no_missing_rows(self):
        wallet = get_wallet(account=self.accounts[self.provider.pk])
        for index in range(55):
            Transaction.objects.create(wallet=wallet, amount=100, tx_type='INCOME',
                                       balance_before=index * 100, balance_after=(index + 1) * 100)
        Transaction.objects.create(wallet=wallet, amount=999, tx_type='INCOME', status='FAILED')
        Transaction.objects.create(wallet=wallet, amount=888, tx_type='TOPUP')
        first = self.ok(self.provider_client.get('/api/wallet/transactions/?page_size=50'))
        second = self.ok(self.provider_client.get('/api/wallet/transactions/?page_size=50&page=2'))
        self.assertEqual(first['total_income'], 5500)
        self.assertEqual(second['total_income'], 5500)
        ids = [item['id'] for item in first['transactions'] + second['transactions']]
        self.assertEqual(len(set(ids)), 57)
        self.assertEqual(len(ids), 57)

    def test_provider_support_card_has_own_account_reference(self):
        from support.models import SupportContactCard
        SupportContactCard.objects.create(name='充值客服', wechat_id='club-support', sort_order=0)
        data = self.ok(self.provider_client.get('/api/support/contact-card/'))
        self.assertEqual(data['customer_reference'], self.accounts[self.provider.pk].account_no)
        self.assertEqual(data['wechat_id'], 'club-support')
