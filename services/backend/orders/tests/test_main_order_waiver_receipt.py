from contextlib import ExitStack
from datetime import timedelta

from django.db import connections
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from club_accounts.models import ClubAccount
from engagement.confirmation import aftersale_deadline
from engagement.models import DefaultPaymentSource
from orders.main_order_waiver import PERMISSION, SCOPE
from orders.models import AfterSale
from orders.tests import test_main_order_waiver as waiver_fixtures
from orders.tests import test_release_flow as flow
from orders.tests.test_main_order_waiver import STORE_ALIAS, WAIVER_SETTINGS, WaiverFixture, waiver_store
from stores.context import resolve_store, store_context
from stores.models import Store
from wallet.models import IdempotencyKey


@override_settings(**WAIVER_SETTINGS)
class MainOrderWaiverReceiptTest(WaiverFixture, APITransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.enterContext(store_context(waiver_store('shenglang', STORE_ALIAS)))
        self.prepare_store('sl.esports.club')

    def read(self, order_id, *, client=None, client_request_id=None, **request_options):
        client = self.client if client is None else client
        params = {'order_id': order_id}
        if client_request_id is not None:
            params['client_request_id'] = client_request_id
        with ExitStack() as stack:
            queries = [stack.enter_context(CaptureQueriesContext(connections[alias])) for alias in self.databases]
            response = client.get(self.route, params, **request_options)
        writes = []
        for captured in queries:
            for entry in captured:
                sql = entry['sql'].upper().strip()
                if sql.startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE ')) or (
                        'FOR UPDATE' in sql or 'LOCK IN SHARE MODE' in sql):
                    writes.append(sql)
        self.assertEqual(writes, [])
        return response

    def assert_receipt(self, order, body, original, **request_options):
        response = self.read(order.pk, **request_options)
        self.assertEqual(response.status_code, 200, response.json())
        keys = ('status', 'approval_id', 'case_id', 'payment_id', 'refund_amount', 'coin_units_per_coin')
        outcome = 'shortfall' if original['status'] == 'PENDING_FUNDS' else 'refund_id'
        self.assertEqual(self.ok(response), {
            'order_id': order.pk, 'client_request_id': body['client_request_id'],
            **{key: original[key] for key in (*keys, outcome)},
        })
        self.assertIn('no-store', response.headers['Cache-Control'])

    def assert_denied(self, response, status):
        self.assertEqual(response.status_code, status, response.json())
        self.assertNotIn('data', response.json())

    def submit_partial(self, order, amount, key):
        body = self.payload(order, refund_amount=amount, client_request_id=key, reason='同店审批部分免单')
        return body, self.ok(self.client.post(self.route, body, format='json'))

    def assert_partial_credits(self, order, expected):
        credits = list(order.refund_records.order_by('pk').values_list(
            'client_request_id', 'operator_account_id', 'pk', 'customer_transaction__amount',
        ))
        self.assertEqual(credits, expected)
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual(source.refunded_amount, sum(amount for _, _, _, amount in expected))

    def test_owner_reads_pending_then_posted_with_current_waiver_permission(self):
        order = self.completed_order(available=190)
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '隔离原售后工单', 'client_request_id': 'waiver-case-before-approval',
        }, format='json'))
        approver = self.seeded_approver('aftersale')
        role = approver.admin_membership.roles.get()
        role.permissions = [PERMISSION]
        role.save(update_fields=['permissions'])
        self.login(approver)
        body = self.payload(order, refund_amount=10000, coin_units_per_coin=100)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['case_id'], pending['shortfall']),
                         ('PENDING_FUNDS', case['id'], 10))
        self.assert_receipt(order, body, pending)
        Store.objects.filter(slug='shenglang').update(initialized_at=timezone.now())
        resolve_store('shenglang')
        self.assert_receipt(order, body, pending, HTTP_HOST='admin.esports.club')

        # Another staff member's grant does not give access to the original receipt.
        self.login(self.admin)
        self.assert_denied(self.read(order.pk), 404)
        self.login(approver)
        role.permissions = ['order:view']
        role.save(update_fields=['permissions'])
        self.assert_denied(self.read(order.pk), 403)
        role.permissions = [PERMISSION]
        role.save(update_fields=['permissions'])

        cutoff = aftersale_deadline(order) + timedelta(seconds=1)
        with flow.settlement_time(cutoff):
            self.fund_provider(10, 'waiver-receipt-funds-supplement')
            self.login(approver)
            self.assert_receipt(order, body, pending)
            self.assertFalse(order.refund_records.exists())
            posted = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((posted['status'], posted['approval_id']), ('POSTED', pending['approval_id']))
            self.assert_receipt(order, body, posted)
            self.assert_receipt(order, body, posted)

        refund = order.refund_records.get()
        self.assertEqual((refund.pk, refund.customer_transaction.amount), (posted['refund_id'], 1000))
        # Damaged credit evidence must not produce an affirmative receipt.
        credit = refund.customer_transaction
        credit.balance_after += 1
        credit.save(update_fields=['balance_after'])
        conflict = self.read(order.pk)
        self.assert_denied(conflict, 409)
        self.assertEqual(conflict.data['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
        credit.balance_after -= 1
        credit.save(update_fields=['balance_after'])

        actor = self.accounts[approver.pk]
        ClubAccount.objects.filter(pk=actor.pk).update(business_cycle=actor.business_cycle + 1)
        actor.refresh_from_db(fields=['business_cycle'])
        self.login(approver)
        self.assert_denied(self.read(order.pk), 404)

    def test_same_number_in_another_store_has_no_receipt(self):
        order, _, pending = self.pending_waiver()
        original_actor = self.accounts[self.admin.pk]
        original_client = self.client
        with store_context(waiver_store('xinan', 'store_b')):
            self.prepare_store('xa.esports.club')
            other_order = self.completed_order()
            case = AfterSale.objects.create(order=other_order, account=self.buyer,
                                            reason='隔离普通结案', status='RESOLVED')
            self.login(self.admin)
            self.assertEqual((other_order.pk, case.pk, self.accounts[self.admin.pk].pk),
                             (order.pk, pending['case_id'], original_actor.pk))
            self.assert_denied(self.read(order.pk), 404)
            self.assert_denied(self.read(order.pk, HTTP_HOST='sl.esports.club'), 401)
            self.assert_denied(self.read(order.pk, client=original_client, HTTP_HOST='xa.esports.club'), 401)

    def test_original_key_and_pending_amount_must_reconcile(self):
        order, body, pending = self.pending_waiver()
        receipt = IdempotencyKey.objects.get(scope=SCOPE, request_id=body['client_request_id'])
        fingerprint = receipt.request_fingerprint
        for fields in ({'request_id': 'different-key'}, {'request_fingerprint': '0' * 64},
                       {'response': {**pending, 'shortfall': pending['shortfall'] + 1}}):
            with self.subTest(field=next(iter(fields))):
                IdempotencyKey.objects.filter(pk=receipt.pk).update(**fields)
                response = self.read(order.pk)
                self.assert_denied(response, 409)
                self.assertEqual(response.data['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
                IdempotencyKey.objects.filter(pk=receipt.pk).update(
                    request_id=body['client_request_id'], request_fingerprint=fingerprint, response=pending,
                )
        self.assert_receipt(order, body, pending)
        self.assert_denied(self.read(order.pk + 1), 404)
        for value in (0, 2**63, 'invalid'):
            self.assert_denied(self.read(value), 400)

    def test_same_approver_uses_each_original_key_for_partials(self):
        order = self.completed_order()
        self.login(self.admin)
        first_key, second_key = 'waiver-read-first-30', 'waiver-read-second-20'
        first_body, first = self.submit_partial(order, 300, first_key)
        second_body, second = self.submit_partial(order, 200, second_key)
        self.assertEqual((first['status'], second['status']), ('POSTED', 'POSTED'))
        self.assertEqual((first['case_id'], first['payment_id']), (second['case_id'], second['payment_id']))
        self.assertNotEqual(first['approval_id'], second['approval_id'])
        self.assertNotEqual(first['refund_id'], second['refund_id'])
        self.assertEqual(order.aftersales.get().client_request_id, second_key)

        missing_key = self.read(order.pk)
        self.assert_denied(missing_key, 409)
        self.assertEqual(missing_key.json()['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
        for key, body, receipt in ((second_key, second_body, second), (first_key, first_body, first)):
            with self.subTest(key=key):
                self.assert_receipt(order, body, receipt, client_request_id=key)
        with self.subTest(key='unknown'):
            self.assert_denied(self.read(order.pk, client_request_id='waiver-read-missing'), 404)
        with self.subTest(key='different case'):
            self.assert_denied(self.read(order.pk, client_request_id=first_key.upper()), 404)
        for invalid in ('', ' ' + first_key, 'x' * 65, 'auto:reserved', [first_key, second_key]):
            with self.subTest(invalid=invalid):
                self.assert_denied(self.read(order.pk, client_request_id=invalid), 400)

        actor_id = self.accounts[self.admin.pk].pk
        self.assert_partial_credits(order, [(first_key, actor_id, first['refund_id'], 300),
                                            (second_key, actor_id, second['refund_id'], 200)])
        saved = dict(IdempotencyKey.objects.filter(account_id=actor_id, scope=SCOPE)
                     .values_list('request_id', 'response'))
        self.assertEqual(saved, {first_key: first, second_key: second})

    def test_reads_each_original_receipt_after_cumulative_full_waiver(self):
        order = self.completed_order(available=300)
        self.login(self.admin)
        receipts = [self.submit_partial(order, amount, f'waiver-receipt-final-{amount}')
                    for amount in (300, 200, 500)]
        order.refresh_from_db()
        self.assertEqual(order.payment_status, 'REFUNDED')
        for body, receipt in receipts:
            key = body['client_request_id']
            with self.subTest(key=key):
                self.assertEqual(receipt['status'], 'POSTED')
                self.assert_receipt(order, body, receipt, client_request_id=key)
        actor_id = self.accounts[self.admin.pk].pk
        self.assert_partial_credits(order, [(body['client_request_id'], actor_id, receipt['refund_id'],
                                             receipt['refund_amount']) for body, receipt in receipts])

    def test_two_approvers_read_only_their_own_partial_key(self):
        order = self.completed_order(available=140)
        self.login(self.admin)
        first_key, second_key = 'waiver-read-owner-30', 'waiver-read-other-65'
        first_body, first = self.submit_partial(order, 300, first_key)
        other = self.seeded_approver('aftersale')
        self.login(other)
        second_body, pending = self.submit_partial(order, 650, second_key)
        self.assertEqual((first['status'], pending['status'], pending['shortfall']), ('POSTED', 'PENDING_FUNDS', 10))
        self.assertEqual((first['case_id'], first['payment_id']), (pending['case_id'], pending['payment_id']))
        self.assertNotEqual(first['approval_id'], pending['approval_id'])
        self.assertEqual(order.aftersales.get().client_request_id, second_key)

        first_id, second_id = (self.accounts[user.pk].pk for user in (self.admin, other))
        self.assertNotEqual(first_id, second_id)
        with self.subTest(stage='pending', key=second_key):
            self.assert_receipt(order, second_body, pending, client_request_id=second_key)
        self.login(self.admin)
        with self.subTest(stage='pending', key=first_key):
            self.assert_receipt(order, first_body, first, client_request_id=first_key)
        self.fund_provider(10, 'partial-waiver-read-supplement')
        self.login(other)
        with self.subTest(stage='supplemented'):
            self.assert_receipt(order, second_body, pending, client_request_id=second_key)
        self.assert_partial_credits(order, [(first_key, first_id, first['refund_id'], 300)])

        second = self.ok(self.client.post(self.route, second_body, format='json'))
        self.assertEqual((second['status'], second['approval_id']), ('POSTED', pending['approval_id']))
        self.assertNotEqual(first['refund_id'], second['refund_id'])
        for user, body, receipt, foreign_key in (
                (self.admin, first_body, first, second_key), (other, second_body, second, first_key)):
            self.login(user)
            key = body['client_request_id']
            with self.subTest(key=key, access='own'):
                self.assert_receipt(order, body, receipt, client_request_id=key)
            with self.subTest(key=foreign_key, access='other approver'):
                self.assert_denied(self.read(order.pk, client_request_id=foreign_key), 404)

        self.login(other)
        role = other.admin_membership.roles.get()
        role.permissions = ['order:view']
        role.save(update_fields=['permissions'])
        self.assert_denied(self.read(order.pk, client_request_id=second_key), 403)
        self.assert_partial_credits(order, [(first_key, first_id, first['refund_id'], 300),
                                            (second_key, second_id, second['refund_id'], 650)])
        saved = dict(IdempotencyKey.objects.filter(scope=SCOPE).values_list('request_id', 'response'))
        self.assertEqual(saved, {first_key: first, second_key: second})

        self.login(self.admin)
        original_client = self.client
        with store_context(waiver_store('xinan', 'store_b')):
            self.prepare_store('xa.esports.club')
            other_order = self.completed_order()
            self.login(self.admin)
            self.assertEqual((other_order.pk, self.accounts[self.admin.pk].pk), (order.pk, first_id))
            self.assert_denied(self.read(other_order.pk, client_request_id=first_key), 404)
            self.assert_denied(self.read(order.pk, client_request_id=first_key, HTTP_HOST='sl.esports.club'), 401)
            self.assert_denied(self.read(order.pk, client_request_id=first_key, client=original_client,
                                         HTTP_HOST='xa.esports.club'), 401)
            self.assert_partial_credits(other_order, [])

    def test_first_partial_pending_uses_its_original_hundredth_book(self):
        waiver_fixtures.MainOrderWaiverTest.use_hundredth_wallets(self)
        order = self.completed_order(available=140)
        self.login(self.admin)
        key = 'waiver-read-hundredth-pending'
        body = self.payload(order, refund_amount=9500, coin_units_per_coin=100,
                            reason='按原百分位审批部分免单', client_request_id=key)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 100))
        self.assert_receipt(order, body, pending, client_request_id=key)
        self.assert_denied(self.read(order.pk), 409)

        actor_id = self.accounts[self.admin.pk].pk
        receipt = IdempotencyKey.objects.get(scope=SCOPE, request_id=key, account_id=actor_id)
        receipt.response = {**pending, 'remaining_refundable': pending['remaining_refundable'] + 100}
        receipt.save(update_fields=['response'])
        conflict = self.read(order.pk, client_request_id=key)
        self.assert_denied(conflict, 409)
        self.assertEqual(conflict.json()['errorCode'], 'MAIN_ORDER_WAIVER_CONFLICT')
        self.assert_partial_credits(order, [])
