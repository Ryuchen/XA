"""H5 checkout admission with verified contracts and actual store-wallet receipts."""
from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.grab_config import save_grab_window
from coupons.models import Coupon, UserCoupon
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from wallet.models import IdempotencyKey, Transaction, Wallet
from wallet.services import get_wallet

from .context import resolve_store, store_context
from .models import PlatformAccount, PlatformRoleGrant, Store
from .platform_auth import issue_tokens

CURRENT = '/api/stores/current/'
CREATE = '/api/orders/create/'
BOSS_ID = 806421
REQUEST_ID = 'h5-order-shared-request'


@override_settings(
    H5_ORDER_ENTITLEMENT_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'], STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', GRAB_SINGLE_WINDOW_ENABLED=True,
    GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
)
class H5OrderEntitlementTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        self.now = timezone.now()
        self.end = self.now + timedelta(minutes=3)
        first_alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
        self.first, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '合成声浪', 'entity_prefix': 'SL', 'database_alias': first_alias,
            'status': Store.Status.ACTIVE, 'initialized_at': self.now,
        })
        self.second = Store.objects.create(slug='xinan', name='合成兴安', entity_prefix='XA',
            database_alias='store_b', status=Store.Status.ACTIVE, initialized_at=self.now)
        actor = PlatformAccount.objects.create(username='h5-order-contract-reviewer',
                                               phone='13800008319', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role='SUPER_ADMIN', scope_slug='*')
        token = issue_tokens(actor, 'SMS', actor.phone)[0]
        self.platform = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def prepare_boss(self, store, host, balance, price=1000):
        with store_context(store):
            ClubOperationConfig.objects.get_or_create(pk=1)
            save_grab_window(30, 0, lambda *args: None)
            user = make_user()
            ClubAccount.objects.create_account(id=BOSS_ID, username=user.username, account_type='BOSS')
            buyer = get_or_create_account_for_legacy_user(user)
            self.assertEqual(buyer.pk, BOSS_ID)
            wallet = get_wallet(account=buyer, user=user)
            wallet.balance = balance
            wallet.save(update_fields=['balance'])
            PointFundingLot.objects.create(account=buyer, kind='PREPAID', source_key='h5-order-wallet', remaining=balance)
            player = make_provider(deposit_mode='CASH', deposit_paid=40000)
            provider = get_or_create_account_for_legacy_user(player)
            player.escort_profile.account = provider
            player.escort_profile.save(update_fields=['account'])
            service = make_service(price=price)
            token = issue_account_tokens(buyer)[0]
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token), {
            'client_request_id': REQUEST_ID, 'service_id': service.pk, 'provider_id': provider.pk,
            'expected_amount': price, 'coin_units_per_coin': 10,
        }

    def open_contract(self, store, *, paid_fen=10000, end=None):
        end = end or self.end
        path = f'/api/admin/platform/saas/modules/{store.slug}/h5-contracts'
        quoted = self.ok(self.platform.post(path, {
            'client_request_id': 'h5-order-quote', 'contract_number': 'H5-QA-NEW-ORDER',
            'contract_version': 1, 'amount_due_fen': 10000,
            'starts_at': (end - timedelta(days=365)).isoformat(), 'ends_at': end.isoformat(),
        }, format='json'), 201)
        self.assertIsNone(quoted['result']['authorization'])
        contract = quoted['result']['contract']['id']
        received = self.ok(self.platform.post(f'{path}/{contract}/receipts', {
            'client_request_id': 'h5-order-contract-payment', 'amount_fen': paid_fen,
            'received_at': (self.now - timedelta(minutes=1)).isoformat(),
            'evidence_ref': f'qa-clearing:h5-order-{store.slug}',
            'evidence_sha256': sha256(f'isolated H5 payment for {store.slug}'.encode()).hexdigest(),
        }, format='json'), 201)
        self.assertEqual(bool(received['result']['authorization']), paid_fen == 10000)

    def entitlement(self, client):
        response = client.get(CURRENT)
        data = self.ok(response)
        self.assertEqual(response['Cache-Control'], 'no-store')
        return data['boss_h5']['entitlement']

    def assert_replay(self, client, payload, committed):
        replay = client.post(CREATE, payload, format='json')
        self.assertEqual(replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', replay.data)
        self.assertEqual(replay.data['fundResult'], committed)
        resolved = self.ok(client.post(CREATE + 'resolve/', {
            'client_request_id': payload['client_request_id'], 'payload': payload,
        }, format='json'))
        self.assertEqual(resolved, {'status': 'COMMITTED', 'fundResult': committed})

    def assert_funds(self, store, balance, payments):
        with store_context(store):
            wallet = Wallet.objects.get(account_id=BOSS_ID)
            self.assertEqual(wallet.balance, balance)
            self.assertEqual(list(Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.PAY)
                .order_by('pk').values_list('amount', 'balance_before', 'balance_after')), payments)
            self.assertEqual(Order.objects.filter(customer_account_id=BOSS_ID).count(), len(payments))

    def test_unpurchased_and_underpaid_contract_block_boss_and_preserve_store_staff_dispatch(self):
        boss, payload = self.prepare_boss(self.first, 'sl.esports.club', 4000)
        current = APIClient(HTTP_HOST='sl.esports.club')
        self.assertEqual(self.entitlement(current), {
            'status': 'NOT_PURCHASED', 'can_create_order': False, 'can_customize': False,
        })
        denied = boss.post(CREATE, payload, format='json')
        self.assertEqual((denied.status_code, denied.data['errorCode']), (403, 'H5_ORDER_NOT_ALLOWED'))
        self.open_contract(self.first, paid_fen=5000)
        self.assertEqual(self.entitlement(boss)['status'], 'NOT_PURCHASED')
        rejected = boss.post(CREATE, {**payload, 'dispatch_route': 'STAFF'}, format='json')
        self.assertEqual(rejected.status_code, 403, rejected.data)
        self.assertEqual(rejected.data['errorCode'], 'H5_ORDER_NOT_ALLOWED')
        self.assert_funds(self.first, 4000, [])

        with store_context(self.first):
            user = make_console_user(['order:dispatch', 'order:view'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(staff)[0]
            self.assertFalse(IdempotencyKey.objects.filter(account_id=BOSS_ID).exists())
        console = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        with override_settings(
            GRAB_COMMITTED_OPENING_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
        ):
            order = self.ok(console.post('/api/admin/orders/dispatch/', {
                'customer_id': BOSS_ID, 'service_id': payload['service_id'], 'client_request_id': 'h5-qa-staff-order',
                'expected_amount': 1000, 'coin_units_per_coin': 10,
            }, format='json'))
        self.assertEqual(order['payment_status'], 'PAID')
        self.assert_funds(self.first, 3000, [(-1000, 4000, 3000)])

    def test_expiry_preserves_local_receipt_and_does_not_affect_neighbor_with_same_request_number(self):
        boss, payload = self.prepare_boss(self.first, 'sl.esports.club', 4000)
        neighbor, other_payload = self.prepare_boss(self.second, 'xa.esports.club', 7000, price=1200)
        self.open_contract(self.first)
        self.open_contract(self.second, end=self.end + timedelta(days=2))
        entitlement = self.entitlement(boss)
        self.assertEqual(entitlement, {'status': 'ACTIVE', 'can_create_order': True, 'can_customize': True,
            'starts_at': (self.end - timedelta(days=365)).isoformat(), 'ends_at': self.end.isoformat()})
        placed = boss.post(CREATE, payload, format='json')
        first_order = self.ok(placed)
        self.assertEqual(first_order['payment_status'], 'PAID')
        with store_context(self.first):
            coupon = Coupon.objects.create(name='已取得优惠券', discount_type='DIRECT', amount=100)
            owned_id = UserCoupon.objects.create(coupon=coupon, account_id=BOSS_ID).pk

        with patch('django.utils.timezone.now', return_value=self.end):
            state = self.entitlement(boss)
            self.assertEqual((state['status'], state['can_create_order']), ('EXPIRED', False))
            self.assert_replay(boss, payload, placed.data)
            changed = boss.post(CREATE, {**payload, 'remark': 'changed body'}, format='json')
            self.assertEqual(changed.data.get('errorCode'), 'REQUEST_ID_CONFLICT', changed.data)
            rejected = boss.post(CREATE, {**payload, 'client_request_id': 'h5-new-at-expiry'}, format='json')
            self.assertEqual((rejected.status_code, rejected.data['errorCode']), (403, 'H5_ORDER_NOT_ALLOWED'))
            order_path = f"/api/orders/orders/{first_order['id']}/"
            self.assertEqual(self.ok(boss.get(order_path))['payment_status'], 'PAID')
            self.assertEqual(self.ok(boss.get('/api/wallet/info/'))['balance'], 3000)
            self.assertIn(owned_id, [item['id'] for item in self.ok(boss.get('/api/coupons/mine/'))])
            self.ok(boss.get(order_path + 'aftersale/'))

            other_placed = neighbor.post(CREATE, other_payload, format='json')
            second_order = self.ok(other_placed)
            self.assertEqual(second_order['amount'], 1200)
            self.assert_replay(neighbor, other_payload, other_placed.data)
            self.assertEqual(boss.post(CREATE, payload, format='json', HTTP_HOST='xa.esports.club').status_code, 401)

        for store, balance, debit in (
                (self.first, 3000, (-1000, 4000, 3000)), (self.second, 5800, (-1200, 7000, 5800))):
            self.assert_funds(store, balance, [debit])
            with store_context(store):
                self.assertEqual(list(IdempotencyKey.objects.filter(account_id=BOSS_ID, scope='order.create')
                    .values_list('request_id', flat=True)), [REQUEST_ID])

    def test_expiry_after_wallet_lock_rolls_back_new_order(self):
        boss, payload = self.prepare_boss(self.first, 'sl.esports.club', 4000)
        self.open_contract(self.first)
        now = self.end - timedelta(seconds=1)

        def lock_wallet_at_expiry(**kwargs):
            nonlocal now
            wallet = get_wallet(**kwargs)
            if kwargs.get('for_update') and wallet.account_id == BOSS_ID:
                now = self.end
            return wallet

        with (patch('django.utils.timezone.now', side_effect=lambda: now),
              patch('orders.views.get_wallet', side_effect=lock_wallet_at_expiry)):
            self.assertTrue(self.entitlement(boss)['can_create_order'])
            rejected = boss.post(CREATE, payload, format='json')
        self.assertEqual(now, self.end)
        self.assertEqual((rejected.status_code, rejected.data['errorCode']), (403, 'H5_ORDER_NOT_ALLOWED'))
        self.assert_funds(self.first, 4000, [])
        with store_context(self.first):
            self.assertFalse(IdempotencyKey.objects.filter(account_id=BOSS_ID).exists())

    def test_control_sql_failure_preserves_routed_store_and_original_payment(self):
        if not settings.ISOLATED_CONTROL_PLANE:
            self.skipTest('requires separate control and business databases')
        boss, payload = self.prepare_boss(self.first, 'sl.esports.club', 4000)
        self.open_contract(self.first)
        placed = boss.post(CREATE, payload, format='json')
        order = self.ok(placed)
        resolve_store(self.first.slug)

        def unavailable(_execute, _sql, _params, _many, _context):
            raise DatabaseError('synthetic control SQL outage')

        retry = {**payload, 'client_request_id': 'h5-order-during-outage'}
        with connections['default'].execute_wrapper(unavailable):
            now = self.ok(boss.get(CURRENT))
            self.assertEqual(now['slug'], self.first.slug)
            self.assertEqual(now['boss_h5'], {'entitlement': None, 'errorCode': 'H5_ENTITLEMENT_UNAVAILABLE'})
            self.assert_replay(boss, payload, placed.data)
            rejected = boss.post(CREATE, retry, format='json')
            self.assertEqual((rejected.status_code, rejected.data['errorCode']), (503, 'H5_ENTITLEMENT_UNAVAILABLE'))
            detail = self.ok(boss.get(f"/api/orders/orders/{order['id']}/"))
            self.assertEqual(detail['payment_status'], 'PAID')
            self.assertEqual(self.ok(boss.get('/api/wallet/info/'))['balance'], 3000)
            self.assert_funds(self.first, 3000, [(-1000, 4000, 3000)])

        self.assertTrue(self.entitlement(boss)['can_create_order'])
        recovered = boss.post(CREATE, retry, format='json')
        self.ok(recovered)
        self.assert_replay(boss, retry, recovered.data)
        self.assert_funds(self.first, 2000, [(-1000, 4000, 3000), (-1000, 3000, 2000)])
