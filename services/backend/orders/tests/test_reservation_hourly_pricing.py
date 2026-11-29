from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from rest_framework.test import APIClient

from club_accounts.tokens import issue_account_tokens
from coupons.models import Coupon, UserCoupon
from orders.models import Order, Reservation
from orders.tests.factories import make_boss_type, make_promotion
from orders.tests.test_reservation_api import LIST_URL, ReservationApiTestBase, iso, prepare_reservation_payment, slot
from wallet.models import SystemConfig, Transaction, Wallet, WALLET_COIN_UNITS_KEY


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                   BOSS_FUNDING_SELECTION_ENABLED=False, KOOK_ENABLED=False,
                   WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class ReservationHourlyPricingTest(ReservationApiTestBase):
    def setUp(self):
        super().setUp()
        self.service.price_unit = '小时'
        self.service.price = 10100  # 1010 store coins per hour
        self.service.save(update_fields=['price_unit', 'price'])
        prepare_reservation_payment(self.boss_account)
        self.boss_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss_account)[0])
        self.provider_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider_account)[0])

    def create_and_confirm(self, minutes, rounds=1):
        start = slot(hour=10)
        result = self.boss_client.post(LIST_URL, self.create_payload(
            start_time=iso(start), end_time=iso(start + timedelta(minutes=minutes)), game_rounds=rounds), format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        path = f"{LIST_URL}{result.data['data']['id']}/"
        confirmed = self.provider_client.post(path + 'confirm/', {}, format='json')
        self.assertEqual(confirmed.data['code'], 0, confirmed.data)
        return result.data['data'], path

    def test_fractional_hours_do_not_create_booking_or_consume_money(self):
        start = slot(hour=10)
        durations = [timedelta(minutes=minutes) for minutes in (15, 30, 75, 90)]
        durations.append(timedelta(hours=1, seconds=1))
        for duration in durations:
            with self.subTest(duration=duration):
                response = self.boss_client.post(LIST_URL, self.create_payload(start_time=iso(start),
                    end_time=iso(start + duration)), format='json')
                self.assertNotEqual(response.data['code'], 0, response.data)
                if not duration.seconds % 60:
                    self.assertIn('整小时', response.data['msg'])
        self.assertFalse(Reservation.objects.exists())
        self.assertFalse(Order.objects.exists())
        wallet = Wallet.objects.get(account=self.boss_account)
        self.assertEqual(wallet.balance, 100000)
        self.assertFalse(Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.PAY).exists())

    def test_one_whole_hour_pays_quote_using_booked_duration(self):
        reservation, path = self.create_and_confirm(60, rounds=7)
        self.assertEqual(reservation['estimated_amount'], 10100)
        quote = self.boss_client.get(path + 'quote/').data['data']
        self.assertEqual((quote['original_amount'], quote['amount']), (10100, 10100))
        result = self.boss_client.post(path + 'convert/', {
            'discount_selection_token': quote['discount_selection_token'],
            'expected_amount': quote['amount'], 'client_request_id': 'hourly-whole'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        order = Order.objects.get(pk=result.data['data']['order']['id'])
        self.assertEqual((order.original_amount, order.amount), (10100, 10100))
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 89900)

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_precise_hourly_quote_and_payment_replay_keep_original_service_terms(self):
        from engagement.default_funding_refunds import verified_sources
        from engagement.models import DefaultPaymentPointsSnapshot

        reservation, path = self.create_and_confirm(60)
        self.assertEqual(reservation['estimated_amount'], 10100)
        old_quote = self.boss_client.get(path + 'quote/').data['data']
        self.assertEqual(old_quote['amount'], 10100)
        wallet = Wallet.objects.get(account=self.boss_account)
        wallet.coin_units_per_coin, wallet.balance = 100, 1000000
        wallet.save(update_fields=['coin_units_per_coin', 'balance'])
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        staff_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.staff_account)[0])
        for client in (self.boss_client, self.provider_client, staff_client):
            for response in (client.get(path), client.get(LIST_URL)):
                self.assertEqual(response.data['code'], 0, response.data)
                data = response.data['data']
                detail = data['items'][0] if 'items' in data else data
                self.assertEqual((detail['estimated_amount'], detail.get('estimated_amount_coin_units_per_coin')),
                                 (101000, 100))
        self.assertEqual(Reservation.objects.get(pk=reservation['id']).estimated_amount, 10100)
        response = self.boss_client.get(path + 'quote/')
        self.assertEqual(response.data['code'], 0, response.data)
        quote = response.data['data']
        self.assertEqual((quote['coin_units_per_coin'], quote['amount'], quote['wallet_balance']),
                         (100, 101000, 1000000))
        self.assertEqual(quote['service'], old_quote['service'])
        old = {'expected_amount': old_quote['amount'], 'expected_service': old_quote['service'],
               'discount_selection_token': old_quote['discount_selection_token'], 'client_request_id': 'hourly-precise'}
        rejected = self.boss_client.post(path + 'convert/', old, format='json')
        self.assertEqual((rejected.status_code, rejected.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'))
        self.assertFalse(Order.objects.exists())
        payload = {**old, 'expected_amount': quote['amount'], 'coin_units_per_coin': quote['coin_units_per_coin'],
                   'discount_selection_token': quote['discount_selection_token']}
        obsolete_service = {**payload, 'expected_service': {**quote['service'], 'unit_price': 10000}}
        obsolete_amount = {**payload, 'expected_amount': 100000}
        for body, code in ((obsolete_service, 'SERVICE_CHANGED'), (obsolete_amount, 'PRICE_CHANGED')):
            rejected = self.boss_client.post(path + 'convert/', body, format='json')
            self.assertEqual((rejected.status_code, rejected.data.get('errorCode')), (409, code), rejected.data)
            self.assertFalse(Order.objects.exists())
        paid = self.boss_client.post(path + 'convert/', payload, format='json')
        self.assertEqual(paid.data['code'], 0, paid.data)
        data = paid.data['data']
        self.assertEqual((data['reservation']['estimated_amount'],
                          data['reservation']['estimated_amount_coin_units_per_coin']), (101000, 100))
        order = Order.objects.get(pk=data['order']['id'])
        debit = order.transactions.get(tx_type='PAY')
        self.assertEqual((order.amount, debit.amount, debit.coin_units_per_coin, debit.balance_before, debit.balance_after),
                         (10100, -101000, 100, 1000000, 899000))
        self.assertEqual(data['payment'], {'transaction_id': debit.pk, 'amount': 101000, 'coin_units_per_coin': 100})
        self.assertEqual(order.precise_settlement.payment_id, debit.pk)
        snapshot = DefaultPaymentPointsSnapshot.objects.get(order=order)
        self.assertEqual(snapshot.coin_units_per_coin, 100)
        self.assertEqual(sum(row.amount for row in verified_sources(order, snapshot, lock=False)), 101000)
        recovered = self.boss_client.post(path + 'convert/', payload, format='json')
        self.assertEqual(recovered.data['fundResult']['data'], data)
        self.assertEqual(order.transactions.filter(tx_type='PAY').count(), 1)

    def test_hourly_experience_rejects_precise_quote_without_creating_order(self):
        self.service.service_type = 'EXPERIENCE'
        self.service.experience_kind = 'NEW_FIRST'
        self.service.platform = 'PC'
        self.service.save(update_fields=['service_type', 'experience_kind', 'platform'])
        _, path = self.create_and_confirm(60)
        old_quote = self.boss_client.get(path + 'quote/')
        self.assertEqual(old_quote.data['code'], 0, old_quote.data)
        Wallet.objects.filter(account=self.boss_account).update(coin_units_per_coin=100, balance=1000000)
        quote = self.boss_client.get(path + 'quote/')
        self.assertEqual(quote.status_code, 409, quote.data)
        self.assertFalse(Order.objects.exists())

    def test_staff_precise_hourly_payment_and_unstarted_full_refund_release_original_slot(self):
        self.exercise_staff_hourly_prestart_refund()

    def test_staff_legacy_hourly_payment_refunds_into_hundredths_with_original_source_proof(self):
        self.exercise_staff_hourly_prestart_refund(upgrade_after_payment=True)

    def exercise_staff_hourly_prestart_refund(self, *, upgrade_after_payment=False):
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from engagement.default_funding_refunds import verified_sources
        from engagement.models import DefaultPaymentPointsSnapshot, DefaultPaymentSource
        from site_messages.models import OrderRefundNotice
        from stores.db import transaction

        reservation, path = self.create_and_confirm(60)
        wallet = Wallet.objects.get(account=self.boss_account)
        if not upgrade_after_payment:
            wallet.coin_units_per_coin, wallet.balance = 100, 1000000
            wallet.save(update_fields=['coin_units_per_coin', 'balance'])
        role = self.staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'order:refund']
        role.save(update_fields=['permissions'])
        staff = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.staff_account)[0])
        response = staff.get(path + 'quote/')
        self.assertEqual(response.data['code'], 0, response.data)
        quote = response.data['data']
        payload = {'client_request_id': 'hourly-staff-precise', 'expected_amount': quote['amount'],
            'expected_service': quote['service'],
            **({'coin_units_per_coin': quote['coin_units_per_coin']} if not upgrade_after_payment else {}),
            'discount_selection_token': quote['discount_selection_token'], 'boss_confirmation': '老板确认整小时预约'}
        response = staff.post(path + 'convert/', payload, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        data = response.data['data']
        order = Order.objects.get(pk=data['order']['id'])
        debit = order.transactions.get(tx_type='PAY')
        self.assertEqual((debit.wallet_id, debit.operator_account_id, debit.amount, debit.coin_units_per_coin),
                         (wallet.pk, None, -10100, 10) if upgrade_after_payment else
                         (wallet.pk, self.staff_account.pk, -101000, 100))
        if upgrade_after_payment:
            wallet.refresh_from_db()
            wallet.coin_units_per_coin = 100
            wallet.balance *= 10
            wallet.save(update_fields=['coin_units_per_coin', 'balance'])
        preview = staff.get(f'/api/admin/orders/{order.pk}/refund-preview/')
        self.assertEqual(preview.data['code'], 0, preview.data)
        refund_url = f'/api/admin/orders/{order.pk}/refund/'
        refund_payload = {'plan_token': preview.data['data']['plan_token'], 'reason': '隔离开工前原路退回',
                          'client_request_id': 'hourly-staff-precise-refund'}
        with self.captureOnCommitCallbacks(execute=True):
            returned = staff.post(refund_url, refund_payload, format='json')
        self.assertEqual(returned.data['code'], 0, returned.data)
        order.refresh_from_db()
        wallet.refresh_from_db()
        refund = order.refund_records.get()
        credit = refund.customer_transaction
        self.assertEqual((order.status, order.payment_status, wallet.balance), ('CANCELLED', 'REFUNDED', 1000000))
        self.assertEqual((refund.amount, credit.amount, credit.coin_units_per_coin), (10100, 101000, 100))
        snapshot = DefaultPaymentPointsSnapshot.objects.get(order=order)
        self.assertEqual(sum(row.refunded_amount for row in verified_sources(order, snapshot, lock=False)), -debit.amount)
        self.assertEqual(verify_refund_wallet_event(refund).pk, credit.pk)
        notices = OrderRefundNotice.objects.filter(refund=refund, wallet_transaction=credit, message__isnull=False)
        self.assertEqual(set(notices.values_list('account_id', flat=True)), {self.boss_account.pk, self.provider_account.pk})
        for client, url in ((staff, f'/api/admin/orders/{order.pk}/'),
                            (self.boss_client, f'/api/orders/orders/{order.pk}/')):
            detail = client.get(url).data['data']
            self.assertEqual(detail['refund_summary']['records'][0]['wallet_credit'],
                             {'amount': 101000, 'coin_units_per_coin': 100, 'transaction_id': credit.pk})
        end = credit.created_at + timedelta(seconds=1)
        self.assertEqual(period_revenue(debit.created_at, end)['net_units'], 0)
        with transaction.atomic():
            source = DefaultPaymentSource.objects.get(snapshot=snapshot)
            DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=source.refunded_amount - 1)
            self.assertIn(order.pk, period_revenue(debit.created_at, end)['invalid_order_ids'])
            self.assertNotEqual(staff.post(refund_url, refund_payload, format='json').data['code'], 0)
            transaction.set_rollback(True)
        self.assertEqual(staff.post(refund_url, refund_payload, format='json').data['code'], 0)
        self.assertEqual(staff.post(path + 'convert/', payload, format='json').data['fundResult']['data'], data)
        self.assertEqual(order.transactions.filter(tx_type='REFUND').count(), 1)
        closed = self.boss_client.get(path).data['data']
        self.assertEqual((closed['status'], closed['order']), ('CONVERTED', order.pk))
        rebooked = self.boss_client.post(LIST_URL, self.create_payload(
            start_time=reservation['start_time'], end_time=reservation['end_time']), format='json')
        self.assertEqual(rebooked.data['code'], 0, rebooked.data)

    def test_two_hours_and_changed_duration_reject_stale_token(self):
        reservation, path = self.create_and_confirm(120, rounds=1)
        self.assertEqual(reservation['estimated_amount'], 20200)
        quote = self.boss_client.get(path + 'quote/').data['data']
        self.assertEqual(quote['original_amount'], 20200)
        booking = Reservation.objects.get(pk=reservation['id'])
        Reservation.objects.filter(pk=booking.pk).update(
            duration_minutes=60, end_time=booking.start_time + timedelta(minutes=60))
        result = self.boss_client.post(path + 'convert/', {
            'discount_selection_token': quote['discount_selection_token'],
            'expected_amount': quote['amount'], 'client_request_id': 'hourly-stale'}, format='json')
        self.assertNotEqual(result.data.get('code', result.status_code), 0)
        self.assertFalse(Order.objects.exists())
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 100000)

    def test_inconsistent_stored_duration_cannot_be_quoted_or_paid(self):
        reservation, path = self.create_and_confirm(120)
        quote = self.boss_client.get(path + 'quote/').data['data']
        Reservation.objects.filter(pk=reservation['id']).update(duration_minutes=60)
        response = self.boss_client.get(path + 'quote/')
        self.assertEqual(response.status_code, 400)
        result = self.boss_client.post(path + 'convert/', {
            'discount_selection_token': quote['discount_selection_token'],
            'client_request_id': 'hourly-inconsistent'}, format='json')
        self.assertEqual(result.status_code, 400)
        self.assertFalse(Order.objects.exists())
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 100000)

    def test_old_unpaid_fractional_booking_cannot_be_quoted_or_paid(self):
        reservation, path = self.create_and_confirm(120)
        booking = Reservation.objects.get(pk=reservation['id'])
        Reservation.objects.filter(pk=booking.pk).update(
            duration_minutes=90, end_time=booking.start_time + timedelta(minutes=90))
        quote = self.boss_client.get(path + 'quote/')
        convert = self.boss_client.post(path + 'convert/', {'client_request_id': 'fractional-record'}, format='json')
        for response in (quote, convert):
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('整小时', str(response.data))
        self.assertFalse(Order.objects.exists())
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 100000)

    def test_old_paid_fractional_booking_replays_original_receipt(self):
        with patch('orders.reservation_pricing.hourly_purchase_minutes', return_value=90):
            _, path = self.create_and_confirm(90)
            quote = self.boss_client.get(path + 'quote/').data['data']
            payload = {'discount_selection_token': quote['discount_selection_token'], 'expected_amount': 15150,
                       'client_request_id': 'paid-before-hour-policy'}
            first = self.boss_client.post(path + 'convert/', payload, format='json')
        self.assertEqual(first.data['code'], 0, first.data)
        order_id = first.data['data']['order']['id']
        replay = self.boss_client.post(path + 'convert/', payload, format='json')
        self.assertEqual(replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', replay.data)
        self.assertEqual(replay.data['fundResult'], first.data)
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 84850)
        self.assertEqual(Transaction.objects.filter(order_id=order_id, tx_type=Transaction.TxType.PAY).count(), 1)

    def test_discount_and_amount_coupon_are_recalculated_on_hourly_price(self):
        self.boss_account.boss_type = make_boss_type(discount_rate=85)
        self.boss_account.save(update_fields=['boss_type'])
        coupon = Coupon.objects.create(name='满减', discount_type='DIRECT', amount=500)
        owned = UserCoupon.objects.create(account=self.boss_account, coupon=coupon)
        _, path = self.create_and_confirm(60)
        quote = self.boss_client.get(path + 'quote/').data['data']
        # 1010 store coins * 85% rounds up to 859, then minus 50.
        self.assertEqual((quote['original_amount'], quote['amount']), (10100, 8090))
        result = self.boss_client.post(path + 'convert/', {
            'discount_selection_token': quote['discount_selection_token'],
            'expected_amount': 8090, 'client_request_id': 'hourly-coupon'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        order = Order.objects.get(pk=result.data['data']['order']['id'])
        self.assertEqual((order.original_amount, order.amount), (10100, 8090))
        owned.refresh_from_db()
        self.assertEqual((owned.status, owned.order_id), ('USED', order.pk))

    def test_hour_limited_rate_coupon_does_not_discount_second_hour(self):
        coupon = Coupon.objects.create(name='一小时九折', discount_type='RATE', amount=1,
                                       discount_rate=90, limit_units=1)
        owned = UserCoupon.objects.create(account=self.boss_account, coupon=coupon)
        _, path = self.create_and_confirm(120)
        quote = self.boss_client.get(path + 'quote/').data['data']
        choice = next(item for item in quote['discount_options'] if item['coupon_id'] == owned.pk)
        self.assertEqual((choice['original_amount'], choice['coupon_discount'], choice['amount']),
                         (20200, 1010, 19190))
        result = self.boss_client.post(path + 'convert/', {
            'discount_selection_token': choice['selection_token'],
            'expected_amount': choice['amount'], 'client_request_id': 'hourly-capped-coupon'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(Order.objects.get(pk=result.data['data']['order']['id']).amount, 19190)

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False)
    def test_legacy_pricing_still_uses_booking_duration(self):
        reservation, path = self.create_and_confirm(120, rounds=2)
        quote = self.boss_client.get(path + 'quote/').data['data']
        self.assertEqual((reservation['estimated_amount'], quote['amount']), (20200, 20200))
        result = self.boss_client.post(path + 'convert/', {
            'expected_amount': quote['amount'], 'client_request_id': 'hourly-legacy'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(Order.objects.get(pk=result.data['data']['order']['id']).amount, 20200)

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False)
    def test_legacy_hourly_checkout_selects_one_rate_and_rounds_up(self):
        self.boss_account.boss_type = make_boss_type(discount_rate=85)
        self.boss_account.save(update_fields=['boss_type'])
        make_promotion(title='95折', discount_rate=95)
        _, path = self.create_and_confirm(60)
        quote = self.boss_client.get(path + 'quote/').data['data']
        self.assertEqual((quote['original_amount'], quote['boss_discount'], quote['promo_discount'], quote['amount']),
                         (10100, 1510, 0, 8590))
        result = self.boss_client.post(path + 'convert/', {
            'expected_amount': 8590, 'client_request_id': 'hourly-one-rate'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(Order.objects.get(pk=result.data['data']['order']['id']).amount, 8590)
