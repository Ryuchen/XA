"""Use real row locks to arbitrate final report approval against duplicate approval/refund."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import ClubOperationConfig
from orders.models import Order
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from orders.tests.test_release_flow import screenshot, settlement_time
from support.models import SupportContactCard
from wallet.models import ProviderReport, Transaction, Wallet
from wallet.services import get_wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True)
@skipUnlessDBFeature('has_select_for_update')
class ReportSettlementConcurrencyTest(TransactionTestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        self.enterContext(patch('console.views_orders.notify_order_update'))
        suffix = uuid4().hex
        self.boss = make_user()
        self.provider = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        admin = make_console_user(['wallet:recharge', 'order:refund', 'report:audit'])
        accounts = {user.pk: get_or_create_account_for_legacy_user(user) for user in (self.boss, self.provider, admin)}
        membership = admin.admin_membership
        membership.account = accounts[admin.pk]
        membership.save(update_fields=['account'])
        profile = self.provider.escort_profile
        profile.account = accounts[self.provider.pk]
        profile.save(update_fields=['account'])
        provider_account = accounts[self.provider.pk]
        provider_account.openid = f'report-concurrency-{suffix}'
        provider_account.is_openid_bound = True
        provider_account.save(update_fields=['openid', 'is_openid_bound'])
        get_wallet(user=self.provider, account=provider_account)
        tokens = {user.pk: issue_account_tokens(accounts[user.pk])[0] for user in (self.boss, self.provider, admin)}
        self.token = tokens[admin.pk]

        def post_ok(user, path, payload=None, *, format='json'):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + tokens[user.pk])
            response = client.post(path, payload or {}, format=format)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data.get('data')

        service = make_service(price=10000, commission_rate=20)
        ClubOperationConfig.objects.get_or_create(pk=1)
        card = SupportContactCard.objects.create(
            name='负责客服',
            staff_account=accounts[admin.pk],
            wecom_corp_id='wwtest',
            wecom_service_url='https://work.weixin.qq.com/kfid/kf-test',
        )
        post_ok(
            admin,
            '/api/admin/wallets/recharge/',
            {
                'account_id': accounts[self.boss.pk].pk,
                'amount': 100000,
                'gift_amount': 0,
                'trade_no': f'race-receipt-{suffix}',
                'proof_image': screenshot(),
                'client_request_id': f'race-recharge-{suffix}',
            },
            format='multipart',
        )
        order_data = post_ok(
            self.boss,
            '/api/orders/create/',
            {
                'service_id': service.pk,
                'provider_id': provider_account.pk,
                'support_contact_id': card.pk,
                'client_request_id': f'race-order-{suffix}',
            },
        )
        self.order = Order.objects.get(pk=order_data['id'])
        post_ok(
            self.provider,
            f'/api/orders/orders/{self.order.pk}/start/',
            {'entry_image': screenshot()},
            format='multipart',
        )
        post_ok(
            self.provider,
            f'/api/orders/orders/{self.order.pk}/complete/',
            {'completion_image': screenshot()},
            format='multipart',
        )
        self.report = ProviderReport.objects.get(order=self.order, provider=self.provider)
        post_ok(
            self.provider,
            f'/api/wallet/reports/{self.report.pk}/images/',
            {'kind': 'RESULT', 'image': screenshot()},
            format='multipart',
        )
        post_ok(self.provider, f'/api/wallet/reports/{self.report.pk}/submit/')
        self.order.refresh_from_db()
        self.report.refresh_from_db()

    def race(self, requests, *, both_success_allowed=False):
        barrier = Barrier(2)

        def send(item):
            close_old_connections()
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + self.token)
                barrier.wait(timeout=5)
                return client.post(item[0], item[1], format='json').data
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(send, requests, timeout=20))
        codes = sorted(row['code'] for row in results)
        self.assertIn(codes, ([0,0],[0,400]) if both_success_allowed else ([0,400],), results)
        self.order.refresh_from_db()

    def test_simultaneous_approvals_only_credit_income_once(self):
        request = (f'/api/admin/reports/{self.report.pk}/approve/', {})
        self.race([request, request])
        self.assertIsNone(self.order.settled_at)
        from engagement.confirmation import process_order
        with settlement_time(timezone.now() + timedelta(hours=73)):
            process_order(self.order.pk)
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.settled_at)
        self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)
        self.assertEqual(Transaction.objects.filter(order=self.order, tx_type='INCOME').count(), 1)

    def test_refund_and_final_approval_cannot_both_move_money(self):
        self.race([
            (f'/api/admin/reports/{self.report.pk}/approve/', {}),
            (f'/api/admin/orders/{self.order.pk}/refund/', {'reason': '并发售后验收'}),
        ], both_success_allowed=True)
        if self.order.settled_at:
            self.assertEqual(self.order.status, Order.Status.COMPLETED)
            self.assertEqual(Wallet.objects.get(user=self.provider).balance, 8000)
            self.assertEqual(Wallet.objects.get(user=self.boss).balance, 90000)
            self.assertFalse(Transaction.objects.filter(order=self.order, tx_type='REFUND').exists())
        else:
            self.assertEqual(self.order.payment_status, Order.PaymentStatus.REFUNDED)
            self.assertEqual(Wallet.objects.get(user=self.provider).balance, 0)
            self.assertEqual(Wallet.objects.get(user=self.boss).balance, 100000)
            self.assertFalse(Transaction.objects.filter(order=self.order, tx_type='INCOME').exists())
