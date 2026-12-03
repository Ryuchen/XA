from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITransactionTestCase

from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from console.points_redemption_config import save_points_terms
from engagement.confirmation import aftersale_deadline, process_order
from engagement.models import MemberProfile, PointLedger
from engagement.services import change_points, config
from orders.main_order_waiver import AUDIT_RESOURCE, SCOPE
from orders.models import Order, OrderPointsRefund, PlatformServiceFeeAccrual
from orders.platform_service_fee_points import fee_for_settled_points
from orders.points_service_refund import _plan
from orders.tests import test_main_order_waiver as waiver
from orders.tests import test_release_flow as flow
from orders.tests.test_points_recharge_closure import POINTS_RECHARGE_SETTINGS
from stores.context import store_context
from stores.db import transaction
from wallet.models import IdempotencyKey, Wallet, WalletBookWriteGate


POINTS_WAIVER_SETTINGS = {
    **POINTS_RECHARGE_SETTINGS, **waiver.WAIVER_SETTINGS,
    'SERVICE_POINTS_MYSQL_ENABLED': settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_CHECKOUT_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_ASSIGN_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_REPORT_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_FUNDING_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_SETTLEMENT_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'WALLET_HUNDREDTHS_API_ENABLED': True, 'WALLET_BOOK_WRITE_GATE_ENABLED': settings.ISOLATED_CONTROL_PLANE,
}


@override_settings(**POINTS_WAIVER_SETTINGS)
class PointsMainOrderWaiverTest(waiver.WaiverFixture, APITransactionTestCase):
    reset_sequences = True

    def paid_order(self, host, *, commission=30, available=6, current_book=True):
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            WalletBookWriteGate.objects.get_or_create(pk=1)
        self.prepare_store(host)
        if current_book and settings.ISOLATED_CONTROL_PLANE:
            waiver.MainOrderWaiverTest.use_hundredth_wallets(self)
        unit = self.provider_wallet.coin_units_per_coin
        self.service.commission_override = True
        self.service.commission_rate = commission
        self.service.save(update_fields=['commission_override', 'commission_rate'])
        if available:
            self.fund_provider(available * 10, 't236-provider-funds')
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/escorts/{self.profile.pk}/deposit-topups/', {
            'amount': 100, 'reason': '隔离现金押金收据', 'reference': 'T236-DEP',
            'client_request_id': 't236-deposit',
        }, format='json'))
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.buyer.pk, 'amount': 500 * unit, 'gift_amount': 0, 'coin_units_per_coin': unit,
            'trade_no': 'T236-PREPAID', 'proof_image': flow.screenshot(), 'client_request_id': 't236-recharge',
        }, format='multipart'))
        member, _ = MemberProfile.objects.get_or_create(account=self.buyer)
        change_points(member, 20000, 't236-award', 'TEST_AWARD', '隔离测试积分')
        config()
        save_points_terms(group_point_hundredths=20000, group_coin_units=200, max_ratio_basis_points=5000,
                          version=0, audit=lambda *_: None)
        self.login(self.boss)
        options = self.ok(self.client.post('/api/orders/discount-options-preview/',
                                           {'service_id': self.service.pk}, format='json'))
        body = {'service_id': self.service.pk, 'discount_selection_token': options['options'][0]['selection_token'],
                'provider_ids': [self.escort.pk], 'dispatch_mode': 'BOSS_SELECT', 'dispatch_route': 'PUBLIC',
                'support_contact_id': self.card.pk, 'coin_units_per_coin': unit, 'client_request_id': 't236-buy'}
        quote = self.ok(self.client.post('/api/orders/quote/', {**body, 'preview_points_hundredths': 20000},
                                         format='json'))
        preview = quote['points_preview']
        self.assertEqual((preview['discount_units'], preview['estimated_payable_units']), (20 * unit, 80 * unit))
        body['points_checkout_test_token'] = preview['checkout_test_token']
        if unit == 100:
            body['expected_amount'] = quote['amount']
        order = Order.objects.get(pk=self.ok(self.client.post('/api/orders/create/', body, format='json'))['id'])
        flow.ReleaseFlowTest.finish(self, order)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.settled_at), ('COMPLETED', 'PAID', None))
        self.login(self.admin)
        return order, unit

    def request_body(self, order, unit):
        return self.payload(order, refund_amount=80 * unit, full_waiver_equivalent_amount=100 * unit,
                            coin_units_per_coin=unit, client_request_id='t236-original-waiver')

    def read(self, body):
        return self.client.get(self.route, {'order_id': body['order_id'], 'client_request_id': body['client_request_id']})

    def books(self, order):
        return (list(Wallet.objects.order_by('pk').values_list('pk', 'balance')),
                MemberProfile.objects.get(account=self.buyer).points_balance,
                list(order.funding_allocations.order_by('pk').values_list('lot_id', 'refunded_amount', 'lot__remaining')),
                list(order.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')),
                list(PointLedger.objects.filter(order=order).order_by('pk').values_list('kind', 'amount')),
                list(order.refund_records.values_list('pk', 'amount')),
                list(OrderPointsRefund.objects.filter(redemption__order=order).values_list('pk', 'coin_units')),
                list(order.aftersales.values_list('pk', 'status')),
                list(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE).values_list('pk', flat=True)),
                list(IdempotencyKey.objects.filter(scope=SCOPE).values_list('request_id', flat=True)))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_t236_first_full_waiver_and_original_number_in_both_stores(self):
        identities = []
        foreign = None
        for slug, host, alias, rate in (('shenglang', 'sl.esports.club', waiver.STORE_ALIAS, 30),
                                        ('xinan', 'xa.esports.club', 'store_b', 20)):
            store = waiver.waiver_store(slug, alias)
            with store_context(store):
                order, unit = self.paid_order(host, commission=rate)
                completed_at = order.completed_at
                request = self.request_body(order, unit)
                payment = order.points_redemption
                self.assertEqual((payment.deal_units, payment.paid_units, payment.discount_units,
                                  payment.ledger.amount, payment.payment.amount), (1000, 800, 200, -20000, -80 * unit))
                before = self.books(order)
                if foreign:
                    self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + foreign)
                    self.assertEqual(self.read(request).status_code, 401)
                    self.login(self.admin)
                for invalid in ({key: val for key, val in request.items() if key != 'full_waiver_equivalent_amount'},
                                {**request, 'full_waiver_equivalent_amount': 80 * unit},
                                {**request, 'refund_amount': 100 * unit}):
                    self.assertEqual(self.client.post(self.route, invalid, format='json').status_code, 400)
                self.assertEqual(self.books(order), before)
                if settings.ISOLATED_CONTROL_PLANE:
                    command = (self.route, request)
                    first, replay = waiver.MainOrderWaiverMySQLRaceTest.post_in_order(self, store, host, order, command, command)
                    posted = self.ok(first)
                    self.assertEqual(self.ok(replay), posted)
                else:
                    posted = self.ok(self.client.post(self.route, request, format='json'))
                self.assertEqual(posted['status'], 'POSTED')
                self.assertNotIn('points_basis', posted)
                self.assertNotIn('points_refund_id', posted)
                refund = order.refund_records.get()
                assets = refund.points_refund
                source = order.funding_allocations.get()
                self.assertEqual((refund.pk, assets.redemption_id, assets.equivalent_units, assets.coin_units,
                                  assets.points_hundredths, assets.prepaid_units, assets.is_final),
                                 (posted['refund_id'], payment.pk, 1000, 800, 20000, 800, True))
                self.assertEqual((assets.coin_transaction_id, assets.coin_transaction.amount, assets.points_ledger.amount,
                                  source.kind, source.refunded_amount, source.lot.remaining),
                                 (refund.customer_transaction_id, 80 * unit, 20000, 'PREPAID', 80 * unit, 500 * unit))
                self.assertEqual((Wallet.objects.get(account=self.buyer).balance,
                                  MemberProfile.objects.get(account=self.buyer).points_balance), (500 * unit, 20000))
                expected = (70, 6, 4) if rate == 30 else (80, 0, 0)
                self.assertEqual(tuple(posted[key] for key in ('pending_deduction', 'wallet_deduction', 'deposit_deduction')),
                                 tuple(amount * unit for amount in expected))
                self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, (6 - expected[1]) * unit)
                self.profile.refresh_from_db()
                self.assertEqual(self.profile.deposit_paid_hundredths, (10 - expected[2]) * 100)
                after = self.books(order)
                self.assertEqual(self.ok(self.client.post(self.route, request, format='json')), posted)
                for field in ('refund_amount', 'full_waiver_equivalent_amount'):
                    self.assertEqual(self.client.post(self.route, {**request, field: request[field] - unit},
                                                      format='json').status_code, 409)
                read = self.ok(self.read(request))
                self.assertEqual((read['refund_id'], read['refund_amount'], read['full_waiver_equivalent_amount'],
                                  read['returned_points_hundredths']), (refund.pk, 80 * unit, 100 * unit, 20000))
                self.assertEqual(self.books(order), after)
                self.assertEqual(AdminAuditLog.objects.get(pk=read['approval_id']).request_body['full_waiver_equivalent_amount'],
                                 request['full_waiver_equivalent_amount'])
                foreign = issue_account_tokens(self.accounts[self.admin.pk])[0]
                identities.append((order.pk, payment.pk, payment.payment_id, refund.pk, read['client_request_id']))
                fee = PlatformServiceFeeAccrual.objects.get(order=order, payment=payment.payment)
                self.assertEqual((fee.status, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                                  fee_for_settled_points(fee)), ('NOT_DUE', 10000, 0, (0, None)))
                order.refresh_from_db()
                self.assertEqual((order.completed_at, order.payment_status), (completed_at, 'REFUNDED'))
                self.assertTrue(order.provider_reports.get().completion_image)
                self.login(self.boss)
                rows = self.ok(self.client.get('/api/orders/orders/'))
                self.assertTrue(next(row for row in rows if row['id'] == order.pk)['fully_waived'])
                self.login(self.provider)
                self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)
        self.assertEqual(identities[0], identities[1])

    def test_changed_original_and_failure_after_both_returns_leave_no_postings(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, unit = self.paid_order('sl.esports.club')
            body = self.request_body(order, unit)
            original = order.points_redemption.ledger
            with transaction.atomic():
                PointLedger.objects.filter(pk=original.pk).update(amount=-19999)
                before = self.books(order)
                self.assertEqual(self.client.post(self.route, body, format='json').status_code, 400)
                self.assertEqual(self.books(order), before)
                transaction.set_rollback(True)
            before = self.books(order)
            with patch('orders.main_order_waiver.verify_posted_waiver', side_effect=ValueError('实退凭证待核对')):
                self.assertEqual(self.client.post(self.route, body, format='json').status_code, 400)
            self.assertEqual(self.books(order), before)
            self.assertEqual(self.read(body).status_code, 404)
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json'))['status'], 'POSTED')
            refund = order.refund_records.get()
            # The receipt endpoint opens its own MySQL read-only transaction.
            PointLedger.objects.filter(pk=refund.points_refund.points_ledger_id).update(amount=19999)
            booked = self.books(order)
            self.assertEqual(self.read(body).status_code, 409)
            self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
            self.assertEqual(self.books(order), booked)

    def test_pending_approval_keeps_both_assets_until_original_number_is_funded(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, unit = self.paid_order('sl.esports.club', commission=40, available=9)
            body = self.request_body(order, unit)
            before = self.books(order)
            pending = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', unit))
            self.assertEqual(self.books(order)[:7], before[:7])
            original = self.ok(self.read(body))
            self.assertEqual(original['full_waiver_equivalent_amount'], 100 * unit)
            self.assertNotIn('returned_points_hundredths', original)
            self.assertNotIn('returned_points_hundredths', pending)
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), pending)
            another = {**body, 'client_request_id': 't236-other-waiver'}
            self.assertEqual(self.client.post(self.route, another, format='json').status_code, 409)
            with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
                self.assertFalse(process_order(order.pk))
            self.assertEqual(self.books(order)[:7], before[:7])
            self.fund_provider(10, 't236-supplement')
            posted = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((posted['status'], posted['approval_id'], posted['returned_points_hundredths']),
                             ('POSTED', pending['approval_id'], 20000))
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       SERVICE_POINTS_NEGOTIATION_TESTING=True, SERVICE_POINTS_NEGOTIATION_AGREEMENT_TESTING=True,
                       SERVICE_POINTS_NEGOTIATION_EXECUTION_TESTING=True, SERVICE_POINTS_NEGOTIATION_POSTING_TESTING=True,
                       SERVICE_POINTS_NEGOTIATION_TERMINATION_TESTING=True)
    def test_partial_ordinary_refund_keeps_original_assets_and_limits(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, unit = self.paid_order('sl.esports.club', current_book=False)
            with transaction.atomic():
                _, fractional, _ = _plan(order, None, 10)
                self.assertEqual((fractional.coin_units, fractional.point_hundredths, fractional.is_final),
                                 (0, 200, False))
            role = self.admin.admin_membership.roles.get()
            role.permissions += ['support:edit']
            role.save(update_fields=['permissions'])
            order_url = f'/api/orders/orders/{order.pk}/'
            self.login(self.boss)
            case = self.ok(self.client.post(order_url + 'aftersale/', {
                'reason': '按原付款处理普通售后', 'affected_provider_account_ids': [self.escort.pk],
                'client_request_id': 't236-prior-case',
            }, format='json'))
            self.login(self.admin)
            case_url = f'/api/admin/aftersales/{case["id"]}/'
            proposal = self.ok(self.client.post(case_url + 'negotiation-proposal/', {
                'request_id': 't236-prior-proposal', 'expected_version': 0, 'refund_units': 500,
                'provider_terms': [{'account_id': self.escort.pk, 'retained_units': 300}],
                'explanation': '按原付款退还店币和积分',
            }, format='json'))
            for actor in (self.boss, self.provider):
                self.login(actor)
                self.ok(self.client.post(order_url + 'negotiation-proposal/', {
                    'proposal_id': proposal['id'], 'accepted': True,
                }, format='json'))
            self.login(self.admin)
            self.ok(self.client.post(case_url + 'negotiation-execution/', {
                'proposal_id': proposal['id'], 'client_request_id': 't236-prior-refund',
            }, format='json'))
            row = order.refund_records.get().points_refund
            self.assertEqual((row.equivalent_units, row.coin_units, row.points_hundredths), (500, 400, 10000))
            with transaction.atomic():
                _, remaining, _ = _plan(order, None, 500)
                self.assertEqual((remaining.coin_units, remaining.point_hundredths, remaining.is_final), (400, 10000, True))
                with self.assertRaises(ValidationError):
                    _plan(order, None, 510)
            before = self.books(order)
            self.assertEqual(self.client.post(self.route, self.request_body(order, unit), format='json').status_code, 400)
            self.assertEqual(self.books(order), before)
