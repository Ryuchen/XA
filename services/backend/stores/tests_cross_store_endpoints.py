"""跨门店令牌与双店隔离验收（A4/A5/B6）。

A4 跨店令牌被门店绑定端点拒绝：把同一业务账号的令牌 store_slug 声明
改成另一门店（等价于令牌从别的门店入口签发），打 /api/orders/create/，
401 且 detail 提示门店不一致；同店令牌正常下单。
A5 跨店令牌被后台充值端点拒绝：admin.esports.club 上跨店令牌
401 信封（ADMIN_LOGIN_INVALID），错误店无充值/钱包/流水写入。
B6 双店隔离：两店各自下单成功，互不串数据；跨店令牌不产生任何写入。

契约依据 docs/development/33-trial-main-flow-interface-contract.md：
envelope code/data/msg；金额 10 单位 = 1 店币；幂等 (account, request_id)；
跨门店 401。
"""
import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import ACCOUNT_TOKEN_KIND, issue_account_tokens
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from wallet.models import IdempotencyKey, RechargeRecord, Transaction
from wallet.services import get_wallet

from .context import resolve_store, store_context
from .tests_hosts import xinan_store


def foreign_store_token(account, store_slug):
    """同一账号、声明为另一门店的令牌（等价于从别的门店入口签发）。"""
    refresh = RefreshToken()
    refresh['token_kind'] = ACCOUNT_TOKEN_KIND
    refresh['account_id'] = account.pk
    refresh['account_type'] = account.account_type
    refresh['business_cycle'] = account.business_cycle
    if account.account_type == 'BOSS':
        refresh['boss_session_generation'] = account.boss_session_generation
    refresh['store_slug'] = store_slug
    refresh['auth_method'] = 'legacy'
    return str(refresh.access_token)


@override_settings(
    LOGIN_OTP_REQUIRED=False,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_DATABASE_ALIASES=('store_b',),
    KOOK_ENABLED=False,
    WECOM_DISPATCH_ENABLED=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
)
class CrossStoreEndpointIsolationTest(TestCase):
    """A4/A5/B6：跨店令牌拒绝 + 双店下单/充值隔离。"""

    databases = {'default', 'store_b'}

    def setUp(self):
        self.first = resolve_store()
        self.second = xinan_store()
        for name in ('_schedule_auto_cancel', 'enqueue_kook_dispatch',
                     'enqueue_wecom_dispatch', 'notify_order_update', '_push_message_safe'):
            patcher = patch(f'orders.views.{name}')
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- 夹具 ----

    def seed_store(self, store, *, service_name):
        """门店库内造老板账号+钱包、陪玩、服务与运营配置，返回令牌。"""
        with store_context(store):
            ClubOperationConfig.objects.get_or_create(pk=1)
            buyer = make_user()
            account = get_or_create_account_for_legacy_user(buyer)
            wallet = get_wallet(account=account, user=buyer)
            wallet.balance = 3_000
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(
                account=account, kind='PREPAID',
                source_key=f'cross-store-{store.slug}-funds', remaining=3_000,
            )
            player = make_provider(deposit_mode='CASH', deposit_paid=40_000,
                                   wechat_avatar_legacy_exempt=True)
            provider = get_or_create_account_for_legacy_user(player)
            provider.openid = f'cross-store-{store.slug}-provider'
            provider.is_openid_bound = True
            provider.save(update_fields=['openid', 'is_openid_bound'])
            profile = player.escort_profile
            profile.account = provider
            profile.save(update_fields=['account'])
            service = make_service(name=service_name, price=1_000)
            token = issue_account_tokens(account)[0]
            return {'store': store, 'account': account, 'provider': provider,
                    'service': service, 'wallet': wallet, 'token': token}

    def order_client(self, store, token):
        host = 'xa.esports.club' if store.slug == 'xinan' else 'sl.esports.club'
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    @staticmethod
    def envelope(response):
        """门店绑定端点的 401 走 DRF 异常外壳，detail 在 errors 里。"""
        if hasattr(response, 'data'):
            return response.data
        return json.loads(response.content)

    # ---- A4 跨店令牌被门店绑定端点拒绝 ----

    def test_a4_cross_store_boss_token_rejected_on_order_create(self):
        for host, foreign_store in ((self.first, self.second), (self.second, self.first)):
            with self.subTest(host=host.slug, foreign=foreign_store.slug):
                seeded = self.seed_store(host, service_name=f'a4-service-{host.slug}')
                foreign = foreign_store_token(seeded['account'], foreign_store.slug)
                client = self.order_client(host, foreign)
                response = client.post('/api/orders/create/', {
                    'client_request_id': f'a4-cross-{host.slug}',
                    'service_id': seeded['service'].pk,
                    'provider_id': seeded['provider'].pk,
                    'expected_amount': 1_000, 'coin_units_per_coin': 10,
                }, format='json')
                self.assertEqual(response.status_code, 401, response.content)
                body = self.envelope(response)
                detail = body.get('detail') or body.get('errors', {}).get('detail') or body.get('msg', '')
                self.assertIn('门店', str(detail))
                with store_context(host):
                    self.assertEqual(Order.objects.count(), 0)
                    self.assertEqual(IdempotencyKey.objects.filter(scope='order.create').count(), 0)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 0)

    def test_a4_same_store_token_accepted_on_order_create(self):
        for store in (self.first, self.second):
            with self.subTest(store=store.slug):
                seeded = self.seed_store(store, service_name=f'a4-same-service-{store.slug}')
                client = self.order_client(store, seeded['token'])
                response = client.post('/api/orders/create/', {
                    'client_request_id': f'a4-same-{store.slug}',
                    'service_id': seeded['service'].pk,
                    'provider_id': seeded['provider'].pk,
                    'expected_amount': 1_000, 'coin_units_per_coin': 10,
                }, format='json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.data['code'], 0)
                self.assertEqual(response.data['data']['payment_status'], 'PAID')
                with store_context(store):
                    self.assertEqual(Order.objects.filter(customer_account=seeded['account']).count(), 1)
                    seeded['wallet'].refresh_from_db()
                    self.assertEqual(seeded['wallet'].balance, 2_000)

    # ---- A5 跨店令牌被后台充值端点拒绝 ----

    def staff_token(self, store, *, username):
        with store_context(store):
            staff = make_console_user(['wallet:recharge'])
            staff.username = username
            staff.save(update_fields=['username'])
            account = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = account
            staff.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]
            return account, token

    def test_a5_cross_store_staff_token_rejected_on_admin_recharge(self):
        # 跨店：在声浪建一名店员（pk=3，因 seed_store 已占 pk=1,2），取令牌把
        # store_slug 声明改成兴安（等价于从兴安入口签发），打 admin.esports.club。
        # 兴安库只有 pk=1,2（BOSS+PROVIDER），pk=3 不存在 → 401。反之亦然。
        # 用 pk=999 的虚构账号声明对方门店，确保目标库一定不存在该 pk。
        for host_store, foreign_slug in ((self.first, 'xinan'), (self.second, 'shenglang')):
            with self.subTest(host=host_store.slug):
                # 构造一个 pk=999 的令牌，声明 foreign_slug。
                refresh = RefreshToken()
                refresh['token_kind'] = ACCOUNT_TOKEN_KIND
                refresh['account_id'] = 999
                refresh['account_type'] = 'STAFF'
                refresh['business_cycle'] = 1
                refresh['store_slug'] = foreign_slug
                refresh['auth_method'] = 'legacy'
                foreign = str(refresh.access_token)
                client = APIClient(HTTP_HOST='admin.esports.club',
                                   HTTP_AUTHORIZATION='Bearer ' + foreign)
                response = client.post('/api/admin/wallets/recharge/', {
                    'account_id': 1, 'amount': 1_000,
                    'trade_no': f'a5-cross-{host_store.slug}',
                    'client_request_id': f'a5-key-{host_store.slug}',
                }, format='multipart')
                self.assertEqual(response.status_code, 401, response.content)
                body = self.envelope(response)
                self.assertEqual(body.get('errorCode'), 'ADMIN_LOGIN_INVALID')
                with store_context(host_store):
                    self.assertEqual(RechargeRecord.objects.count(), 0)
                    self.assertEqual(Transaction.objects.filter(tx_type='TOPUP').count(), 0)

    def test_a5_boss_token_rejected_on_admin_host_before_store_check(self):
        # BOSS 令牌打 admin 主机：_verified_claims 要求 STAFF，先于门店校验 401。
        seeded = self.seed_store(self.first, service_name='a5-admin-service')
        client = APIClient(HTTP_HOST='admin.esports.club',
                           HTTP_AUTHORIZATION='Bearer ' + seeded['token'])
        response = client.post('/api/admin/wallets/recharge/', {
            'account_id': 1, 'amount': 1_000,
            'trade_no': 'a5-boss-on-admin',
            'client_request_id': 'a5-boss-key',
        }, format='multipart')
        self.assertEqual(response.status_code, 401, response.content)
        body = self.envelope(response)
        self.assertEqual(body.get('errorCode'), 'ADMIN_LOGIN_INVALID')

    # ---- B6 双店隔离 ----

    def test_b6_dual_store_orders_post_independently(self):
        first = self.seed_store(self.first, service_name='b6-service-first')
        second = self.seed_store(self.second, service_name='b6-service-second')
        for seeded in (first, second):
            client = self.order_client(seeded['store'], seeded['token'])
            response = client.post('/api/orders/create/', {
                'client_request_id': f"b6-create-{seeded['store'].slug}",
                'service_id': seeded['service'].pk,
                'provider_id': seeded['provider'].pk,
                'expected_amount': 1_000, 'coin_units_per_coin': 10,
            }, format='json')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.data['data']['payment_status'], 'PAID')
        for seeded in (first, second):
            with store_context(seeded['store']):
                self.assertEqual(Order.objects.count(), 1)
                self.assertEqual(list(Transaction.objects.filter(tx_type='PAY')
                    .values_list('amount', 'balance_before', 'balance_after')),
                                 [(-1_000, 3_000, 2_000)])
                seeded['wallet'].refresh_from_db()
                self.assertEqual(seeded['wallet'].balance, 2_000)

    def test_b6_cross_store_token_writes_nothing_in_either_store(self):
        first = self.seed_store(self.first, service_name='b6-isolate-service-first')
        second = self.seed_store(self.second, service_name='b6-isolate-service-second')
        client = self.order_client(self.first, second['token'])
        response = client.post('/api/orders/create/', {
            'client_request_id': 'b6-isolate-cross',
            'service_id': first['service'].pk,
            'provider_id': first['provider'].pk,
            'expected_amount': 1_000, 'coin_units_per_coin': 10,
        }, format='json')
        self.assertEqual(response.status_code, 401, response.content)
        for store in (self.first, self.second):
            with store_context(store):
                self.assertEqual(Order.objects.count(), 0)
                self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 0)
                self.assertEqual(IdempotencyKey.objects.filter(scope='order.create').count(), 0)

    # ---- A4/B6 补齐：店存卡下单与钱包调账端点的跨店拒绝 ----

    @override_settings(PREPAID_CARD_ENABLED=True)
    def test_a4_cross_store_boss_token_rejected_on_store_card_create(self):
        # 跨店 BOSS 令牌打 /api/orders/store-card/create/：
        # StoreMiddleware 先按 host 解析门店，再校验 store_slug 绑定；
        # 令牌声明的 store_slug 与 host 解析出的门店不一致 → 401。
        # 不开 ISOLATED_CONTROL_PLANE（路由会拦截控制库上的门店业务表）。
        for host_store, foreign_store in ((self.first, self.second), (self.second, self.first)):
            with self.subTest(host=host_store.slug, foreign=foreign_store.slug):
                seeded = self.seed_store(host_store, service_name=f'a4-card-service-{host_store.slug}')
                foreign = foreign_store_token(seeded['account'], foreign_store.slug)
                client = self.order_client(host_store, foreign)
                response = client.post('/api/orders/store-card/create/', {
                    'card_id': 1,
                    'service_id': seeded['service'].pk,
                    'provider_id': seeded['provider'].pk,
                    'dispatch_mode': 'BOSS_SELECT',
                    'expected_amount': 1_000,
                    'coin_units_per_coin': 10,
                }, format='json')
                self.assertEqual(response.status_code, 401, response.content)
                body = self.envelope(response)
                detail = body.get('detail') or body.get('errors', {}).get('detail') or body.get('msg', '')
                self.assertIn('门店', str(detail))
                with store_context(host_store):
                    self.assertEqual(Order.objects.count(), 0)
                    self.assertEqual(IdempotencyKey.objects.filter(scope='order.create').count(), 0)
                    self.assertEqual(Transaction.objects.filter(tx_type='PAY').count(), 0)

    def test_a5_cross_store_staff_token_rejected_on_wallet_adjust(self):
        # 跨店 STAFF 令牌打 /api/admin/wallets/{pk}/adjust/：
        # admin_entry.neutral_admin_request 校验令牌 store_slug 与目标门店；
        # 声明 foreign_slug 但 host 是 admin.esports.club（无预选门店）→ 401。
        # pk=999 虚构钱包确保目标库不存在该 pk，401 发生在视图解析前。
        for host_store, foreign_slug in ((self.first, 'xinan'), (self.second, 'shenglang')):
            with self.subTest(host=host_store.slug):
                refresh = RefreshToken()
                refresh['token_kind'] = ACCOUNT_TOKEN_KIND
                refresh['account_id'] = 999
                refresh['account_type'] = 'STAFF'
                refresh['business_cycle'] = 1
                refresh['store_slug'] = foreign_slug
                refresh['auth_method'] = 'legacy'
                foreign = str(refresh.access_token)
                client = APIClient(HTTP_HOST='admin.esports.club',
                                   HTTP_AUTHORIZATION='Bearer ' + foreign)
                response = client.post('/api/admin/wallets/999/adjust/', {
                    'amount': 100,
                    'remark': 'cross-store-adjust-test',
                    'balance_kind': 'PREPAID',
                }, format='json')
                self.assertEqual(response.status_code, 401, response.content)
                body = json.loads(response.content)
                self.assertEqual(body.get('errorCode'), 'ADMIN_LOGIN_INVALID')
                with store_context(host_store):
                    self.assertEqual(Transaction.objects.count(), 0)
