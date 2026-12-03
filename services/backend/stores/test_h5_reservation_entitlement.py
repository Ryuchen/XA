"""H5 reservation admission, receipt recovery and refund across two stores."""
from datetime import datetime, timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.reservation_deadlines import save_deadlines
from orders.models import Order, OrderRefund, Reservation, ReservationClockReceipt, ReservationSeat, ReservationStatusLog
from orders.reservation_services import RESERVATION_CONVERT_SCOPE
from orders.tests.factories import make_console_user, make_provider, make_service
from wallet.models import IdempotencyKey, Transaction
from wallet.money import LEGACY_COIN_UNITS
from wallet.services import claim_fund_write

from . import test_h5_order_entitlement as ordinary
from .context import store_context

RESERVATIONS = '/api/orders/reservations/'


@override_settings(
    H5_ORDER_ENTITLEMENT_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'], STORE_HOST_BINDINGS={'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan'},
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
)
class H5ReservationEntitlementTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    setUp = ordinary.H5OrderEntitlementTests.setUp
    ok = ordinary.H5OrderEntitlementTests.ok
    open_contract = ordinary.H5OrderEntitlementTests.open_contract
    entitlement = ordinary.H5OrderEntitlementTests.entitlement
    assert_funds = ordinary.H5OrderEntitlementTests.assert_funds

    def prepare_reservation(self, store, host, balance, price=1000):
        boss, order = ordinary.H5OrderEntitlementTests.prepare_boss(self, store, host, balance, price=price)
        with store_context(store):
            save_deadlines(30, 60, 0, lambda *_: None)
            provider = ClubAccount.objects.get(pk=order['provider_id'])
            token = issue_account_tokens(provider)[0]
        start = (self.now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        return boss, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token), {
            'service_id': order['service_id'], 'provider_account_id': provider.pk, 'decision_key': 'h5-reservation-base',
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
        }

    def staff(self, store):
        with store_context(store):
            user = make_console_user(['order:view', 'order:dispatch', 'order:refund'])
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token), account.pk

    def confirm(self, booking, provider, key):
        result = self.ok(provider.post(f"{RESERVATIONS}{booking['id']}/confirm/", {
            'decision_key': key + '-confirm',
        }, format='json'))
        self.assertEqual(result['status'], Reservation.Status.CONFIRMED)

    def confirmed(self, actor, provider, payload):
        booking = self.ok(actor.post(RESERVATIONS, payload, format='json'))
        self.confirm(booking, provider, payload['decision_key'])
        return f"{RESERVATIONS}{booking['id']}/"

    def payment(self, actor, path, key='h5-reservation-payment'):
        quote = self.ok(actor.get(path + 'quote/'))
        return {
            'client_request_id': key, 'expected_amount': quote['amount'], 'expected_service': quote['service'],
            'coin_units_per_coin': quote.get('coin_units_per_coin', LEGACY_COIN_UNITS),
        }

    def denied(self, response):
        self.assertEqual((response.status_code, response.data.get('errorCode')),
                         (403, 'H5_ORDER_NOT_ALLOWED'), response.data)

    def test_create_requires_h5_for_single_and_double_and_recovers_original_decision(self):
        boss, _, payload = self.prepare_reservation(self.first, 'sl.esports.club', 4000)
        self.denied(boss.post(RESERVATIONS, payload, format='json'))
        self.open_contract(self.first)
        created = self.ok(boss.post(RESERVATIONS, payload, format='json'))
        with store_context(self.first):
            user = make_provider(deposit_mode='CASH', deposit_paid=40000)
            provider = get_or_create_account_for_legacy_user(user)
            user.escort_profile.account = provider
            user.escort_profile.save(update_fields=['account'])
            service = make_service(price=1000, billing_provider_count=2, fulfillment_provider_count=2)
        later = {**payload, **{key: (datetime.fromisoformat(payload[key]) + timedelta(hours=2)).isoformat()
                              for key in ('start_time', 'end_time')}}
        team = {**later, 'service_id': service.pk, 'decision_key': 'h5-reservation-team',
                'provider_account_ids': [payload['provider_account_id'], provider.pk]}
        with patch('django.utils.timezone.now', return_value=self.end):
            self.assertEqual(self.entitlement(boss)['status'], 'EXPIRED')
            self.denied(boss.post(RESERVATIONS, {**later, 'decision_key': 'h5-reservation-later'}, format='json'))
            self.denied(boss.post(RESERVATIONS, team, format='json'))
            replay = self.ok(boss.post(RESERVATIONS, payload, format='json'))
            self.assertEqual(replay['id'], created['id'])
        with store_context(self.first):
            self.assertEqual(Reservation.objects.count(), 1)
            self.assertFalse(ReservationSeat.objects.exists())
            self.assertEqual(list(ReservationClockReceipt.objects.values_list('decision_key', flat=True)),
                             [payload['decision_key']])
        self.assert_funds(self.first, 4000, [])

    def test_lost_payment_response_replays_after_expiry_and_refunds_only_the_original_store(self):
        boss, provider, payload = self.prepare_reservation(self.first, 'sl.esports.club', 4000)
        neighbor, other_provider, other_payload = self.prepare_reservation(self.second, 'xa.esports.club', 7000, 1200)
        self.open_contract(self.first)
        self.open_contract(self.second, end=self.end + timedelta(days=1))
        path = self.confirmed(boss, provider, payload)
        other_path = self.confirmed(neighbor, other_provider, other_payload)
        body = self.payment(boss, path)
        other_body = self.payment(neighbor, other_path)
        self.assertEqual(body['client_request_id'], other_body['client_request_id'])
        with (patch.object(boss, 'raise_request_exception', False),
              patch('orders.reservation_views.notify_reservation_after_commit',
                    side_effect=ConnectionError('simulated lost response after payment commit'))):
            self.assertEqual(boss.post(path + 'convert/', body, format='json').status_code, 500)

        with store_context(self.first):
            receipt = IdempotencyKey.objects.get(account_id=ordinary.BOSS_ID, request_id=body['client_request_id'],
                                                 scope=RESERVATION_CONVERT_SCOPE).response
            order_id = receipt['data']['order']['id']
        self.assert_funds(self.first, 3000, [(-1000, 4000, 3000)])
        self.assert_funds(self.second, 7000, [])
        staff, _ = self.staff(self.first)
        with patch('django.utils.timezone.now', return_value=self.end):
            self.assertEqual(self.entitlement(boss)['status'], 'EXPIRED')
            replay = boss.post(path + 'convert/', body, format='json')
            self.assertEqual(replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', replay.data)
            self.assertEqual(replay.data['fundResult'], receipt)
            changed = boss.post(path + 'convert/', {**body, 'expected_amount': 1001}, format='json')
            self.assertEqual(changed.data.get('errorCode'), 'REQUEST_ID_CONFLICT', changed.data)
            self.assertEqual(self.ok(boss.get(path))['status'], Reservation.Status.CONVERTED)
            self.assertEqual(boss.post(other_path + 'convert/', other_body, format='json',
                                       HTTP_HOST='xa.esports.club').status_code, 401)
            other_paid = self.ok(neighbor.post(other_path + 'convert/', other_body, format='json'))
            other_replay = neighbor.post(other_path + 'convert/', other_body, format='json')
            self.assertEqual(other_replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', other_replay.data)
            self.assertEqual(other_replay.data['fundResult']['data'], other_paid)
            self.assertEqual(other_paid['order']['amount'], 1200)
            self.assert_funds(self.first, 3000, [(-1000, 4000, 3000)])

            refund_path = f'/api/admin/orders/{order_id}/refund'
            preview = self.ok(staff.get(refund_path + '-preview/'))
            refund = {'client_request_id': 'h5-reservation-refund', 'reason': '预约开始前协商退款',
                      'plan_token': preview['plan_token']}
            for _ in range(2):
                refunded = self.ok(staff.post(refund_path + '/', refund, format='json'))
                self.assertEqual(refunded['payment_status'], Order.PaymentStatus.REFUNDED)
            self.assertEqual(boss.post(path + 'convert/', body, format='json').data['fundResult'], receipt)

        self.assert_funds(self.first, 4000, [(-1000, 4000, 3000)])
        self.assert_funds(self.second, 5800, [(-1200, 7000, 5800)])
        with store_context(self.first):
            refund = OrderRefund.objects.get(order_id=order_id)
            returned = refund.customer_transaction
            self.assertEqual((refund.amount, returned.wallet.account_id, returned.tx_type,
                              returned.amount, returned.balance_before, returned.balance_after),
                             (1000, ordinary.BOSS_ID, Transaction.TxType.REFUND, 1000, 3000, 4000))
        with store_context(self.second):
            self.assertFalse(OrderRefund.objects.exists())

    def test_unpaid_reservation_requires_recheck_after_the_payment_claim(self):
        boss, provider, payload = self.prepare_reservation(self.first, 'sl.esports.club', 4000)
        self.open_contract(self.first)
        path = self.confirmed(boss, provider, payload)
        body = self.payment(boss, path)
        now = self.end - timedelta(seconds=1)

        def claim_at_expiry(**request):
            nonlocal now
            result = claim_fund_write(**request)
            if result[0]:
                now = self.end
            return result

        with (patch('django.utils.timezone.now', side_effect=lambda: now),
              patch('orders.reservation_services.claim_fund_write', side_effect=claim_at_expiry)):
            self.denied(boss.post(path + 'convert/', body, format='json'))
            self.assertEqual(now, self.end)
            self.denied(boss.post(path + 'convert/', body, format='json'))
            self.assertEqual(self.ok(boss.get(path))['status'], Reservation.Status.CONFIRMED)
            self.ok(boss.get(path + 'quote/'))
        self.assert_funds(self.first, 4000, [])
        with store_context(self.first):
            self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
            self.assertFalse(ReservationClockReceipt.objects.filter(decision_key=body['client_request_id']).exists())

    def test_store_staff_can_book_and_charge_for_customer_without_h5(self):
        boss, provider, payload = self.prepare_reservation(self.first, 'sl.esports.club', 4000)
        staff, staff_id = self.staff(self.first)
        self.assertEqual(self.entitlement(boss)['status'], 'NOT_PURCHASED')
        path = self.confirmed(staff, provider, {**payload, 'customer_account_id': ordinary.BOSS_ID})
        body = self.payment(staff, path)
        self.denied(boss.post(path + 'convert/', body, format='json'))
        self.assert_funds(self.first, 4000, [])
        paid = self.ok(staff.post(path + 'convert/', body, format='json'))
        replay = staff.post(path + 'convert/', body, format='json')
        self.assertEqual(replay.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', replay.data)
        self.assertEqual(replay.data['fundResult']['data'], paid)
        self.assert_funds(self.first, 3000, [(-1000, 4000, 3000)])
        with store_context(self.first):
            booking = Reservation.objects.get(order_id=paid['order']['id'])
            self.assertEqual(booking.status_logs.get(action=ReservationStatusLog.Action.CONVERT).operator_account_id,
                             staff_id)
            self.assertTrue(IdempotencyKey.objects.filter(account_id=staff_id, scope=RESERVATION_CONVERT_SCOPE,
                                                          request_id=body['client_request_id']).exists())
