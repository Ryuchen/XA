from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from coupons.models import Coupon, UserCoupon, VipMonthlyCouponGrant
from engagement.models import MemberProfile, VipTier
from orders.tests.factories import make_boss_type
from stores.context import store_context
from stores.models import StoreDomain
from wallet.models import Wallet, WalletBookWriteGate
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
                   LEGACY_FORCE_AUTH_COMPAT=False)
class CouponWalletCutoverTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    path = '/api/coupons/mine/'

    def setUp(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.left, self.right = WalletPrecisionAuditTests.make_stores(self)
        self.hosts = {self.left.slug: 'sl.esports.club', self.right.slug: 'xa.esports.club'}
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=list(self.hosts.values())))

    def owner(self, store):
        host = self.hosts[store.slug]
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        with store_context(store):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            tier = VipTier.objects.create(level=2, boss_type=make_boss_type(), recharge_threshold=100,
                                         monthly_coupon_count=2, monthly_discount=80, benefits={'issuance': {}})
            owner = ClubAccount.objects.create_account(pk=63041, username='coupon-cutover-owner', account_type='BOSS',
                                                       boss_type=tier.boss_type)
            coupon = Coupon.objects.create(name='原有折扣券', discount_type='RATE', discount_rate=91, amount=0,
                                           threshold=57, is_public=False)
            original = UserCoupon.objects.create(account=owner, coupon=coupon, business_cycle=owner.business_cycle)
            token, _ = issue_account_tokens(owner)
            return owner, original, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def mine(self, client, **query):
        response = client.get(self.path, query)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def test_coupon_list_reads_existing_rights_while_paused_and_issues_once_after_cutover(self):
        owner, original, client = self.owner(self.left)
        other, right_original, right_client = self.owner(self.right)
        with store_context(self.left):
            self.assertTrue(pause_wallet_writes('coupon-list-pause'))
            self.assertEqual([row['id'] for row in self.mine(client)], [original.pk])
            self.assertEqual([row['id'] for row in self.mine(client, usable=1)], [original.pk])
            self.assertFalse(Wallet.objects.filter(account=owner).exists())
            self.assertFalse(MemberProfile.objects.filter(account=owner).exists())
            self.assertFalse(VipMonthlyCouponGrant.objects.filter(account=owner).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='coupon-list-pause')['changed'])
            self.assertEqual([row['id'] for row in self.mine(client)], [original.pk])

        with store_context(self.right):
            right = {row['id']: row for row in self.mine(right_client)}
            self.assertEqual(right[right_original.pk]['discount_rate'], 91)
            self.assertEqual(len(right), 3)
            self.assertEqual(Wallet.objects.get(account=other).coin_units_per_coin, 10)

        with store_context(self.left):
            self.assertTrue(resume_wallet_writes('coupon-list-pause', expected_coin_units=100))
            new = {row['id']: row for row in self.mine(client)}
            self.assertEqual(new[original.pk]['discount_rate'], 91)
            self.assertEqual(len(new), 3)
            self.assertEqual({row['discount_rate'] for pk, row in new.items() if pk != original.pk}, {80})
            self.assertEqual({row['id'] for row in self.mine(client)}, set(new))
            self.assertEqual(VipMonthlyCouponGrant.objects.get(account=owner).issued_count, 2)
            self.assertEqual(Wallet.objects.get(account=owner).coin_units_per_coin, 100)
