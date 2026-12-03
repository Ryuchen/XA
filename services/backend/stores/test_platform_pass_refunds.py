from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_provider
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, StoreDomain
from stores.platform_auth import issue_tokens
from stores.tests_hosts import xinan_store
from users.models import ProviderPassPurchase, ProviderPassRefund
from wallet.models import Transaction
from wallet.services import get_wallet


@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False, PLATFORM_IDENTITY_ENABLED=True)
class PlatformPassRefundTests(TestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    url = '/api/admin/platform/pass-refund-shortfalls'

    def setUp(self):
        if settings.ISOLATED_CONTROL_PLANE:
            from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

            self.first, self.second = WalletPrecisionAuditTests.make_stores(self)
            self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
            StoreDomain.objects.update_or_create(hostname='xa.esports.club', defaults={'store': self.second, 'active': True})
        else:
            self.first, self.second = resolve_store(), xinan_store()
        self.client = APIClient(HTTP_HOST='admin.esports.club')
        self.finance = PlatformAccount(username='shortfall-finance', phone='13800001111', is_phone_verified=True)
        self.finance.set_password('test-platform-password')
        self.finance.save()
        self.grant = PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug='xinan')
        self.token = issue_tokens(self.finance, 'SMS', self.finance.phone)[0]
        for store, amount in ((self.first, 110), (self.second, 220)):
            with store_context(store):
                self.create_shortfall(amount)

    def create_shortfall(self, amount, *, pk=None):
        provider = make_provider(deposit_mode='EARNINGS')
        account = get_or_create_account_for_legacy_user(provider)
        wallet = get_wallet(account=account, user=provider)
        now = timezone.now()
        payment = Transaction.objects.create(wallet=wallet, tx_type='PASS_PURCHASE', amount=-amount,
                                              balance_before=amount, balance_after=0)
        purchase = ProviderPassPurchase.objects.create(provider=provider, account=account, tier='BRONZE',
            days=1, daily_price=amount, original_amount=amount, paid_amount=amount, transaction=payment,
            starts_at=now + timedelta(hours=1), expires_at=now + timedelta(hours=25))
        returned = Transaction.objects.create(wallet=wallet, tx_type='PASS_PURCHASE', amount=amount,
                                               balance_before=0, balance_after=amount, reversal_of=payment)
        return ProviderPassRefund.objects.create(pk=pk, purchase=purchase, account=account, amount=amount,
            funded_amount=0, shortfall_amount=amount, provider_transaction=returned,
            original_starts_at=purchase.starts_at, original_expires_at=purchase.expires_at)

    def get(self, url=None, token=None, **params):
        return self.client.get(url or self.url, params, HTTP_AUTHORIZATION='Bearer ' + (token or self.token))

    def test_scoped_finance_sees_only_authorized_store_and_audits_reads(self):
        response = self.get()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.data['data']
        self.assertTrue(data['complete'])
        self.assertEqual([row['slug'] for row in data['stores']], ['xinan'])
        self.assertEqual(data['stores'][0]['data'], {'count': 1, 'shortfall_amount': 220, 'shortfall_coin_hundredths': 2200})
        self.assertNotIn('total', data)
        self.assertEqual(self.get(self.url + '/shenglang').status_code, 404)
        detail = self.get(self.url + '/xinan').data['data']
        self.assertEqual((detail['total'], detail['results'][0]['shortfall_amount']), (1, 220))
        self.assertEqual(detail['results'][0]['points_status'], 'NOT_USED')
        self.assertTrue(PlatformAuditEvent.objects.filter(account=self.finance, action='pass_refunds.view_summary').exists())
        self.assertTrue(PlatformAuditEvent.objects.filter(account=self.finance, action='pass_refunds.view_detail',
                                                           target_store_slug='xinan').exists())

    @override_settings(PROVIDER_PASS_POINTS_PAYMENT_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True,
                       PLATFORM_PASS_REPAYMENT_ENABLED=True)
    def test_actual_mixed_payment_refund_separates_coin_shortfall_and_points(self):
        from console.points_redemption_config import save_points_terms
        from engagement.models import MemberProfile, PointLedger
        from engagement.services import config
        from wallet.models import get_platform_wallet
        self.enterContext(override_settings(
            RECEIPT_USAGE_LEDGER_ENABLED=connections[self.second.database_alias].vendor == 'mysql'))
        with store_context(self.second):
            provider = make_provider(deposit_mode='EARNINGS')
            account = get_or_create_account_for_legacy_user(provider)
            profile = provider.escort_profile; profile.account = account; profile.save(update_fields=['account'])
            wallet = get_wallet(account=account, user=provider); wallet.balance = 1000; wallet.save(update_fields=['balance'])
            MemberProfile.objects.create(account=account, points_balance=30000)
            config()
            save_points_terms(group_point_hundredths=10000, group_coin_units=10,
                              max_ratio_basis_points=5000, version=0, audit=lambda *_: None)
            client = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            quote = client.post('/api/users/provider-pass/points-quote/', {'tier': 'BRONZE',
                                'selected_point_hundredths': 20000}, format='json').data['data']
            result = client.post('/api/users/provider-pass/', {'tier': 'BRONZE', 'days': 1,
                'points_quote_token': quote['quote_token'], 'client_request_id': 'finance-points-pass'}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            purchase = ProviderPassPurchase.objects.get(account=account)
            now = timezone.now(); purchase.starts_at = now + timedelta(hours=1); purchase.expires_at = now + timedelta(hours=25)
            purchase.save(update_fields=['starts_at', 'expires_at'])
            profile.pass_tier, profile.pass_expires_at = purchase.tier, purchase.expires_at
            profile.save(update_fields=['pass_tier', 'pass_expires_at'])
            shop = get_platform_wallet()
            wallet.refresh_from_db()
            wallet.balance *= 10
            wallet.coin_units_per_coin = shop.coin_units_per_coin = 100
            shop.balance = 1001
            wallet.save(update_fields=['balance', 'coin_units_per_coin'])
            shop.save(update_fields=['balance', 'coin_units_per_coin'])
            response = client.post(f'/api/users/provider-pass/{purchase.pk}/refund/',
                                   {'client_request_id': 'finance-points-refund'}, format='json')
            self.assertEqual(response.data['code'], 0, response.data)
            refund = ProviderPassRefund.objects.get(purchase=purchase)
            refund_id, return_id = refund.pk, refund.points_return_ledger_id
            store_debit_id = refund.shop_transaction_id
        summary = self.get().data['data']['stores'][0]['data']
        self.assertEqual((summary['count'], summary['shortfall_amount'], summary['shortfall_coin_hundredths']),
                         (2, 299, 2999))
        data = self.get(self.url + '/xinan').data['data']
        row = next(row for row in data['results'] if row['refund_id'] == refund_id)
        self.assertEqual((row['refund_amount'], row['shortfall_amount'], row['point_discount_amount'],
                          row['points_redeemed'], row['points_returned'], row['points_status']),
                         (180, 79, 20, 20000, 20000, 'VERIFIED'))
        self.assertEqual((row['funded_coin_hundredths'], row['shortfall_coin_hundredths']), (1001, 799))

        from users.models import PassRefundRepaymentAllocation

        url = '/api/admin/platform/pass-refund-repayments/xinan/'
        auth = {'HTTP_AUTHORIZATION': 'Bearer ' + self.token}
        cash = self.client.post(url + 'register', {'request_id': str(uuid4()), 'external_reference': 'tail-receipt',
            'amount': 80, 'received_at': timezone.now().isoformat(), 'evidence': '隔离到账证据'}, format='json', **auth)
        self.assertEqual(cash.status_code, 200, cash.data)
        claim = url + cash.data['data']['claim_id'] + '/'
        verified = self.client.post(claim + 'verify', {'request_id': str(uuid4())}, format='json', **auth)
        self.assertEqual(verified.status_code, 200, verified.data)
        with store_context(self.second):
            ProviderPassRefund.objects.filter(pk=refund_id).update(funded_tail_hundredths=0, shortfall_amount=80)
        damaged = self.client.post(claim + 'allocate', {'request_id': str(uuid4()), 'refund_id': refund_id, 'amount': 80},
                                    format='json', **auth)
        self.assertEqual(damaged.status_code, 409, damaged.data)
        self.assertEqual(self.client.get(url + 'reconciliation', **auth).data['data']['status'], 'REVIEW')
        self.assertEqual(self.get(self.url + '/xinan').status_code, 503)
        self.assertEqual(self.get().data['data']['stores'][0]['status'], 'UNAVAILABLE')
        with store_context(self.second):
            ledger_ids = [refund.provider_transaction_id, store_debit_id]
            Transaction.objects.filter(pk__in=ledger_ids).update(coin_units_per_coin=10)
        self.assertEqual(self.get().data['data']['stores'][0]['status'], 'UNAVAILABLE')
        with store_context(self.second):
            Transaction.objects.filter(pk__in=ledger_ids).update(coin_units_per_coin=100)
            ProviderPassRefund.objects.filter(pk=refund_id).update(funded_amount=0, shortfall_amount=180, shop_transaction=None)
        self.assertEqual(self.client.get(url + 'reconciliation', **auth).data['data']['status'], 'REVIEW')
        with store_context(self.second):
            ProviderPassRefund.objects.filter(pk=refund_id).update(funded_amount=100, shop_transaction_id=store_debit_id,
                                                               funded_tail_hundredths=1, shortfall_amount=79)
        over = self.client.post(claim + 'allocate', {'request_id': str(uuid4()), 'refund_id': refund_id, 'amount': 80},
                                format='json', **auth)
        self.assertEqual(over.status_code, 409, over.data)
        allocation = {'request_id': str(uuid4()), 'refund_id': refund_id, 'amount': 79}
        result = self.client.post(claim + 'allocate', allocation, format='json', **auth)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.client.post(claim + 'allocate', allocation, format='json', **auth).data, result.data)
        reconciliation = self.client.get(url + 'reconciliation', **auth).data['data']
        self.assertEqual(reconciliation['status'], 'OK')
        remaining = next(item for item in reconciliation['refunds'] if item['refund_id'] == refund_id)
        self.assertEqual((remaining['remaining_amount'], remaining['remaining_coin_hundredths']), (0, 9))
        self.assertEqual(reconciliation['claims'][0]['receipt']['unallocated_amount'], 1)
        from stores.closure_obligations import closure_obligation_readiness

        with store_context(self.second):
            self.assertIn({
                'code': 'PASS_REFUND_REPAYMENT_OUTSTANDING', 'resource': 'provider_pass_refund',
                'reference': f'provider_pass_refund:{refund_id}',
            }, closure_obligation_readiness(self.second)['blockers'])
        with store_context(self.second):
            self.assertEqual(PassRefundRepaymentAllocation.objects.filter(refund_id=refund_id).count(), 1)
            ProviderPassRefund.objects.filter(pk=refund_id).update(funded_tail_hundredths=0, shortfall_amount=80)
        replay = self.client.post(claim + 'allocate', allocation, format='json', **auth)
        self.assertEqual((replay.status_code, replay.data['errorCode']), (409, 'REPAYMENT_REVIEW'))
        with store_context(self.second):
            ProviderPassRefund.objects.filter(pk=refund_id).update(funded_tail_hundredths=1, shortfall_amount=79)
            PointLedger.objects.filter(pk=return_id).update(amount=19999)
        data = self.get(self.url + '/xinan').data['data']
        self.assertEqual(next(row for row in data['results'] if row['refund_id'] == refund_id)['points_status'], 'REVIEW')

    def test_super_admin_reads_both_currencies_without_combining_amounts(self):
        PlatformRoleGrant.objects.create(account=self.finance, role='SUPER_ADMIN', scope_slug='*')
        rows = self.get().data['data']['stores']
        self.assertEqual({row['slug']: row['data']['shortfall_amount'] for row in rows},
                         {'shenglang': 110, 'xinan': 220})
        self.assertEqual({row['slug']: row['currency_name'] for row in rows}['xinan'], '星辉')

    def test_unavailable_and_disabled_stores_are_not_misreported_as_zero(self):
        self.second.status = 'DISABLED'
        self.second.save(update_fields=['status'])
        self.assertEqual(self.get().data['data']['stores'][0]['data']['shortfall_amount'], 220)
        with patch('stores.platform_pass_refunds._store_summary', side_effect=DatabaseError('offline')):
            data = self.get().data['data']
        self.assertFalse(data['complete'])
        self.assertEqual((data['stores'][0]['status'], data['stores'][0]['data']), ('UNAVAILABLE', None))
        with patch('stores.platform_pass_refunds.detail', side_effect=DatabaseError('offline')):
            self.assertEqual(self.get(self.url + '/xinan').status_code, 503)

    def test_revoked_scope_and_store_tokens_cannot_access_platform_data(self):
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug='shenglang')
        self.grant.is_active = False
        self.grant.save(update_fields=['is_active'])
        self.assertEqual([row['slug'] for row in self.get().data['data']['stores']], ['shenglang'])
        self.assertEqual(self.get(self.url + '/xinan').status_code, 404)
        with store_context(self.first):
            user = make_provider()
            account = get_or_create_account_for_legacy_user(user)
            token = issue_account_tokens(account)[0]
        self.assertEqual(self.get(token=token).status_code, 401)

    def test_invalid_page_is_rejected_and_details_are_paginated(self):
        self.assertEqual(self.get(self.url + '/xinan', page='0').status_code, 400)
        self.assertEqual(self.get(self.url + '/xinan', page='bad').status_code, 400)
        data = self.get(self.url + '/xinan', page='2').data['data']
        self.assertEqual((data['page'], data['total'], data['results']), (2, 1, []))
