from contextlib import ExitStack
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import TestCase, override_settings
from django.utils import timezone

from club_accounts.models import ClubAccount
from console.test_invite_referral_binding import ADMIN_HOST, FIRST_HOST, SECOND_HOST, _staff, _store
from orders.models import (
    OrderAddonIntent, OrderAddonPayment, OrderAddonSettlement, OrderOriginalAttribution,
    OrderParticipationSegment, OrderPointsSettlement, OrderSegmentAddonSettlement,
    OrderSegmentReport, OrderSegmentSettlementManifest,
)
from orders.tests.factories import make_order, make_provider, make_service
from stores.context import store_context
from wallet.models import ProviderReport, Transaction, Wallet


URL = '/api/admin/transactions/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES,
            'requires two isolated store databases')
@override_settings(ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST], LEGACY_FORCE_AUTH_COMPAT=False)
class AddonTransactionSegmentsTests(TestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def ledger(self, store, *, original_id, debit_units):
        with store_context(store):
            reader, staff, _ = _staff('transaction:view')
            denied, _, _ = _staff('order:view')
            buyer = ClubAccount.objects.create_account(username='addon-buyer', account_type='BOSS')
            player = ClubAccount.objects.create_account(username='addon-provider', account_type='PROVIDER')
            buyer_wallet = Wallet.objects.create(account=buyer, coin_units_per_coin=debit_units)
            provider_wallet = Wallet.objects.create(account=player, balance=1040, coin_units_per_coin=100)
            order = make_order(None, pk=8250, order_no=f'addon-{store.slug}', customer_account=buyer)
            addon = make_service(name=f'加购-{store.slug}', is_addon=True)
            attribution = OrderOriginalAttribution.objects.create(order=order, original_amount=order.amount)
            now = timezone.now()
            old = OrderParticipationSegment.objects.create(pk=original_id, attribution=attribution,
                provider_account=player, slot=1, original_share=6000, accepted_at=now, released_at=now)
            returned = OrderParticipationSegment.objects.create(pk=original_id + 1, attribution=attribution,
                provider_account=player, slot=1, original_share=4000, accepted_at=now)

            def pay(pk, segment, balance):
                debit = Transaction.objects.create(pk=pk, wallet=buyer_wallet, tx_type='PAY',
                    amount=-10 * debit_units, coin_units_per_coin=debit_units, balance_before=balance)
                intent = OrderAddonIntent.objects.create(order=order, segment=segment, provider=player,
                    addon=addon, buyer=buyer, operator=staff, request_id=f'paid-{pk}', unit='ITEM',
                    quantity=1, unit_price=100, amount=100, principal=100, config_version=1,
                    condition_mode='NONE', addon_name=addon.name, commission_snapshot={},
                    confirmation_coin_units_per_coin=debit_units)
                return OrderAddonPayment.objects.create(pk=pk, intent=intent, buyer_transaction=debit,
                    operator=staff, commission_fee=20, provider_income=80, inviter_income=0, inviter_rate=0,
                    store_income=20, principal=100, funding_required=0, benefit_terms={}, paid_at=now)

            payment = pay(8250, old, 20 * debit_units)
            other_payment = pay(8251, returned, 10 * debit_units)
            manifest = OrderSegmentSettlementManifest.objects.create(order=order, plan={}, plan_hash='0' * 64)
            for index, segment in enumerate((old, returned)):
                tx = Transaction.objects.create(pk=8252 + index, wallet=provider_wallet, order=order,
                    tx_type='INCOME', amount=260, coin_units_per_coin=100, balance_before=index * 260,
                    balance_after=(index + 1) * 260)
                report = OrderSegmentReport.objects.create(segment=segment, status='APPROVED')
                OrderSegmentAddonSettlement.objects.create(payment=payment, segment=segment, manifest=manifest,
                    report=report, amount=26, income_transaction=tx, settled_at=now)

            legacy_provider = make_provider()
            report = ProviderReport.objects.create(provider=legacy_provider, provider_account=player, order=order,
                game_name='隔离加购', amount=100, status=ProviderReport.Status.APPROVED)
            settlement = OrderPointsSettlement.objects.create(order=order, paid_units=1000, principal_units=1000,
                gift_units=0, compensation_units=0, funding_units=0, provider_units=800, inviter_units=0,
                store_units=200)
            same_amount = Transaction.objects.create(pk=8254, wallet=provider_wallet, order=order,
                tx_type='INCOME', amount=260, coin_units_per_coin=100, balance_before=520, balance_after=780)
            OrderAddonSettlement.objects.create(payment=other_payment, segment=returned, order_settlement=settlement,
                report=report, amount=26, income_transaction=same_amount, settled_at=now)
            Transaction.objects.create(pk=8255, wallet=provider_wallet, order=order,
                tx_type='INCOME', amount=260, coin_units_per_coin=100, balance_before=780, balance_after=1040)
            return reader, denied, order

    def result(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def test_list_and_detail_use_only_the_local_original_payment_and_income_transactions(self):
        first, second = _store('shenglang', 'store_a'), _store('xinan', 'store_b')
        reader_a, denied, order_a = self.ledger(first, original_id=8300, debit_units=10)
        reader_b, _, order_b = self.ledger(second, original_id=8400, debit_units=100)

        def reject_write(execute, sql, params, many, context):
            self.assertNotIn(sql.split()[0].upper(), {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}, sql)
            return execute(sql, params, many, context)

        with ExitStack() as stack:
            for alias in self.databases:
                stack.enter_context(connections[alias].execute_wrapper(reject_write))
            for reader, order, foreign, original_id, units in (
                (reader_a, order_a, order_b, 8300, 10), (reader_b, order_b, order_a, 8400, 100),
            ):
                response = self.result(reader.get(URL, {'order_no_exact': order.order_no}))
                rows = {row['id']: row for row in response['list']}
                self.assertEqual(set(rows), {8250, 8251, 8252, 8253, 8254, 8255})
                self.assertEqual({rows[pk]['wallet'] for pk in (8252, 8253, 8254, 8255)}, {rows[8252]['wallet']})
                for pk, payment_id, segment_id, amount, unit in (
                    (8250, 8250, original_id, -10 * units, units),
                    (8251, 8251, original_id + 1, -10 * units, units),
                    (8252, 8250, original_id, 260, 100),
                    (8253, 8250, original_id + 1, 260, 100),
                    (8254, 8251, original_id + 1, 260, 100),
                ):
                    detail = self.result(reader.get(f'{URL}{pk}/'))
                    self.assertEqual(detail, rows[pk])
                    self.assertEqual(detail['addon']['order_no'], order.order_no)
                    self.assertEqual((detail['addon']['payment_id'], detail['addon']['segment_id'],
                                      detail['amount'], detail['coin_units_per_coin']),
                                     (payment_id, segment_id, amount, unit))
                self.assertIsNone(rows[8255]['addon'])
                self.assertEqual(self.result(reader.get(f'{URL}8255/')), rows[8255])
                self.assertEqual(self.result(reader.get(URL, {'order_no_exact': foreign.order_no}))['list'], [])
            self.assertEqual(denied.get(URL).status_code, 403)
            self.assertEqual(denied.get(f'{URL}8253/').status_code, 403)
            self.assertEqual(reader_a.get(f'{URL}8253/', HTTP_X_STORE_SLUG=second.slug).status_code, 400)

    def test_conflicting_settlements_leave_the_income_segment_unknown(self):
        store = _store('shenglang', 'store_a')
        reader, _, order = self.ledger(store, original_id=8300, debit_units=10)
        with store_context(store):
            OrderAddonSettlement.objects.filter(income_transaction_id=8254).update(income_transaction_id=8253)
        rows = self.result(reader.get(URL, {'order_no_exact': order.order_no}))['list']
        row = next(item for item in rows if item['id'] == 8253)
        self.assertEqual(self.result(reader.get(f'{URL}8253/')), row)
        self.assertIsNone(row['addon']['segment_id'])
        self.assertEqual((row['amount'], row['coin_units_per_coin']), (260, 100))
