"""Real MySQL races across booking, state transition and wallet debit."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic, sleep
from unittest import skipUnless

from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_statements, require_disposable_mysql
from console.capacity_config import save_capacity
from engagement.models import PointFundingLot
from orders.models import Order, OrderFinancialLock, Reservation
from orders.services import count_capacity_orders
from orders.tests.factories import make_provider, make_service, make_user, make_wallet
from users.models import EscortProfile
from wallet.models import Transaction, Wallet

URL = '/api/orders/reservations/'


@skipUnless(connection.vendor == 'mysql', 'Requires real MySQL row locks')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False)
class ReservationMySQLConcurrencyTest(TransactionTestCase):
    def setUp(self):
        require_disposable_mysql(connection)
        OrderFinancialLock.objects.get_or_create(pk=1)
        from console.reservation_deadlines import save_deadlines
        save_deadlines(30, 60, 0, lambda *_: None)
        self.boss = make_user()
        self.other = make_user()
        self.provider = make_provider(deposit_mode='EARNINGS')
        self.boss_account = self.bind(self.boss)
        self.other_account = self.bind(self.other)
        self.provider_account = self.bind(self.provider)
        EscortProfile.objects.filter(user=self.provider).update(account=self.provider_account)
        self.wallet = self.fund(self.boss, self.boss_account)
        self.other_wallet = self.fund(self.other, self.other_account)
        self.service = make_service(price=1000)
        from orders.timeout import current_timeout_config
        current_timeout_config()
        from engagement.services import config
        config()
        self.tokens = {account.pk: issue_account_tokens(account)[0] for account in
                       (self.boss_account, self.other_account, self.provider_account)}
        start = (timezone.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        self.payload = {'provider_account_id': self.provider_account.pk, 'service_id': self.service.pk,
                        'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=2)).isoformat(),
                        'game_rounds': 2}

    @staticmethod
    def bind(user):
        account = get_or_create_account_for_legacy_user(user)
        link_legacy_relations(user, account)
        return account

    @staticmethod
    def fund(user, account):
        wallet = make_wallet(user, balance=100000)
        wallet.account = account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.create(account=account, source_key=f'reservation-race-{account.pk}',
                                       kind=PointFundingLot.Kind.PREPAID, remaining=wallet.balance)
        return wallet

    def post(self, account_id, path, data):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + self.tokens[account_id])
        return client.post(path, data, format='json').data

    def race(self, requests):
        barrier = Barrier(len(requests))
        def worker(args):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return self.post(*args)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(worker, requests))

    def create(self):
        response = self.post(self.boss_account.pk, URL, self.payload)
        self.assertEqual(response['code'], 0, response)
        return response['data']['id']

    def test_concurrent_customers_cannot_reserve_same_provider_slot(self):
        results = self.race([(account.pk, URL, self.payload) for account in (self.boss_account, self.other_account)])
        self.assertEqual(sorted(result['code'] for result in results), [0, 409], results)
        self.assertEqual(Reservation.objects.filter(provider_account=self.provider_account, status='PENDING').count(), 1)

    def test_team_and_single_compete_for_secondary_provider_slot(self):
        other_provider = make_provider(deposit_mode='EARNINGS')
        other_account = self.bind(other_provider)
        EscortProfile.objects.filter(user=other_provider).update(account=other_account)
        team_service = make_service(price=1000, billing_provider_count=2, fulfillment_provider_count=2, price_unit='份')
        team = {**self.payload, 'service_id': team_service.pk,
                'provider_account_ids': [self.provider_account.pk, other_account.pk], 'game_rounds': 1}
        single = {**self.payload, 'provider_account_id': other_account.pk}
        results = self.race([(self.boss_account.pk, URL, team), (self.other_account.pk, URL, single)])
        self.assertEqual(sorted(row['code'] for row in results), [0, 409], results)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_opposite_team_order_cannot_double_book_or_deadlock(self):
        other_provider = make_provider(deposit_mode='EARNINGS')
        other_account = self.bind(other_provider)
        EscortProfile.objects.filter(user=other_provider).update(account=other_account)
        team_service = make_service(price=1000, billing_provider_count=2, fulfillment_provider_count=2, price_unit='份')
        first = {**self.payload, 'service_id': team_service.pk, 'game_rounds': 1,
                 'provider_account_ids': [self.provider_account.pk, other_account.pk]}
        second = {**first, 'provider_account_id': other_account.pk,
                  'provider_account_ids': [other_account.pk, self.provider_account.pk]}
        results = self.race([(self.boss_account.pk, URL, first), (self.other_account.pk, URL, second)])
        self.assertEqual(sorted(row['code'] for row in results), [0, 409], results)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_concurrent_conversions_create_one_order_and_debit_once(self):
        reservation_id = self.create()
        self.assertEqual(self.post(self.provider_account.pk, f'{URL}{reservation_id}/confirm/', {})['code'], 0)
        path = f'{URL}{reservation_id}/convert/'
        results = self.race([(self.boss_account.pk, path, {'client_request_id': key}) for key in ('race-one', 'race-two')])
        self.assertEqual(sum(result['code'] == 0 for result in results), 1, results)
        self.assertEqual(Order.objects.count(), 1)
        reservation = Reservation.objects.get(pk=reservation_id)
        self.assertEqual(reservation.status, 'CONVERTED')
        self.assertEqual(reservation.order.amount, 2000)
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 98000)
        self.assertEqual(Transaction.objects.filter(order=reservation.order, tx_type='PAY').count(), 1)

    def test_concurrent_confirmation_and_cancellation_have_one_result(self):
        reservation_id = self.create()
        results = self.race([
            (self.provider_account.pk, f'{URL}{reservation_id}/confirm/', {}),
            (self.boss_account.pk, f'{URL}{reservation_id}/cancel/', {'reason': '时间变更'}),
        ])
        # Cancel may legitimately follow confirmation; either terminal result
        # must be consistent with both successful operations and state logs.
        reservation = Reservation.objects.get(pk=reservation_id)
        self.assertEqual(reservation.status, 'CANCELLED')
        self.assertTrue(any(result['code'] == 0 for result in results), results)
        if all(result['code'] == 0 for result in results):
            self.assertTrue(reservation.confirmed_at)
        self.assertTrue(reservation.cancelled_at)
        self.assertIsNone(reservation.order_id)
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 100000)

    def test_confirmation_error_uses_the_locked_current_state_after_cancel(self):
        reservation_id = self.create()
        def confirm():
            close_old_connections()
            try:
                return self.post(self.provider_account.pk, f'{URL}{reservation_id}/confirm/', {})
            finally:
                close_old_connections()

        observer = connection.copy()
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            with transaction.atomic():
                Reservation.objects.select_for_update().get(pk=reservation_id)
                future = pool.submit(confirm)
                deadline = monotonic() + 4
                waiting = False
                while monotonic() < deadline:
                    waiting = bool(mysql_locking_statements(observer, 'orders_reservation'))
                    if waiting or future.done():
                        break
                    sleep(.05)
                self.assertTrue(waiting, 'Confirmation must wait on the real reservation row lock')
                cancelled = self.post(self.boss_account.pk, f'{URL}{reservation_id}/cancel/', {'reason': '时间变更'})
                self.assertEqual(cancelled['code'], 0, cancelled)
            rejected = future.result(timeout=20)
        finally:
            observer.close()
            pool.shutdown(wait=True)
        self.assertEqual(rejected['code'], 409, rejected)
        self.assertIn('已取消', rejected['msg'])
        self.assertNotIn('待确认', rejected['msg'])
        self.assertEqual(Reservation.objects.get(pk=reservation_id).status, Reservation.Status.CANCELLED)

    def test_confirmation_rechecks_deadline_after_waiting_for_provider_lock(self):
        reservation_id = self.create()
        def confirm():
            close_old_connections()
            try:
                return self.post(self.provider_account.pk, f'{URL}{reservation_id}/confirm/', {})
            finally:
                close_old_connections()

        observer = connection.copy()
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            with transaction.atomic():
                EscortProfile.objects.select_for_update().get(account=self.provider_account)
                future = pool.submit(confirm)
                deadline = monotonic() + 4
                waiting = False
                while monotonic() < deadline:
                    waiting = bool(mysql_locking_statements(observer, 'users_escortprofile'))
                    if waiting or future.done():
                        break
                    sleep(.05)
                self.assertTrue(waiting, 'Confirmation must wait on the provider row')
                # Simulate the passage of the configured deadline while the
                # request is blocked, without sleeping for the whole window.
                Reservation.objects.filter(pk=reservation_id).update(
                    confirmation_deadline=timezone.now()-timedelta(seconds=1))
            result = future.result(timeout=20)
        finally:
            observer.close()
            pool.shutdown(wait=True)
        self.assertEqual(result['code'], 409, result)
        booking = Reservation.objects.get(pk=reservation_id)
        self.assertEqual((booking.status, booking.confirmed_at, booking.payment_deadline), ('EXPIRED', None, None))
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 100000)

    def test_concurrent_future_conversions_only_consume_their_own_schedule(self):
        save_capacity(1, 0, lambda *_: None)
        first = self.create()
        start = timezone.datetime.fromisoformat(self.payload['start_time']) + timedelta(days=1)
        later = {**self.payload, 'start_time': start.isoformat(),
                 'end_time': (start + timedelta(hours=2)).isoformat()}
        response = self.post(self.other_account.pk, URL, later)
        self.assertEqual(response['code'], 0, response)
        second = response['data']['id']
        for reservation_id in (first, second):
            response = self.post(self.provider_account.pk, f'{URL}{reservation_id}/confirm/', {})
            self.assertEqual(response['code'], 0, response)

        results = self.race([
            (self.boss_account.pk, f'{URL}{first}/convert/', {'client_request_id': 'future-first'}),
            (self.other_account.pk, f'{URL}{second}/convert/', {'client_request_id': 'future-second'}),
        ])

        self.assertEqual([result['code'] for result in results], [0, 0], [result['msg'] for result in results])
        order_ids = [result['data']['order']['id'] for result in results]
        self.assertEqual(len(set(order_ids)), 2)
        self.assertEqual(dict(Reservation.objects.filter(status='CONVERTED').values_list('pk', 'order_id')),
                         dict(zip((first, second), order_ids)))
        self.assertEqual(count_capacity_orders(self.provider_account), 0)
        self.assertCountEqual(Transaction.objects.filter(tx_type='PAY').values_list('order_id', 'wallet_id', 'amount'),
                              [(order_ids[0], self.wallet.pk, -2000), (order_ids[1], self.other_wallet.pk, -2000)])
        for wallet in (self.wallet, self.other_wallet):
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 98000)

    def test_future_conversion_and_direct_order_commit_with_only_one_active_capacity(self):
        save_capacity(1, 0, lambda *_: None)
        direct_service = make_service(name='普通下单服务', price=1200)
        reservation_id = self.create()
        response = self.post(self.provider_account.pk, f'{URL}{reservation_id}/confirm/', {})
        self.assertEqual(response['code'], 0, response)

        converted, direct = self.race([
            (self.boss_account.pk, f'{URL}{reservation_id}/convert/', {'client_request_id': 'reservation-payment'}),
            (self.other_account.pk, '/api/orders/create/', {
                'service_id': direct_service.pk, 'provider_ids': [self.provider_account.pk],
                'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'direct-order-payment',
            }),
        ])

        self.assertEqual([converted['code'], direct['code']], [0, 0], (converted['msg'], direct['msg']))
        booked_order = Reservation.objects.get(pk=reservation_id, status='CONVERTED').order
        self.assertEqual(booked_order.pk, converted['data']['order']['id'])
        live_order = Order.objects.get(pk=direct['data']['id'], provider_account=self.provider_account)
        self.assertEqual(live_order.status, Order.Status.GRABBED)
        self.assertEqual(count_capacity_orders(self.provider_account), 1)
        self.assertCountEqual(Transaction.objects.filter(tx_type='PAY').values_list('order_id', 'wallet_id', 'amount'),
                              [(booked_order.pk, self.wallet.pk, -2000), (live_order.pk, self.other_wallet.pk, -1200)])
        self.wallet.refresh_from_db()
        self.other_wallet.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.other_wallet.balance), (98000, 98800))
