from contextlib import nullcontext
from datetime import timedelta

from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from orders.models import AfterSale, Order
from orders.tests.factories import make_console_user, make_provider, make_service, make_service_category, make_user
from wallet.income import release_due_income as _release_due_income
from wallet.models import IncomeHold, SystemConfig, Transaction
from wallet.services import get_wallet
from wallet.settlement_clocks import trusted_test_clock


def release_due_income(*, now, limit=500):
    """Test-only controlled sampling; production still rejects raw datetimes."""
    return _release_due_income(now=trusted_test_clock(now), limit=limit)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class GiftIncomeClocksTest(APITestCase):
    def setUp(self):
        self.boss, self.provider = make_user(), make_provider(display_name='隔离礼物陪玩')
        self.staff = make_console_user(['order:view', 'order:refund', 'deposit_rule:view', 'deposit_rule:edit',
                                        'player_dashboard:view'])
        self.accounts = [get_or_create_account_for_legacy_user(user) for user in (self.boss, self.provider, self.staff)]
        for user, account in zip((self.boss, self.provider, self.staff), self.accounts):
            link_legacy_relations(user, account)
        self.provider.escort_profile.account = self.accounts[1]
        self.provider.escort_profile.save(update_fields=['account'])
        self.staff.admin_membership.account = self.accounts[2]
        self.staff.admin_membership.save(update_fields=['account'])
        self.boss_wallet = get_wallet(account=self.accounts[0], user=self.boss)
        self.boss_wallet.balance = 20000; self.boss_wallet.save(update_fields=['balance'])
        self.provider_wallet = get_wallet(account=self.accounts[1], user=self.provider)
        self.gift = make_service(name='隔离礼物时限', price=2000, service_category=make_service_category(is_gift=True))
        self.clients = []
        for account in self.accounts:
            client = APIClient(); client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            self.clients.append(client)

    def send(self, key):
        response = self.clients[0].post('/api/orders/gifts/send/', {'gift_service_id':self.gift.pk,
            'provider_id':self.accounts[1].pk, 'quantity':1, 'expected_amount':2000, 'client_request_id':key}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        return Order.objects.get(pk=response.data['data']['id'])

    def configure(self, aftersale, freeze, version=0):
        response = self.clients[2].put('/api/admin/config/settlement-clocks', {'aftersale_hours':aftersale,
            'income_freeze_hours':freeze, 'expected_version':version}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def test_snapshot_freezes_immediately_and_configuration_only_changes_new_gifts(self):
        old = self.send('gift-clock-old')
        old_hold = IncomeHold.objects.get(income_transaction__order=old)
        self.provider_wallet.refresh_from_db()
        self.assertEqual((old.gift_aftersale_hours, old.gift_freeze_hours), (72,72))
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (0,1600))
        self.assertEqual(old_hold.release_at, old.completed_at + timedelta(hours=72))
        self.configure(6,12)
        new = self.send('gift-clock-new')
        old.refresh_from_db()
        self.assertEqual((old.gift_aftersale_hours, old.gift_freeze_hours), (72,72))
        self.assertEqual((new.gift_aftersale_hours, new.gift_freeze_hours), (6,12))
        self.assertEqual(IncomeHold.objects.get(income_transaction__order=new).release_at, new.completed_at + timedelta(hours=12))
        benefits = self.clients[1].get('/api/wallet/provider-benefits/').data['data']['gift_records']
        self.assertEqual({item['settlement_status'] for item in benefits}, {'FROZEN'})
        self.assertEqual({item['frozen_income'] for item in benefits}, {1600})

    def _precise_gift_wallets(self):
        from engagement.models import PointFundingLot
        from wallet.models import Wallet, get_platform_wallet

        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=(self.provider_wallet.pk, shop.pk)).update(coin_units_per_coin=100)
        Wallet.objects.filter(pk=self.boss_wallet.pk).update(coin_units_per_coin=100, balance=21401)
        first = PointFundingLot.objects.create(account=self.accounts[0], source_key='precise-gift-part',
            kind=PointFundingLot.Kind.PREPAID, remaining=1, coin_units_per_coin=100)
        second = PointFundingLot.objects.create(account=self.accounts[0], source_key='original-gift-principal',
            kind=PointFundingLot.Kind.PREPAID, remaining=2100)
        bonus = PointFundingLot.objects.create(account=self.accounts[0], source_key='precise-gift-bonus',
            kind=PointFundingLot.Kind.GIFT, remaining=400, coin_units_per_coin=100)
        return shop, first, second, bonus

    def test_gift_quote_prices_use_the_same_unit_as_wallet_and_basket(self):
        from orders.gifts import GIFT_COMMISSION_THRESHOLD

        self.gift.billing_provider_count = self.gift.fulfillment_provider_count = 2
        self.gift.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        endpoint = f'/api/orders/gifts/context/?provider_id={self.accounts[1].pk}'
        legacy = self.clients[0].get(endpoint).data['data']
        self.assertEqual((legacy['coin_units_per_coin'], legacy['gifts'][0]['price'],
                          legacy['gifts'][0]['unit_price'], legacy['commission_threshold']),
                         (10, 2000, 2000, GIFT_COMMISSION_THRESHOLD))
        self._precise_gift_wallets()
        quote = self.clients[0].get(endpoint).data['data']
        self.assertEqual((quote['coin_units_per_coin'], quote['prepaid_balance'], quote['commission_threshold']),
                         (100, 21001, GIFT_COMMISSION_THRESHOLD * 10))
        gift = quote['gifts'][0]
        self.assertEqual((gift['price'], gift['unit_price']), (20000, 20000))
        result = self.clients[0].post('/api/orders/gifts/send/', {
            'items': [{'gift_service_id': gift['id'], 'quantity': 1}], 'provider_id': self.accounts[1].pk,
            'expected_amount': gift['price'], 'coin_units_per_coin': quote['coin_units_per_coin'],
            'client_request_id': 'same-unit-gift-quote',
        }, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual((result.data['data']['amount'], result.data['data']['coin_units_per_coin']), (20000, 100))
        self.boss_wallet.refresh_from_db()
        self.assertEqual(self.boss_wallet.balance, 1401)

    def test_precise_basket_keeps_principal_and_posts_one_gift_split(self):
        from unittest.mock import patch

        from django.db import connection
        from django.db.models import QuerySet
        from engagement.models import ConsumptionConfirmation, PointLedger
        from site_messages.models import GiftReceiptNotice
        from wallet.models import Wallet

        mysql = connection.vendor == 'mysql'
        lifecycle = override_settings(GIFT_RECEIPT_NOTICE_RECOVERY_ENABLED=mysql,
                                      PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=mysql)
        lifecycle.enable()
        self.addCleanup(lifecycle.disable)
        shop, first, second, bonus = self._precise_gift_wallets()
        self.gift.price = 10
        self.gift.save(update_fields=['price'])
        precise_gift = make_service(name='百分位赠礼', price=2007, commission_rate=7, service_category=self.gift.service_category)
        payload = {'items': [{'gift_service_id': precise_gift.pk, 'quantity': 1}],
            'provider_id': self.accounts[1].pk, 'expected_amount': 20070, 'coin_units_per_coin': 100,
            'client_request_id': 'precise-gift-basket'}
        stale = self.clients[0].post('/api/orders/gifts/send/', {**payload, 'coin_units_per_coin': 10}, format='json')
        self.assertEqual((stale.data['code'], stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'), stale.data)
        Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=10)
        basket = {**payload, 'items': [{'gift_service_id': self.gift.pk, 'quantity': 1}, *payload['items']],
                  'expected_amount': 20170, 'client_request_id': 'precise-gift-multi-line'}
        self.assertEqual(self.clients[0].post('/api/orders/gifts/send/', basket, format='json').data['code'], 409)
        refused = self.clients[0].post('/api/orders/gifts/send/', payload, format='json')
        self.assertEqual(refused.data['code'], 409, refused.data)
        self.assertFalse(Order.objects.filter(is_gift_snapshot=True).exists())
        self.boss_wallet.refresh_from_db()
        self.assertEqual(self.boss_wallet.balance, 21401)
        Wallet.objects.filter(pk=shop.pk).update(coin_units_per_coin=100)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.clients[0].post('/api/orders/gifts/send/', payload, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        result = response.data['data']
        self.assertEqual((result['amount'], result['coin_units_per_coin']), (20070, 100))
        order = Order.objects.get(pk=result['orders'][0]['id'])
        self.assertEqual(order.amount, 2007)
        self.assertEqual(order.gift_points_snapshot['coin_units_per_coin'], 100)
        self.assertEqual(ConsumptionConfirmation.objects.get(order=order).amount, 2007)
        self.assertEqual(PointLedger.objects.get(order=order, kind='CONSUMPTION').amount, 2007)
        self.assertEqual(list(order.point_allocations.order_by('lot_id').values_list('amount', flat=True)), [1, 20069])
        for lot in (first, second, bonus):
            lot.refresh_from_db()
        self.assertEqual((first.remaining, second.remaining, bonus.remaining), (0, 931, 400))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('GIFT', -20070, 100), ('GIFT', 18666, 100), ('EARNINGS_FREEZE', -18666, 100),
                          ('SHOP_INCOME', 1404, 100)])
        if mysql:
            notice = GiftReceiptNotice.objects.get(order=order)
            self.assertEqual((notice.status, notice.message.recipient_account_id), ('SENT', self.accounts[1].pk))
        benefit = self.clients[1].get('/api/wallet/provider-benefits/').data['data']['gift_records'][0]
        self.assertEqual((benefit['provider_income'], benefit['frozen_income'], benefit['coin_units_per_coin']),
                         (18666, 18666, 100))
        order_path = f'/api/orders/orders/{order.pk}/'
        self.assertEqual(self.clients[0].get(order_path).data['data']['settlement_status'], 'SETTLED')
        self.assertEqual(self.clients[1].get(order_path).data['data']['precise_income']['posted_income'], 18666)
        board = self.clients[2].get('/api/admin/dashboard/player').data['data']
        self.assertEqual((board['income_coin_units_per_coin'], board['rank']['income'][0]['value']), (100, 18666))
        aggregate = QuerySet.aggregate

        def preceding_gift_totals(rows, *args, **kwargs):
            result = aggregate(rows, *args, **kwargs)
            if 'precise_count' in kwargs:
                result['precise_count'] = 0
            return result

        with patch.object(QuerySet, 'aggregate', preceding_gift_totals):
            benefits = self.clients[1].get('/api/wallet/provider-benefits/').data['data']
        self.assertIsNone(benefits['summary']['total_gift_income'])
        late_gift = benefits['gift_records'][0]
        self.assertEqual((late_gift['coin_units_per_coin'], late_gift['provider_income']), (100, None))
        income = order.transactions.get(tx_type='GIFT', amount__gt=0)
        Transaction.objects.filter(pk=income.pk).update(coin_units_per_coin=10)
        benefits = self.clients[1].get('/api/wallet/provider-benefits/').data['data']
        self.assertIsNone(benefits['summary']['total_gift_income'])
        self.assertEqual(benefits['gift_records'][0]['settlement_status'], 'CHECK_REQUIRED')
        disputed = self.clients[2].get('/api/admin/dashboard/player').data['data']
        self.assertEqual((disputed['rank']['income'], disputed['income_review']['order_count']), ([], 1))
        Transaction.objects.filter(pk=income.pk).update(coin_units_per_coin=100)
        snapshot = order.gift_points_snapshot
        Order.objects.filter(pk=order.pk).update(gift_points_snapshot={
            key: value for key, value in snapshot.items() if key != 'coin_units_per_coin'
        })
        benefits = self.clients[1].get('/api/wallet/provider-benefits/').data['data']
        self.assertIsNone(benefits['summary']['total_gift_income'])
        self.assertIsNone(benefits['gift_records'][0]['provider_income'])
        Order.objects.filter(pk=order.pk).update(gift_points_snapshot=snapshot)
        repeated = self.clients[0].post('/api/orders/gifts/send/', payload, format='json')
        self.assertEqual(repeated.data['fundResult']['data'], result)
        receipt_payload = {key: value for key, value in payload.items() if key != 'client_request_id'}
        receipt = self.clients[0].post('/api/orders/gifts/receipt/', {'path': '/orders/gifts/send/',
            'payload': receipt_payload, 'client_request_id': payload['client_request_id']}, format='json')
        self.assertEqual(receipt.data['data']['fundResult']['data'], result)
        self.assertEqual(order.transactions.count(), 4)
        if mysql:
            self.assertEqual(_release_due_income(), 0)
            return
        self.assertEqual(release_due_income(now=order.completed_at + timedelta(hours=73)), 1)
        self.assertEqual(release_due_income(now=order.completed_at + timedelta(hours=73)), 0)
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (18666, 0))

    def test_precise_gift_full_refund_reverses_frozen_split_and_original_principal(self):
        from console.gift_roi import costs as gift_costs
        from console.payroll_calculation import raw_to_fen
        from console.roi_period import period_revenue
        from django.db import connection
        from engagement.models import ConsumptionConfirmation, PointLedger
        from site_messages.models import OrderRefundNotice
        from wallet.models import Wallet

        mysql = connection.vendor == 'mysql'
        lifecycle_enabled = mysql and not connection.in_atomic_block
        lifecycle = override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=lifecycle_enabled,
                                      ORDER_REFUND_NOTICE_RECOVERY_ENABLED=lifecycle_enabled)
        lifecycle.enable()
        self.addCleanup(lifecycle.disable)
        shop, first, second, bonus = self._precise_gift_wallets()
        original_deposit = Transaction.objects.create(wallet=shop, tx_type='DEPOSIT_INCOME', amount=100,
                                                      balance_before=0, balance_after=100)
        Wallet.objects.filter(pk=shop.pk).update(balance=1000)
        self.gift.price, self.gift.commission_rate = 2007, 7
        self.gift.save(update_fields=['price', 'commission_rate'])
        send = self.clients[0].post('/api/orders/gifts/send/', {
            'gift_service_id': self.gift.pk, 'quantity': 1, 'provider_id': self.accounts[1].pk,
            'client_request_id': 'precise-gift-refund-order', 'expected_amount': 20070, 'coin_units_per_coin': 100,
        }, format='json')
        self.assertEqual(send.data['code'], 0, send.data)
        order = Order.objects.get(pk=send.data['data']['id'])
        path = f'/api/admin/orders/{order.pk}/'
        Wallet.objects.filter(pk=shop.pk).update(balance=1404)
        insufficient = self.clients[2].get(path + 'refund-preview/').data['data']
        self.assertFalse(insufficient['eligible'])
        self.assertEqual(insufficient['shortfalls'][0]['shortfall'], 1000)
        Wallet.objects.filter(pk=shop.pk).update(balance=2404)
        preview = self.clients[2].get(path + 'refund-preview/')
        self.assertEqual(preview.data['code'], 0, preview.data)
        plan = preview.data['data']
        self.assertTrue(plan['eligible'])
        self.assertEqual((plan['refund_amount'], plan['coin_units_per_coin']), (20070, 100))
        request = {'refund_amount': plan['refund_amount'], 'plan_token': plan['plan_token'],
                   'client_request_id': 'precise-gift-refund', 'reason': '隔离赠礼全退核对'}
        refund_path = path + 'refund/'
        if lifecycle_enabled:
            ticket = self.clients[0].post(f'/api/orders/orders/{order.pk}/aftersale/',
                {'reason': '隔离赠礼售后', 'client_request_id': 'precise-gift-refund-case'}, format='json')
            self.assertEqual(ticket.data['code'], 0, ticket.data)
            refund_path = f"/api/admin/aftersales/{ticket.data['data']['id']}/refund/"
            request['resolution'] = request.pop('reason')
        wrong = self.clients[2].post(refund_path, {**request, 'plan_token': 'wrong'}, format='json')
        self.assertEqual(wrong.data.get('errorCode'), 'REFUND_PLAN_CHANGED', wrong.data)
        self.assertFalse(order.refund_records.exists())
        callbacks = nullcontext() if lifecycle_enabled else self.captureOnCommitCallbacks(execute=True)
        with callbacks:
            refunded = self.clients[2].post(refund_path, request, format='json')
        self.assertEqual(refunded.data['code'], 0, refunded.data)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((order.payment_status, refund.amount, refund.recovered_amount), ('REFUNDED', 2007, 2007))
        self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin), (20070, 100))
        self.assertCountEqual(refund.recovery_lines.values_list('source', 'amount', 'reversal_transaction__coin_units_per_coin'),
                              [('HOLD', 18666, 100), ('INCOME', -18666, 100), ('COMMISSION', -1404, 100)])
        for wallet in (self.boss_wallet, self.provider_wallet, shop):
            wallet.refresh_from_db()
        self.assertEqual((self.boss_wallet.balance, self.provider_wallet.balance, self.provider_wallet.frozen_amount, shop.balance),
                         (21401, 0, 0, 1000))
        for lot in (first, second, bonus):
            lot.refresh_from_db()
        self.assertEqual((first.remaining, second.remaining, bonus.remaining), (1, 21000, 400))
        self.assertEqual(ConsumptionConfirmation.objects.get(order=order).refunded_amount, 2007)
        self.assertEqual(PointLedger.objects.get(order=order, kind='REFUND').amount, -2007)
        paid_at = order.transactions.get(tx_type='GIFT', reversal_of__isnull=True, amount__lt=0).created_at
        refunded_at = refund.customer_transaction.created_at
        end = refunded_at + timedelta(seconds=1)
        revenue = period_revenue(paid_at, end)
        self.assertEqual((revenue['paid_units'], revenue['refunded_units'], revenue['net_units']), (2007, 2007, 0))
        first_period = gift_costs(order.pk, paid_at, refunded_at)
        refund_period = gift_costs(order.pk, refunded_at, end)
        self.assertEqual((first_period['provider'], refund_period['provider']), (18666, -18666))
        self.assertEqual([raw_to_fen(period['provider'], period['coin_units_per_coin'])
                          for period in (first_period, refund_period)], [1866, -1866])
        benefit = self.clients[1].get('/api/wallet/provider-benefits/').data['data']['gift_records'][0]
        self.assertEqual((benefit['settlement_status'], benefit['received_income'], benefit['frozen_income']), ('REFUNDED', 0, 0))
        self.assertEqual(self.clients[2].post(refund_path, request, format='json').data['code'], 0)
        changed = self.clients[2].post(refund_path, {**request, 'refund_amount': 100}, format='json')
        self.assertEqual(changed.data['errorCode'], 'REFUND_REQUEST_CONFLICT')
        self.assertEqual(order.refund_records.count(), 1)
        if lifecycle_enabled:
            self.assertCountEqual(OrderRefundNotice.objects.filter(refund=refund, message__isnull=False)
                                  .values_list('account_id', flat=True), [self.accounts[0].pk, self.accounts[1].pk])
        if mysql:
            self.assertEqual(_release_due_income(), 0)
        else:
            self.assertEqual(release_due_income(now=order.completed_at + timedelta(hours=73)), 0)
        Transaction.objects.filter(pk=original_deposit.pk).update(tx_type='EARNINGS_RELEASE', order=order)
        orphan_release = self.clients[2].post(refund_path, request, format='json')
        self.assertEqual(orphan_release.data['errorCode'], 'REFUND_RECEIPT_REVIEW')
        Transaction.objects.filter(pk=original_deposit.pk).update(tx_type='DEPOSIT_INCOME', order=None)
        recovery = refund.recovery_lines.get(source='INCOME')
        Transaction.objects.filter(pk=recovery.reversal_transaction_id).update(coin_units_per_coin=10)
        replayed = self.clients[2].post(refund_path, request, format='json')
        self.assertEqual(replayed.data['errorCode'], 'REFUND_RECEIPT_REVIEW')
        self.assertEqual(order.refund_records.count(), 1)

    def test_precise_gift_partial_refunds_release_only_remaining_frozen_income(self):
        self.exercise_precise_gift_partial_refunds()

    def test_precise_gift_final_refund_returns_the_original_remainder(self):
        self.exercise_precise_gift_partial_refunds(full=True)

    def exercise_precise_gift_partial_refunds(self, *, full=False):
        from django.db import connection, transaction

        from common.mysql_test_support import mysql_settlement_time
        from console.gift_roi import costs
        from engagement.models import PointLedger

        shop, first, second, bonus = self._precise_gift_wallets()
        shop_before = shop.balance
        self.gift.price, self.gift.commission_rate = 2007, 7
        self.gift.save(update_fields=['price', 'commission_rate'])
        sent = self.clients[0].post('/api/orders/gifts/send/', {
            'gift_service_id': self.gift.pk, 'quantity': 1, 'provider_id': self.accounts[1].pk,
            'client_request_id': 'precise-partial-gift', 'expected_amount': 20070, 'coin_units_per_coin': 100,
        }, format='json')
        self.assertEqual(sent.data['code'], 0, sent.data)
        order = Order.objects.get(pk=sent.data['data']['id'])
        path = f'/api/admin/orders/{order.pk}/'

        def preview(amount=None):
            params = {'coin_units_per_coin': 100}
            if amount is not None:
                params['refund_amount'] = amount
            return self.clients[2].get(path + 'refund-preview/', params)

        self.assertEqual(preview(510).data['errorCode'], 'REFUND_INVALID_AMOUNT')
        early_second = preview(700)
        self.assertEqual(early_second.data['code'], 0, early_second.data)
        requests = []

        def post(amount, operation):
            result = preview(amount)
            self.assertEqual(result.data['code'], 0, result.data)
            plan = result.data['data']
            self.assertTrue(plan['eligible'], plan)
            request = {'plan_token': plan['plan_token'], 'refund_amount': plan['refund_amount'],
                       'coin_units_per_coin': 100, 'client_request_id': operation, 'reason': '核对隔离赠礼退款'}
            result = self.clients[2].post(path + 'refund/', request, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            requests.append(request)
            return order.refund_records.get(client_request_id=operation)

        first_refund = post(500, 'gift-partial-first')
        stale = self.clients[2].post(path + 'refund/', {
            **requests[0], 'client_request_id': 'gift-partial-second', 'refund_amount': 700,
            'plan_token': early_second.data['data']['plan_token'],
        }, format='json')
        self.assertEqual(stale.data['errorCode'], 'REFUND_PLAN_CHANGED')
        self.assertEqual(order.refund_records.count(), 1)
        second_refund = post(700, 'gift-partial-second')
        for refund, amount, provider, store in ((first_refund, 500, 465, 35), (second_refund, 700, 651, 49)):
            self.assertEqual((refund.amount, refund.customer_transaction.amount,
                              refund.customer_transaction.coin_units_per_coin), (amount // 10, amount, 100))
            self.assertCountEqual(refund.recovery_lines.values_list('source', 'amount'),
                                  [('HOLD', provider), ('INCOME', -provider), ('COMMISSION', -store)])
        for endpoint, client in ((path, self.clients[2]), (f'/api/orders/orders/{order.pk}/', self.clients[0])):
            detail = client.get(endpoint).data['data']
            self.assertEqual([row['wallet_credit'] for row in detail['refund_summary']['records']], [
                {'amount': 700, 'coin_units_per_coin': 100, 'transaction_id': second_refund.customer_transaction_id},
                {'amount': 500, 'coin_units_per_coin': 100, 'transaction_id': first_refund.customer_transaction_id},
            ])
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PARTIALLY_REFUNDED'))
        before = self.clients[1].get('/api/wallet/provider-benefits/').data['data']['gift_records'][0]
        self.assertEqual((before['received_income'], before['frozen_income'], before['settlement_status']),
                         (17550, 17550, 'PARTIALLY_REFUNDED_FROZEN'))
        hold = IncomeHold.objects.get(income_transaction__order=order)
        self.assertEqual((hold.amount, hold.recovered_amount, hold.cancelled_at), (18666, 1116, None))
        damaged_line = second_refund.recovery_lines.get(source='COMMISSION')
        with transaction.atomic():
            Transaction.objects.filter(pk=damaged_line.reversal_transaction_id).update(coin_units_per_coin=10)
            replay = self.clients[2].post(path + 'refund/', requests[0], format='json')
            self.assertEqual(replay.data['errorCode'], 'REFUND_RECEIPT_REVIEW')
            self.assertIsNone(costs(order.pk, first_refund.created_at, timezone.now()))
            transaction.set_rollback(True)
        with transaction.atomic():
            effects = {key: value for key, value in first_refund.benefit_effects.items()
                       if key != 'wallet_coin_units_per_coin'}
            order.refund_records.filter(pk=first_refund.pk).update(benefit_effects=effects)
            Transaction.objects.filter(pk=first_refund.customer_transaction_id).update(coin_units_per_coin=10)
            replay = self.clients[2].post(path + 'refund/', requests[0], format='json')
            self.assertEqual(replay.data['errorCode'], 'REFUND_RECEIPT_REVIEW')
            transaction.set_rollback(True)
        self.assertEqual(costs(order.pk, first_refund.created_at, timezone.now())['provider'], -1116)

        if full:
            last = post(None, 'gift-partial-final')
            self.assertEqual(last.customer_transaction.amount, 18870)
            order.refresh_from_db()
            hold.refresh_from_db()
            self.assertEqual((order.status, order.payment_status, hold.recovered_amount, hold.cancelled_by_refund_id),
                             ('CANCELLED', 'REFUNDED', hold.amount, last.pk))
            expected = (21401, 0, 0, 0)
        else:
            due = hold.release_at + timedelta(seconds=1)

            def scan():
                if connection.vendor == 'mysql':
                    with mysql_settlement_time(due):
                        return _release_due_income()
                return release_due_income(now=due)

            payment = order.transactions.get(tx_type='GIFT', amount__lt=0, reversal_of__isnull=True)
            with transaction.atomic():
                Transaction.objects.filter(pk=payment.pk).update(created_at=first_refund.created_at)
                self.assertEqual(scan(), 0)
                transaction.set_rollback(True)
            self.assertEqual(scan(), 1)
            self.assertEqual(scan(), 0)
            hold.refresh_from_db()
            self.assertEqual(hold.release_transaction.created_at, hold.released_at)
            with transaction.atomic():
                Transaction.objects.filter(pk=hold.release_transaction_id).update(created_at=hold.release_at - timedelta(seconds=1))
                replay = self.clients[2].post(path + 'refund/', requests[0], format='json')
                self.assertEqual(replay.data['errorCode'], 'REFUND_RECEIPT_REVIEW')
                transaction.set_rollback(True)
            after = self.clients[1].get('/api/wallet/provider-benefits/').data['data']['gift_records'][0]
            self.assertEqual((after['received_income'], after['frozen_income'], after['settlement_status']),
                             (17550, 0, 'PARTIALLY_REFUNDED'))
            expected = (2531, 17550, 0, 1320)
        for request in requests:
            replay = self.clients[2].post(path + 'refund/', request, format='json')
            self.assertEqual(replay.data['code'], 0, replay.data)
        self.assertEqual(order.refund_records.count(), len(requests))
        for wallet in (self.boss_wallet, self.provider_wallet, shop):
            wallet.refresh_from_db()
        self.assertEqual((self.boss_wallet.balance, self.provider_wallet.balance,
                          self.provider_wallet.frozen_amount, shop.balance - shop_before), expected)
        first.refresh_from_db()
        second.refresh_from_db()
        bonus.refresh_from_db()
        self.assertEqual(first.remaining + second.remaining, expected[0] - bonus.remaining)
        self.assertEqual((first.remaining, second.remaining), (1, 21000) if full else (0, 2131))
        self.assertEqual(bonus.remaining, 400)
        self.assertEqual(sum(PointLedger.objects.filter(order=order, kind='REFUND').values_list('amount', flat=True)),
                         -2007 if full else -120)

    def test_open_aftersale_blocks_release_even_after_both_clocks_then_resolution_unblocks(self):
        self.configure(1,2)
        order = self.send('gift-clock-aftersale')
        response = self.clients[0].post(f'/api/orders/orders/{order.pk}/aftersale/',
            {'reason':'核实赠礼订单', 'client_request_id':'gift-case-1'}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        hold = IncomeHold.objects.get(income_transaction__order=order)
        future = order.completed_at + timedelta(hours=3)
        self.assertEqual(release_due_income(now=future), 0)
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (0,1600))
        case = AfterSale.objects.get(order=order); case.status='RESOLVED'; case.save(update_fields=['status'])
        self.assertEqual(release_due_income(now=future), 1)
        self.assertEqual(release_due_income(now=future), 0)
        hold.refresh_from_db(); self.provider_wallet.refresh_from_db()
        self.assertIsNotNone(hold.released_at)
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (1600,0))

    def test_release_requires_the_later_of_both_independent_deadlines(self):
        self.configure(4, 2)
        order = self.send('gift-clock-aftersale-later')
        deadline = order.completed_at + timedelta(hours=4)
        self.assertEqual(release_due_income(now=deadline - timedelta(microseconds=1)), 0)
        self.assertEqual(release_due_income(now=deadline), 1)
        self.assertEqual(release_due_income(now=deadline), 0)
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (1600, 0))

    def test_refund_uses_frozen_gift_earnings_and_does_not_release_refunded_amount(self):
        order = self.send('gift-clock-refund')
        preview = self.clients[2].get(f'/api/admin/orders/{order.pk}/refund-preview/', {'refund_amount':1000})
        self.assertEqual(preview.data['code'], 0, preview.data)
        result = self.clients[2].post(f'/api/admin/orders/{order.pk}/refund/', {'refund_amount':1000,
            'reason':'隔离礼物部分退款', 'plan_token':preview.data['data']['plan_token'],
            'client_request_id':'gift-clock-refund-part'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        hold = IncomeHold.objects.get(income_transaction__order=order)
        self.assertEqual((hold.amount, hold.recovered_amount), (1600,800))
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (0,800))
        benefit = self.clients[1].get('/api/wallet/provider-benefits/').data['data']['gift_records'][0]
        self.assertEqual((benefit['settlement_status'], benefit['frozen_income']), ('PARTIALLY_REFUNDED_FROZEN',800))
        self.assertEqual(release_due_income(now=order.completed_at+timedelta(hours=73)), 1)
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (800,0))

    def test_expired_window_blocks_new_case_and_new_admin_refund(self):
        self.configure(1,2)
        order = self.send('gift-clock-expired')
        Order.objects.filter(pk=order.pk).update(completed_at=timezone.now()-timedelta(hours=2))
        response = self.clients[0].post(f'/api/orders/orders/{order.pk}/aftersale/',
            {'reason':'过期售后', 'client_request_id':'gift-case-late'}, format='json')
        self.assertNotEqual(response.data.get('code', 400), 0)
        preview = self.clients[2].get(f'/api/admin/orders/{order.pk}/refund-preview/')
        self.assertFalse(preview.data['data']['eligible'])
        response = self.clients[2].post(f'/api/admin/orders/{order.pk}/refund/',
            {'reason':'过期退款', 'plan_token':preview.data['data']['plan_token']}, format='json')
        self.assertNotEqual(response.data.get('code', 400), 0)
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (0,1600))

    def test_zero_clocks_and_version_conflict(self):
        self.configure(0,0)
        stale = self.clients[2].put('/api/admin/config/settlement-clocks', {'aftersale_hours':1,
            'income_freeze_hours':1, 'expected_version':0}, format='json')
        self.assertEqual(stale.status_code, 409)
        order = self.send('gift-clock-zero')
        self.assertFalse(IncomeHold.objects.filter(income_transaction__order=order).exists())
        self.provider_wallet.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.provider_wallet.frozen_amount), (1600,0))

    def test_unrelated_due_hold_is_not_starved_by_open_gift_case(self):
        self.configure(1,1)
        first = self.send('gift-clock-blocked')
        second = self.send('gift-clock-ready')
        AfterSale.objects.create(order=first, account=self.accounts[0], reason='待核实')
        future = second.completed_at + timedelta(hours=2)
        self.assertEqual(release_due_income(now=future, limit=1), 1)
        self.assertIsNone(IncomeHold.objects.get(income_transaction__order=first).released_at)
        self.assertIsNotNone(IncomeHold.objects.get(income_transaction__order=second).released_at)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class PreciseGiftRefundLifecycleTest(APITransactionTestCase):
    setUp = GiftIncomeClocksTest.setUp
    _precise_gift_wallets = GiftIncomeClocksTest._precise_gift_wallets

    @skipUnlessDBFeature('has_select_for_update')
    def test_full_refund_uses_real_lifecycle_lock_and_notices(self):
        GiftIncomeClocksTest.test_precise_gift_full_refund_reverses_frozen_split_and_original_principal(self)

    @skipUnlessDBFeature('has_select_for_update')
    def test_gift_posted_mid_dashboard_scan_appears_on_next_read(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        from django.db import close_old_connections
        from console.dashboard import _precise_income_orders

        self._precise_gift_wallets()
        self.gift.price, self.gift.commission_rate = 2007, 7
        self.gift.save(update_fields=['price', 'commission_rate'])

        def send_gift():
            close_old_connections()
            try:
                return self.clients[0].post('/api/orders/gifts/send/', {
                    'gift_service_id': self.gift.pk, 'provider_id': self.accounts[1].pk, 'quantity': 1,
                    'expected_amount': 20070, 'coin_units_per_coin': 100, 'client_request_id': 'board-snapshot-gift',
                }, format='json')
            finally:
                close_old_connections()

        def post_after_totals(orders):
            with ThreadPoolExecutor(max_workers=1) as pool:
                sent = pool.submit(send_gift).result(timeout=20)
            self.assertEqual(sent.data['code'], 0, sent.data)
            return _precise_income_orders(orders)

        with patch('console.dashboard._precise_income_orders', side_effect=post_after_totals):
            before = self.clients[2].get('/api/admin/dashboard/player').data['data']
        after = self.clients[2].get('/api/admin/dashboard/player').data['data']
        self.assertEqual((before['income_coin_units_per_coin'], before['kpi']['gift_amount'], before['rank']['income']),
                         (10, 0, []))
        self.assertEqual((after['income_coin_units_per_coin'], after['kpi']['gift_amount'],
                          [row['value'] for row in after['rank']['income']]), (100, 2007, [18666]))
