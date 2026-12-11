"""Verify H5 payment admission and existing business during a real control shutdown."""
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

import pymysql
from django.conf import settings
from django.db import DatabaseError, InterfaceError, connections
from django.test import TransactionTestCase, override_settings

from common.mysql_test_support import require_disposable_mysql
from orders.models import Order, Reservation, ReservationClockReceipt
from wallet.models import IdempotencyKey

from . import test_h5_order_entitlement as ordinary
from . import test_h5_reservation_entitlement as reservation
from .context import resolve_store, store_context
from .license_snapshot import business_status
from .models import PlatformAccount, StoreLicenseCode, StoreLicenseContract
from .routing_snapshot import lookup as routing_snapshot
from .test_certificate_admission_mysql import _stop_registered_control

ALIASES = {'default', 'store_a', 'store_b'}
CREATE = '/api/orders/create/'
CURRENT = '/api/stores/current/'


@skipUnless(
    settings.ISOLATED_CONTROL_PLANE and ALIASES.issubset(settings.DATABASES)
    and getattr(settings, 'SA14_TEST_CONTROL_INSTANCE', None)
    and all(settings.DATABASES[alias]['ENGINE'] == 'django.db.backends.mysql' for alias in ALIASES),
    'requires the registered, separate SA14 control daemon and two MySQL tenant schemas',
)
@override_settings(
    H5_ORDER_ENTITLEMENT_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True, LICENSE_SNAPSHOT_CACHE_ENABLED=True,
    ALLOWED_HOSTS=['*'], STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
)
class H5PhysicalControlOutageTests(TransactionTestCase):
    databases = ALIASES & settings.DATABASES.keys()
    ok = ordinary.H5OrderEntitlementTests.ok
    open_contract = ordinary.H5OrderEntitlementTests.open_contract
    entitlement = ordinary.H5OrderEntitlementTests.entitlement
    assert_funds = ordinary.H5OrderEntitlementTests.assert_funds
    assert_replay = ordinary.H5OrderEntitlementTests.assert_replay
    prepare_reservation = reservation.H5ReservationEntitlementTests.prepare_reservation
    confirm = reservation.H5ReservationEntitlementTests.confirm
    confirmed = reservation.H5ReservationEntitlementTests.confirmed
    payment = reservation.H5ReservationEntitlementTests.payment

    def setUp(self):
        from engagement.models import ClubOperationConfig
        ClubOperationConfig.objects.get_or_create(pk=1)
        for alias in ALIASES:
            require_disposable_mysql(connections[alias])
        ordinary.H5OrderEntitlementTests.setUp(self)

    def warm_license(self, store):
        actor = PlatformAccount.objects.get(username='h5-order-contract-reviewer')
        contract = StoreLicenseContract.objects.create(
            store=store, amount_due_fen=0, created_by=actor, updated_by=actor,
        )
        starts = self.now - timedelta(days=1)
        StoreLicenseCode.objects.create(
            store=store, contract=contract, code_digest=sha256(store.slug.encode()).hexdigest(),
            tier='PRO', kind='INITIAL', starts_at=starts, ends_at=starts + timedelta(days=365),
            activated_at=starts, activated_by_id=1, created_by=actor,
        )
        with store_context(store):
            license_ = business_status(store)
            self.assertEqual((license_['status'], license_['license_source']), ('ACTIVE', 'ONLINE'))

    def prepare_case(self, store, host, initial_balance, price, *, end):
        self.open_contract(store, end=end)
        self.warm_license(store)
        boss, provider, booking = self.prepare_reservation(store, host, initial_balance, price)
        terms = self.entitlement(boss)
        self.assertTrue(terms['can_create_order'])

        ordinary_body = {
            'client_request_id': 'physical-h5-ordinary-paid',
            'service_id': booking['service_id'], 'provider_id': booking['provider_account_id'],
            'expected_amount': price, 'coin_units_per_coin': 10,
        }
        ordinary_response = boss.post(CREATE, ordinary_body, format='json')
        order = self.ok(ordinary_response)
        paid_path = self.confirmed(boss, provider, booking)
        paid_body = self.payment(boss, paid_path, 'physical-h5-reservation-paid')
        paid_response = boss.post(paid_path + 'convert/', paid_body, format='json')
        self.assertEqual(self.ok(paid_response)['order']['payment_status'], Order.PaymentStatus.PAID)

        later = {**booking, **{
            key: (datetime.fromisoformat(booking[key]) + timedelta(hours=2)).isoformat()
            for key in ('start_time', 'end_time')
        }, 'decision_key': 'physical-h5-reservation-awaiting-payment'}
        unpaid_path = self.confirmed(boss, provider, later)
        unpaid_body = self.payment(boss, unpaid_path, 'physical-h5-reservation-unpaid')
        fresh_booking = {**booking, **{
            key: (datetime.fromisoformat(booking[key]) + timedelta(hours=4)).isoformat()
            for key in ('start_time', 'end_time')
        }, 'decision_key': 'physical-h5-new-booking'}
        resolve_store(store.slug)
        return SimpleNamespace(
            store=store, boss=boss, provider=provider, price=price, wallet_before=initial_balance, terms=terms,
            order_path=f"/api/orders/orders/{order['id']}/", ordinary_body=ordinary_body,
            ordinary_receipt=ordinary_response.data, new_ordinary={
                **ordinary_body, 'client_request_id': 'physical-h5-new-ordinary',
            }, paid_path=paid_path, paid_body=paid_body, reservation_receipt=paid_response.data,
            unpaid_path=unpaid_path, unpaid_body=unpaid_body, fresh_booking=fresh_booking,
        )

    def identity(self, alias):
        connection = connections[alias]
        with connection.cursor() as cursor:
            cursor.execute('SELECT DATABASE(), @@server_uuid, CONNECTION_ID()')
            name, uuid, session = cursor.fetchone()
        self.assertEqual(name, connection.settings_dict['NAME'])
        return name, uuid, session

    def assert_reservation_replay(self, case):
        replay = case.boss.post(case.paid_path + 'convert/', case.paid_body, format='json')
        self.assertEqual(replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', replay.data)
        self.assertEqual(replay.data['fundResult'], case.reservation_receipt)

    def assert_refused(self, response, status, code):
        self.assertEqual((response.status_code, response.data.get('errorCode')), (status, code), response.data)

    def assert_ledger(self, case, count):
        payments = [(-case.price, case.wallet_before - index * case.price,
                     case.wallet_before - (index + 1) * case.price) for index in range(count)]
        balance = case.wallet_before - count * case.price
        self.assert_funds(case.store, balance, payments)
        self.assertEqual(self.ok(case.boss.get('/api/wallet/info/'))['balance'], balance)
        return payments

    def verify_existing_order(self, case):
        self.assertEqual(self.ok(case.provider.post(case.order_path + 'start/', {}, format='json'))['status'],
                         Order.Status.IN_SERVICE)
        self.assertEqual(self.ok(case.provider.post(case.order_path + 'complete/', {}, format='json'))['status'],
                         Order.Status.COMPLETED)
        self.assertEqual(self.ok(case.boss.get(case.order_path))['status'], Order.Status.COMPLETED)
        aftersale_path = case.order_path + 'aftersale/'
        body = {'client_request_id': 'physical-h5-aftersale', 'reason': '核对已付服务'}
        opened = self.ok(case.boss.post(aftersale_path, body, format='json'))
        self.assertEqual(opened['status'], 'OPEN')
        self.assertEqual(self.ok(case.boss.get(aftersale_path))['id'], opened['id'])
        self.assertEqual(self.ok(case.boss.post(aftersale_path, body, format='json'))['id'], opened['id'])
        return opened['id']

    def verify_offline(self, case):
        snapshot = routing_snapshot(case.store.slug)
        self.assertEqual((snapshot.pk, snapshot.database_alias), (case.store.pk, case.store.database_alias))
        with store_context(case.store):
            license_ = business_status(case.store)
            self.assertEqual((license_['status'], license_['license_source']), ('ACTIVE', 'CACHE'))
        response = case.boss.get(CURRENT)
        current = self.ok(response)
        self.assertEqual((current['slug'], response['Cache-Control']), (case.store.slug, 'no-store'))
        self.assertEqual(current['boss_h5'], {'entitlement': None, 'errorCode': 'H5_ENTITLEMENT_UNAVAILABLE'})
        self.assert_replay(case.boss, case.ordinary_body, case.ordinary_receipt)
        self.assert_reservation_replay(case)
        self.assertEqual(self.ok(case.boss.get(case.paid_path))['status'], Reservation.Status.CONVERTED)

        self.assert_refused(case.boss.post(CREATE, case.new_ordinary, format='json'),
                            503, 'H5_ENTITLEMENT_UNAVAILABLE')
        self.assert_refused(case.boss.post(reservation.RESERVATIONS, case.fresh_booking, format='json'),
                            503, 'STORE_CLOSURE_STATUS_UNAVAILABLE')
        self.assert_refused(case.boss.post(case.unpaid_path + 'convert/', case.unpaid_body, format='json'),
                            503, 'H5_ENTITLEMENT_UNAVAILABLE')
        self.assertEqual(self.ok(case.boss.get(case.unpaid_path))['status'], Reservation.Status.CONFIRMED)
        with store_context(case.store):
            self.assertEqual(Reservation.objects.count(), 2)
            self.assertFalse(ReservationClockReceipt.objects.filter(
                decision_key__in=[case.fresh_booking['decision_key'], case.unpaid_body['client_request_id']],
            ).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=[
                case.new_ordinary['client_request_id'], case.unpaid_body['client_request_id'],
            ]).exists())

        aftersale = self.verify_existing_order(case)
        print(f'H5 offline {case.store.slug} wallet PAY={self.assert_ledger(case, 2)} aftersale={aftersale}', flush=True)

    def test_registered_control_shutdown_preserves_committed_payment_and_existing_aftersale(self):
        first = self.prepare_case(self.first, 'sl.esports.club', 4000, 1000, end=self.end)
        second = self.prepare_case(self.second, 'xa.esports.club', 7000, 1200, end=self.end + timedelta(days=1))
        for case in (first, second):
            self.assert_ledger(case, 2)
        before = {alias: self.identity(alias) for alias in sorted(ALIASES)}
        self.assertNotEqual(before['store_a'][0], before['store_b'][0])
        self.assertNotIn(before['default'][1], {before['store_a'][1], before['store_b'][1]})
        print(f'H5 registered schemas and server identities: {before}', flush=True)
        db = connections['default'].settings_dict
        stale = pymysql.connect(host=db['HOST'], port=int(db['PORT']), user=db['USER'],
                               password=db['PASSWORD'], database=db['NAME'], connect_timeout=2, read_timeout=3)
        try:
            with stale.cursor() as cursor:
                cursor.execute('SELECT DATABASE(), @@server_uuid')
                self.assertEqual(cursor.fetchone(), before['default'][:2])
            with _stop_registered_control() as server:
                server.set()
                with self.assertRaises((pymysql.OperationalError, pymysql.InterfaceError)) as lost:
                    with stale.cursor() as cursor:
                        cursor.execute('SELECT 1')
                with self.assertRaises((DatabaseError, InterfaceError)) as refused:
                    self.identity('default')
                self.assertIn(lost.exception.args[0], (2006, 2013))
                self.assertIn(refused.exception.args[0], (2003, 2006, 2013))
                print(f'H5 control stale session={lost.exception.args[0]} fresh session={refused.exception.args[0]}',
                      flush=True)
                for case in (first, second):
                    alias = case.store.database_alias
                    self.assertEqual(self.identity(alias)[:2], before[alias][:2])
                    self.verify_offline(case)
                self.assertEqual(first.boss.post(CREATE, first.ordinary_body, format='json',
                                                 HTTP_HOST='xa.esports.club').status_code, 401)
                self.assertEqual(second.boss.post(second.paid_path + 'convert/', second.paid_body, format='json',
                                                  HTTP_HOST='sl.esports.club').status_code, 401)
        finally:
            if stale.open:
                stale.close()

        self.assertEqual(self.identity('default')[:2], before['default'][:2])
        for case in (first, second):
            self.assertEqual(self.entitlement(case.boss), case.terms)
        with patch('django.utils.timezone.now', return_value=self.end):
            self.assertEqual(self.entitlement(first.boss)['status'], 'EXPIRED')
            self.assertEqual(self.entitlement(second.boss)['status'], 'ACTIVE')
            self.assert_refused(first.boss.post(CREATE, first.new_ordinary, format='json'),
                                403, 'H5_ORDER_NOT_ALLOWED')
            self.assert_refused(first.boss.post(reservation.RESERVATIONS, first.fresh_booking, format='json'),
                                403, 'H5_ORDER_NOT_ALLOWED')
            self.assert_refused(first.boss.post(first.unpaid_path + 'convert/', first.unpaid_body, format='json'),
                                403, 'H5_ORDER_NOT_ALLOWED')
            self.assert_replay(first.boss, first.ordinary_body, first.ordinary_receipt)
            self.assert_reservation_replay(first)
            self.assert_ledger(first, 2)

            ordinary_response = second.boss.post(CREATE, second.new_ordinary, format='json')
            self.ok(ordinary_response)
            self.assert_replay(second.boss, second.new_ordinary, ordinary_response.data)
            self.ok(second.boss.post(reservation.RESERVATIONS, second.fresh_booking, format='json'))
            reservation_response = second.boss.post(second.unpaid_path + 'convert/', second.unpaid_body, format='json')
            self.ok(reservation_response)
            replay = second.boss.post(second.unpaid_path + 'convert/', second.unpaid_body, format='json')
            self.assertEqual(replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', replay.data)
            self.assertEqual(replay.data['fundResult'], reservation_response.data)
            print(f'H5 recovered {first.store.slug} wallet PAY={self.assert_ledger(first, 2)}', flush=True)
            print(f'H5 recovered {second.store.slug} wallet PAY={self.assert_ledger(second, 4)}', flush=True)
