from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from coupons.benefits import grant_periodic
from coupons.models import Coupon, UserCoupon, VipMonthlyCouponGrant, VipMonthlyCutover
from engagement.models import ClubOperationConfig, ConsumptionConfirmation, PointFundingLot, VipTier
from engagement.refunds import reverse_refund_benefits
from engagement.services import config, update_vip
from orders.models import Order, OrderRefund
from orders.tests import test_gift_basket as gift_fixture
from orders.tests.factories import make_boss_type, make_console_user, make_order, make_service, make_user
from stores.db import transaction
from wallet.models import Transaction, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import get_wallet


@override_settings(VIP_TERMS_FREEZE_ENABLED=True, VIP_MONTHLY_DECISIONS_ENABLED=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class VipGradeChangeTermsTest(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.account = get_or_create_account_for_legacy_user(self.user)
        self.old_safe = make_service(name='旧安全箱', price=10000, benefit_kind='SAFEBOX_33', platform='PC')
        self.new_safe = make_service(name='新安全箱', price=10000, benefit_kind='SAFEBOX_33', platform='PC')
        self.low = VipTier.objects.create(level=2, boss_type=make_boss_type(), recharge_threshold=100,
            monthly_coupon_count=1, monthly_discount=80, season_discount=70, safe_box_service_ids=[self.old_safe.pk])
        self.high = VipTier.objects.create(level=3, boss_type=make_boss_type(), recharge_threshold=900,
            monthly_coupon_count=2, monthly_discount=60, season_discount=60, safe_box_service_ids=[self.old_safe.pk])
        config()
        VipMonthlyCutover.objects.create(activated_at=timezone.now() - timedelta(minutes=1),
            platform_actor_id='test', operation_id='grade-terms')

    def issue_at(self, tier):
        self.account.boss_type = tier.boss_type
        self.account.save(update_fields=['boss_type'])
        grant_periodic(self.account)
        self.monthly = UserCoupon.objects.filter(account=self.account, coupon__grant_key__startswith='vip-month:').order_by('pk').first()
        self.safe = UserCoupon.objects.get(account=self.account, coupon__grant_key__startswith='vip-safe:')

    def confirmed_order(self, amount):
        order = make_order(self.user, customer_account=self.account, amount=amount, status='COMPLETED',
                           payment_status='PAID')
        ConsumptionConfirmation.objects.create(order=order, account=self.account,
            business_cycle=self.account.business_cycle, amount=amount)
        return order

    def test_upgrade_preserves_monthly_rate_current_before_upgrade(self):
        self.issue_at(self.low)
        self.low.monthly_discount = 90; self.low.save(update_fields=['monthly_discount'])
        self.confirmed_order(1000)
        with patch('engagement.tasks.enqueue_broadcast'):
            update_vip(self.account)
        self.account.refresh_from_db(); self.monthly.refresh_from_db(); self.monthly.coupon.refresh_from_db()
        self.assertEqual(self.account.boss_type_id, self.high.boss_type_id)

        self.assertEqual((self.monthly.coupon.discount_rate, self.monthly.vip_terms_locked_by_downgrade), (90, True))
        self.assertEqual(UserCoupon.objects.filter(account=self.account, coupon__grant_key__startswith='vip-month:').count(), 1)
        self.assertTrue(VipMonthlyCouponGrant.objects.get(account=self.account).terms_frozen)

    def test_refund_downgrade_materializes_current_monthly_and_safe_terms(self):
        self.issue_at(self.high)
        self.high.monthly_discount = 75; self.high.season_discount = 50
        self.high.safe_box_service_ids = [self.new_safe.pk]
        self.high.save(update_fields=['monthly_discount', 'season_discount', 'safe_box_service_ids'])
        order = self.confirmed_order(1000)
        with transaction.atomic():
            ClubOperationConfig.objects.select_for_update().get(pk=1)
            refund = OrderRefund.objects.create(order=order, amount=500, reason='隔离部分退款')
            order.payment_status = 'PARTIALLY_REFUNDED'; order.save(update_fields=['payment_status'])
            effects = reverse_refund_benefits(order, refund, None)
        self.account.refresh_from_db(); self.monthly.refresh_from_db(); self.safe.refresh_from_db()
        self.monthly.coupon.refresh_from_db(); self.safe.coupon.refresh_from_db()
        self.assertEqual(self.account.boss_type_id, self.low.boss_type_id)
        self.assertEqual((self.monthly.coupon.discount_rate, self.safe.coupon.discount_rate,
                          self.safe.coupon.service_ids), (75, 50, [self.new_safe.pk]))
        self.assertTrue(self.monthly.vip_terms_locked_by_downgrade)
        self.assertTrue(self.safe.vip_terms_locked_by_downgrade)
        self.assertTrue(effects['vip_rights_preserved'])

    def test_another_accounts_unverifiable_coupon_does_not_block_upgrade(self):
        self.issue_at(self.low)
        other = get_or_create_account_for_legacy_user(make_user())
        coupon = Coupon.objects.create(name='其他老板的无效券', grant_key='vip-month:999:1:2026-11:0:0',
                                      discount_type='RATE', discount_rate=80, amount=1)
        UserCoupon.objects.create(account=other, coupon=coupon, business_cycle=other.business_cycle)
        self.confirmed_order(1000)
        with patch('engagement.tasks.enqueue_broadcast'):
            update_vip(self.account)
        self.account.refresh_from_db()
        self.assertEqual(self.account.boss_type_id, self.high.boss_type_id)

    def test_downgrade_does_not_reprice_previously_used_coupon(self):
        self.issue_at(self.high)
        self.monthly.status = 'USED'
        self.monthly.vip_terms_locked_by_downgrade = True
        self.monthly.save(update_fields=['status', 'vip_terms_locked_by_downgrade'])
        self.high.monthly_discount = 75; self.high.save(update_fields=['monthly_discount'])
        order = self.confirmed_order(1000)
        with transaction.atomic():
            ClubOperationConfig.objects.select_for_update().get(pk=1)
            refund = OrderRefund.objects.create(order=order, amount=500, reason='隔离部分退款')
            order.payment_status = 'PARTIALLY_REFUNDED'; order.save(update_fields=['payment_status'])
            reverse_refund_benefits(order, refund, None)
        self.monthly.refresh_from_db(); self.monthly.coupon.refresh_from_db()
        self.assertEqual((self.monthly.status, self.monthly.coupon.discount_rate), ('USED', 60))

    def test_unverifiable_shared_coupon_rolls_back_downgrade(self):
        self.issue_at(self.high)
        other = get_or_create_account_for_legacy_user(make_user())
        UserCoupon.objects.create(account=other, coupon=self.monthly.coupon, business_cycle=other.business_cycle)
        order = self.confirmed_order(1000)
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                ClubOperationConfig.objects.select_for_update().get(pk=1)
                refund = OrderRefund.objects.create(order=order, amount=500, reason='隔离部分退款')
                order.payment_status = 'PARTIALLY_REFUNDED'; order.save(update_fields=['payment_status'])
                reverse_refund_benefits(order, refund, None)
        self.account.refresh_from_db(); order.refresh_from_db()
        self.assertEqual(self.account.boss_type_id, self.high.boss_type_id)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(OrderRefund.objects.filter(order=order).exists())
        self.assertEqual(ConsumptionConfirmation.objects.get(order=order).refunded_amount, 0)


@override_settings(VIP_TERMS_FREEZE_ENABLED=True, VIP_MONTHLY_DECISIONS_ENABLED=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class VipGiftRefundTermsTest(APITestCase):
    setUp = gift_fixture.GiftBasketTests.setUp

    @override_settings(LEGACY_FORCE_AUTH_COMPAT=False, WALLET_HUNDREDTHS_API_ENABLED=True,
                       DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
    def test_cross_month_gift_refund_preserves_single_use_of_original_vip_vouchers(self):
        def ok(response):
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
            return response.data['data']

        buyer = APIClient(HTTP_HOST='sl.esports.club',
                          HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
        operator = make_console_user(['order:view', 'order:refund', 'engagement:edit'])
        staff = get_or_create_account_for_legacy_user(operator)
        operator.admin_membership.account = staff
        operator.admin_membership.save(update_fields=['account'])
        admin = APIClient(HTTP_HOST='admin.esports.club',
                          HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff)[0])
        profile = self.provider.escort_profile
        profile.deposit_paid = 40000
        profile.save(update_fields=['deposit_paid'])
        for wallet, balance in ((self.wallet, 40000), (get_wallet(account=self.recipient), 0),
                                (get_platform_wallet(), 1000)):
            wallet.balance, wallet.coin_units_per_coin = balance, 100
            wallet.save(update_fields=['balance', 'coin_units_per_coin'])
        principal = PointFundingLot.objects.create(account=self.account, kind='PREPAID',
            source_key='cross-month-gift-voucher-principal', remaining=40000, coin_units_per_coin=100)
        config()
        regular = make_service(price=1000, commission_rate=60, commission_override=True)
        regular_price = convert_coin_units(regular.price, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        companion = make_service(price=300, commission_rate=60, commission_override=True,
            benefit_kind='COMPANION_HOUR', platform='PC', price_unit='小时')
        revised_companion = make_service(price=300, benefit_kind='COMPANION_HOUR', platform='PC', price_unit='小时')
        tier = VipTier.objects.create(level=1, boss_type=make_boss_type(), recharge_threshold=1970,
            monthly_coupon_count=1, monthly_discount=70, companion_service_ids=[companion.pk],
            benefits={'issuance': {'companion_quantity': 1}})
        gift = make_service(name='普通礼物', price=2007, commission_rate=7,
                            service_category=self.one.service_category)

        def discount_options(service, quantity=1):
            return ok(buyer.post('/api/orders/discount-options-preview/',
                                 {'service_id': service.pk, 'game_rounds': quantity}, format='json'))['options']

        def checkout(service, option, key, amount, quantity=1):
            return {'service_id': service.pk, 'provider_id': self.recipient.pk, 'game_rounds': quantity,
                    'discount_selection_token': option['selection_token'], 'expected_amount': amount,
                    'coin_units_per_coin': 100, 'client_request_id': key}

        paid_at = datetime(2027, 1, 31, 23, 30, tzinfo=ZoneInfo('Asia/Shanghai')).astimezone(UTC)
        confirmation_time = ConsumptionConfirmation._meta.get_field('confirmed_at')
        # Django caches the timestamp callable before the simulated payment.
        with (patch('django.utils.timezone.now', return_value=paid_at),
              patch.object(confirmation_time, '_get_default', return_value=paid_at)):
            sent = ok(buyer.post('/api/orders/gifts/send/', {'gift_service_id': gift.pk,
                'provider_id': self.recipient.pk, 'quantity': 1, 'expected_amount': 20070,
                'coin_units_per_coin': 100, 'client_request_id': 'cross-month-original-gift'}, format='json'))
            order_id = sent['id']
            case = ok(buyer.post(f'/api/orders/orders/{order_id}/aftersale/',
                {'reason': '核对原礼物本金', 'client_request_id': 'cross-month-original-case'}, format='json'))
            self.account.refresh_from_db()
            self.assertEqual(self.account.boss_type_id, tier.boss_type_id)
            monthly = UserCoupon.objects.filter(account=self.account, coupon__grant_key__startswith='vip-month:')
            january = monthly.get()
            upgrade = UserCoupon.objects.get(account=self.account, coupon__grant_key__startswith='vip-upgrade:')
            january_option = next(option for option in discount_options(regular) if option['coupon_id'] == january.pk)
        self.assertEqual(Transaction.objects.get(order_id=order_id, wallet=self.wallet, amount__lt=0).amount, -20070)

        create = '/api/orders/create/'
        expired_request = checkout(regular, january_option, 'expired-january', 7000)
        with patch('django.utils.timezone.now', return_value=paid_at + timedelta(hours=1)):
            ok(buyer.get('/api/coupons/mine/'))
            february = monthly.exclude(pk=january.pk).get()
            # The original quote is already rejected before the refund changes the tier.
            refused = buyer.post(create, expired_request, format='json')
            self.assertEqual(refused.data['code'], 400, refused.data)
            self.assertIn('请重新报价', refused.data['msg'])

        refunded_at = paid_at + timedelta(hours=2)
        refund_time = OrderRefund._meta.get_field('created_at')
        with (patch('django.utils.timezone.now', return_value=refunded_at),
              patch.object(refund_time, '_get_default', return_value=refunded_at)):
            quote = ok(admin.get(f'/api/admin/orders/{order_id}/refund-preview/',
                                 {'refund_amount': 500, 'coin_units_per_coin': 100}))
            self.assertTrue(quote['eligible'], quote)
            result = ok(admin.post(f"/api/admin/aftersales/{case['id']}/refund/", {
                'refund_amount': 500, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                'client_request_id': 'cross-month-original-refund', 'resolution': '核对原本金并实退'}, format='json'))
            self.assertEqual(result['status'], 'PARTIALLY_REFUNDED')
            self.account.refresh_from_db()
            self.wallet.refresh_from_db()
            refund = OrderRefund.objects.select_related('customer_transaction').get(order_id=order_id)
            self.assertEqual((refund.customer_transaction.amount, self.wallet.balance), (500, 20430))
            self.assertIsNone(self.account.boss_type_id)

            revised = ok(admin.patch(f'/api/admin/vip-tiers/{tier.pk}/', {
                'monthly_discount': 90, 'monthly_coupon_count': 2,
                'companion_service_ids': [revised_companion.pk],
            }, format='json'))
            self.assertEqual((revised['monthly_discount'], revised['monthly_coupon_count'],
                              revised['companion_service_ids']), (90, 2, [revised_companion.pk]))
            february_grant = VipMonthlyCouponGrant.objects.get(account=self.account, month=date(2027, 2, 1))
            self.assertEqual((february_grant.issued_count, february_grant.issued_discount), (1, 70))
            february.refresh_from_db()
            self.assertTrue(february.vip_terms_locked_by_downgrade)
            self.assertEqual(february.coupon.discount_rate, february_grant.issued_discount)
            self.assertNotIn(upgrade.pk, {option['coupon_id'] for option in discount_options(revised_companion)})
            active = {row['id']: row['availability_status'] for row in ok(buyer.get('/api/coupons/mine/'))}
            self.assertEqual((active[january.pk], active[february.pk], active[upgrade.pk]),
                             ('EXPIRED', 'UNUSED', 'UNUSED'))

            regular_options = {row['coupon_id']: row for row in discount_options(regular)}
            self.assertNotIn(january.pk, regular_options)
            self.assertNotIn(upgrade.pk, regular_options)
            refused = buyer.post(create, expired_request, format='json')
            self.assertEqual(refused.data['code'], 400, refused.data)
            self.assertIn('请重新报价', refused.data['msg'])
            self.assertFalse(Transaction.objects.filter(wallet=self.wallet, tx_type='PAY').exists())

            upgrade_option = next(option for option in discount_options(companion, 2)
                                  if option['coupon_id'] == upgrade.pk)
            for voucher, service, option, quantity, amount, key in (
                (february, regular, regular_options[february.pk], 1,
                 regular_price * february_grant.issued_discount // 100, 'use-original-monthly'),
                (upgrade, companion, upgrade_option, 2, 3000, 'use-original-upgrade'),
            ):
                with self.subTest(voucher=voucher.pk):
                    payload = checkout(service, option, key, amount, quantity)
                    quote = ok(buyer.post('/api/orders/quote/', payload, format='json'))
                    self.assertEqual((quote['amount'], quote['user_coupon_id']), (amount, voucher.pk))
                    paid = ok(buyer.post(create, payload, format='json'))
                    voucher.refresh_from_db()
                    self.assertEqual((voucher.status, voucher.order_id, voucher.used_at), ('USED', paid['id'], refunded_at))
                    with patch('django.utils.timezone.now', return_value=refunded_at + timedelta(seconds=1)):
                        replay = buyer.post(create, payload, format='json')
                    self.assertEqual((replay.data['code'], replay.data.get('errorCode')),
                                     (409, 'FUND_ALREADY_PROCESSED'), replay.data)
                    self.assertEqual(replay.data['fundResult']['data']['id'], paid['id'])
                    voucher.refresh_from_db()
                    self.assertEqual((voucher.status, voucher.order_id, voucher.used_at), ('USED', paid['id'], refunded_at))
                    payment = Transaction.objects.get(order_id=paid['id'], wallet=self.wallet, tx_type='PAY')
                    self.assertEqual((payment.amount, payment.coin_units_per_coin), (-amount, 100))

        self.wallet.refresh_from_db()
        principal.refresh_from_db()
        january.refresh_from_db()
        self.assertEqual((self.wallet.balance, principal.remaining), (10430, 10430))
        self.assertEqual((january.status, january.order_id, january.used_at), ('UNUSED', None, None))
        self.assertEqual(Order.objects.filter(customer_account=self.account).count(), 3)
        self.assertEqual(monthly.count(), 2)

        # A small new gift makes the same buyer eligible again in the next period.
        next_gift = make_service(name='次月礼物', price=20, service_category=self.one.service_category)
        next_month = datetime(2027, 3, 1, 0, 30, tzinfo=ZoneInfo('Asia/Shanghai')).astimezone(UTC)
        with (patch('django.utils.timezone.now', return_value=next_month),
              patch.object(confirmation_time, '_get_default', return_value=next_month)):
            sent = ok(buyer.post('/api/orders/gifts/send/', {'gift_service_id': next_gift.pk,
                'provider_id': self.recipient.pk, 'quantity': 1, 'expected_amount': 200,
                'coin_units_per_coin': 100, 'client_request_id': 'next-rules-gift'}, format='json'))
            self.account.refresh_from_db()
            self.assertEqual(self.account.boss_type_id, tier.boss_type_id)
            march_grant = VipMonthlyCouponGrant.objects.get(account=self.account, month=date(2027, 3, 1))
            self.assertEqual((march_grant.issued_count, march_grant.issued_discount), (2, 90))
            chosen, spare = monthly.exclude(pk__in=[january.pk, february.pk]).select_related('coupon').order_by('pk')
            self.assertEqual((chosen.coupon.discount_rate, spare.coupon.discount_rate), (90, 90))
            march_option = next(option for option in discount_options(regular) if option['coupon_id'] == chosen.pk)
            march_amount = regular_price * march_grant.issued_discount // 100
            payload = checkout(regular, march_option, 'use-revised-monthly', march_amount)
            quote = ok(buyer.post('/api/orders/quote/', payload, format='json'))
            self.assertEqual((quote['amount'], quote['user_coupon_id']), (march_amount, chosen.pk))

            wallet_entries = Transaction.objects.filter(wallet=self.wallet).order_by('pk')
            entry_fields = ('pk', 'order_id', 'amount', 'coin_units_per_coin', 'balance_before', 'balance_after')
            prior_entries = list(wallet_entries.values_list(*entry_fields))
            paid = ok(buyer.post(create, payload, format='json'))
            with patch('django.utils.timezone.now', return_value=next_month + timedelta(seconds=1)):
                replay = buyer.post(create, payload, format='json')
            self.assertEqual((replay.data['code'], replay.data.get('errorCode')),
                             (409, 'FUND_ALREADY_PROCESSED'), replay.data)
            recovered = replay.data['fundResult']['data']
            self.assertEqual((recovered['id'], recovered['order_no']), (paid['id'], paid['order_no']))

            chosen.refresh_from_db()
            spare.refresh_from_db()
            self.assertEqual((chosen.status, chosen.order_id, chosen.used_at), ('USED', paid['id'], next_month))
            self.assertEqual((spare.status, spare.order_id, spare.used_at), ('UNUSED', None, None))
            self.assertIn(spare.pk, {option['coupon_id'] for option in discount_options(regular)})
            payment = wallet_entries.get(order_id=paid['id'], tx_type='PAY')
            self.assertEqual((payment.amount, payment.coin_units_per_coin, payment.balance_before, payment.balance_after),
                             (-9000, 100, 10230, 1230))
            self.assertEqual(list(wallet_entries.exclude(pk=payment.pk).values_list(*entry_fields)), prior_entries)
            self.wallet.refresh_from_db()
            principal.refresh_from_db()
            self.assertEqual((self.wallet.balance, principal.remaining), (1230, 1230))

        old_monthly = monthly.get(pk=february.pk)
        self.assertEqual((old_monthly.status, old_monthly.order_id, old_monthly.used_at, old_monthly.coupon.discount_rate),
                         ('USED', february.order_id, refunded_at, 70))
        self.assertEqual(Order.objects.filter(customer_account=self.account).count(), 5)
        original_gift = ConsumptionConfirmation.objects.get(order_id=order_id)
        new_gift = ConsumptionConfirmation.objects.get(order_id=sent['id'])
        self.assertEqual((original_gift.amount, original_gift.refunded_amount, new_gift.amount), (2007, 50, 20))
        self.assertEqual(Transaction.objects.get(order_id=sent['id'], wallet=self.wallet, amount__lt=0).amount, -200)
        retained = UserCoupon.objects.select_related('coupon').get(
            account=self.account, coupon__grant_key__startswith='vip-upgrade:')
        self.assertEqual((retained.pk, retained.status, retained.coupon.service_ids, retained.coupon.limit_units),
                         (upgrade.pk, 'USED', [companion.pk], 1))
        self.assertEqual((retained.order_id, retained.used_at), (upgrade.order_id, refunded_at))

    def test_gift_payment_and_refund_keep_pre_downgrade_terms(self):
        low = VipTier.objects.create(level=2, boss_type=make_boss_type(), recharge_threshold=100,
                                     monthly_coupon_count=1, monthly_discount=90)
        original = make_service(name='原安全箱权益', price=10000, benefit_kind='SAFEBOX_33', platform='PC')
        revised = make_service(name='更新安全箱权益', price=10000, benefit_kind='SAFEBOX_33', platform='PC')
        high = VipTier.objects.create(level=3, boss_type=make_boss_type(), recharge_threshold=1500,
            monthly_coupon_count=2, monthly_discount=80, season_discount=60, safe_box_service_ids=[original.pk])
        config()
        VipMonthlyCutover.objects.create(activated_at=timezone.now() - timedelta(minutes=1),
                                         platform_actor_id='test', operation_id='gift-grade-terms')
        sent = self.client.post('/api/orders/gifts/send/', {'gift_service_id': self.one.pk,
            'provider_id': self.recipient.pk, 'quantity': 1, 'naming_title': '测试冠名',
            'expected_amount': 2100, 'client_request_id': 'gift-grade-terms'}, format='json')
        self.assertEqual(sent.data['code'], 0, sent.data)
        order = Order.objects.get(pk=sent.data['data']['id'])
        self.account.refresh_from_db(); self.assertEqual(self.account.boss_type_id, high.boss_type_id)
        monthly = UserCoupon.objects.filter(account=self.account, coupon__grant_key__startswith='vip-month:').first()
        safe = UserCoupon.objects.get(account=self.account, coupon__scope='SAFE_BOX')
        high.monthly_discount = 75; high.season_discount = 50; high.safe_box_service_ids = [revised.pk]
        high.save(update_fields=['monthly_discount', 'season_discount', 'safe_box_service_ids'])
        staff = make_console_user(['order:view', 'order:refund'])
        self.client.force_authenticate(staff)
        preview = self.client.get(f'/api/admin/orders/{order.pk}/refund-preview/', {'refund_amount': 1700})
        self.assertEqual(preview.data['code'], 0, preview.data)
        with patch('orders.services.log_money_event') as money_log, self.captureOnCommitCallbacks(execute=True):
            refund = self.client.post(f'/api/admin/orders/{order.pk}/refund/', {'reason': '隔离会员降级退款',
                'refund_amount': 1700, 'plan_token': preview.data['data']['plan_token'],
                'client_request_id': 'gift-grade-terms-refund'}, format='json')
        self.assertEqual(refund.data['code'], 0, refund.data)
        money_log.assert_called_once()
        self.assertEqual(money_log.call_args.args[0], 'order.refund')
        self.account.refresh_from_db(); monthly.refresh_from_db(); safe.refresh_from_db()
        monthly.coupon.refresh_from_db(); safe.coupon.refresh_from_db()
        self.assertEqual(self.account.boss_type_id, low.boss_type_id)
        self.assertEqual((monthly.coupon.discount_rate, safe.coupon.discount_rate, safe.coupon.service_ids),
                         (75, 50, [revised.pk]))
        self.assertTrue(monthly.vip_terms_locked_by_downgrade)
        self.assertTrue(safe.vip_terms_locked_by_downgrade)

    def test_gift_refund_rolls_back_if_vip_coupon_ownership_is_ambiguous(self):
        high = VipTier.objects.create(level=3, boss_type=make_boss_type(), recharge_threshold=1500,
                                      monthly_coupon_count=1, monthly_discount=80)
        config()
        VipMonthlyCutover.objects.create(activated_at=timezone.now() - timedelta(minutes=1),
                                         platform_actor_id='test', operation_id='gift-rollback')
        sent = self.client.post('/api/orders/gifts/send/', {'gift_service_id': self.one.pk,
            'provider_id': self.recipient.pk, 'quantity': 1, 'naming_title': '测试冠名',
            'expected_amount': 2100, 'client_request_id': 'gift-rollback'}, format='json')
        self.assertEqual(sent.data['code'], 0, sent.data)
        order = Order.objects.get(pk=sent.data['data']['id'])
        monthly = UserCoupon.objects.get(account=self.account, coupon__grant_key__startswith='vip-month:')
        other = get_or_create_account_for_legacy_user(make_user())
        UserCoupon.objects.create(account=other, coupon=monthly.coupon, business_cycle=other.business_cycle)
        self.wallet.refresh_from_db(); before = self.wallet.balance
        self.client.force_authenticate(make_console_user(['order:view', 'order:refund']))
        preview = self.client.get(f'/api/admin/orders/{order.pk}/refund-preview/', {'refund_amount': 1700})
        self.assertEqual(preview.data['code'], 0, preview.data)
        with patch('orders.services.log_money_event') as money_log, self.captureOnCommitCallbacks(execute=True):
            refund = self.client.post(f'/api/admin/orders/{order.pk}/refund/', {'reason': '隔离核对异常券',
                'refund_amount': 1700, 'plan_token': preview.data['data']['plan_token'],
                'client_request_id': 'gift-rollback-refund'}, format='json')
        self.assertNotEqual(refund.data['code'], 0, refund.data)
        money_log.assert_not_called()
        self.wallet.refresh_from_db(); self.account.refresh_from_db(); order.refresh_from_db()
        self.assertEqual(self.wallet.balance, before)
        self.assertEqual(self.account.boss_type_id, high.boss_type_id)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(OrderRefund.objects.filter(order=order).exists())
        self.assertEqual(ConsumptionConfirmation.objects.get(order=order).refunded_amount, 0)

