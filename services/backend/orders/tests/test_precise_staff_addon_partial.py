from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core import signing
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from orders import precise_staff_addon_refund as staff_refund
from orders.precise_addon import precise_pending_plan


class StaffAddonPendingTest(SimpleTestCase):
    @patch('orders.precise_addon.prior_cross_contribution', return_value=None)
    @patch('orders.precise_addon.has_other_paid_addons', return_value=True)
    @patch('orders.precise_addon.is_precise_team_payment', return_value=True)
    @patch('orders.precise_addon.original_principal_split', return_value=None)
    @patch('orders.precise_team_retained_addon.staff_order', return_value=True)
    def test_staff_refund_stops_at_its_own_pending_earnings(self, *_):
        order = SimpleNamespace(precise_settlement=object(), funding_terms={})
        intent = SimpleNamespace(amount=1000, order=order, provider_id=2, segment_id=3,
                                 confirmation_coin_units_per_coin=100, principal=930, gift=70, compensation=0)
        payment = SimpleNamespace(pk=1, intent=intent, provider_income=930, funding_required=0, benefit_terms={})
        plan = precise_pending_plan(payment, 50, refunded_before=0)
        self.assertEqual((plan['addon_pending_deduction'], plan['main_pending_deduction']), (500, 0))
        with patch('orders.precise_addon._cross_pending_lines') as cross:
            self.assertIsNone(precise_pending_plan(payment, 940, refunded_before=0))
            cross.assert_not_called()

    def test_refund_replay_rejects_non_integer_zero_in_saved_amounts(self):
        now = timezone.now()
        refund = SimpleNamespace(created_at=now, order=SimpleNamespace(settled_at=None))
        facts = {'required': 1498, 'required_before': 1498, 'allocations': [[2, 3, 1498, 0]]}
        for zero in (False, 0.0):
            for field in ('released_amount', 'allocation_snapshot', 'signature'):
                with self.subTest(zero=type(zero), field=field):
                    saved = deepcopy(facts)
                    allocations = deepcopy(facts['allocations'])
                    run = SimpleNamespace(created_at=now, required_amount=1498, allocated_before=1498,
                                          released_amount=zero if field == 'released_amount' else 0,
                                          allocation_snapshot=allocations, releases=SimpleNamespace(exists=lambda: False))
                    if field == 'allocation_snapshot':
                        allocations[0][3] = zero
                    if field == 'signature':
                        saved['allocations'][0][3] = zero
                    run.ordinary_refund_snapshot = {
                        'kind': staff_refund.KIND, 'signature': signing.dumps(saved, salt=staff_refund.SALT),
                    }
                    with patch.object(staff_refund, '_facts', return_value=facts), patch.object(
                            staff_refund.OrderAddonFundingReleaseRun.objects, 'filter') as query:
                        query.return_value.first.return_value = run
                        with self.assertRaises(ValidationError):
                            staff_refund.verify(refund)

    def test_refund_replay_rejects_early_credit_even_if_seat_markers_are_later(self):
        refunded_at = timezone.now()
        later = refunded_at + timedelta(seconds=1)
        order = SimpleNamespace(precise_settlement=SimpleNamespace(shares=Mock()), addon_refunds=Mock())
        refund = SimpleNamespace(pk=6, payment_id=1, created_at=refunded_at, order=order,
                                 _state=SimpleNamespace(db='store_b'))
        order.addon_refunds.values_list.return_value = [refund.pk]
        payments = [SimpleNamespace(pk=1), SimpleNamespace(pk=2)]
        store = SimpleNamespace(database_alias='store_b')
        with patch.object(staff_refund, 'original_payments', return_value=payments), patch.object(
                staff_refund, 'current_store', return_value=store):
            order.precise_settlement.shares.select_related.return_value = [
                SimpleNamespace(posted_at=later, assignment=SimpleNamespace(settled_at=later),
                                income_transaction=SimpleNamespace(created_at=later)),
                SimpleNamespace(posted_at=later, assignment=SimpleNamespace(settled_at=later),
                                income_transaction=SimpleNamespace(created_at=refunded_at - timedelta(microseconds=1))),
            ]
            with self.assertRaisesRegex(ValidationError, '返款须早于两席入账'):
                staff_refund._facts(refund)

    def test_refund_replay_breaks_same_microsecond_tie_with_original_wallet_rows(self):
        refunded_at = timezone.now()
        state = SimpleNamespace(db='store_b')
        order = SimpleNamespace(pk=11, order_no='STAFF-TEAM', addon_refunds=Mock())
        plan = SimpleNamespace(order_id=order.pk, shares=Mock())
        order.precise_settlement = plan
        credit = SimpleNamespace(pk=4, created_at=refunded_at, _state=state)
        refund = SimpleNamespace(pk=900, payment_id=1, created_at=refunded_at, order=order, order_id=order.pk,
                                 buyer_transaction=credit, proposal=object(), _state=state)
        order.addon_refunds.values_list.return_value = [refund.pk]
        assignment = SimpleNamespace(order_id=order.pk, provider_account_id=21, provider_id=31, settled_at=refunded_at)
        income = SimpleNamespace(pk=9, order_id=order.pk, created_at=refunded_at, amount=1349, coin_units_per_coin=100,
                                 tx_type='INCOME', status='SUCCESS', reversal_of_id=None, balance_before=0,
                                 balance_after=1349, wallet=SimpleNamespace(account_id=21, user_id=31),
                                 remark=f'订单收入：{order.order_no}',
                                 reversals=Mock(), _state=state)
        income.reversals.exists.return_value = False
        posted = SimpleNamespace(posted_at=refunded_at, assignment=assignment, income_transaction=income,
                                 settlement=plan, provider_income=1349, provider_account_id=21, provider_id=31)
        pending = SimpleNamespace(posted_at=None, assignment=SimpleNamespace(settled_at=None), income_transaction=None)
        plan.shares.select_related.return_value = [pending, posted]
        payments = [SimpleNamespace(pk=1), SimpleNamespace(pk=2)]
        store = SimpleNamespace(database_alias='store_b')
        with patch.object(staff_refund, 'original_payments', return_value=payments), patch.object(
                staff_refund, 'current_store', return_value=store), patch(
                'orders.addon_refund._wallet_execution_receipt', return_value={'refund_id': refund.pk}) as receipt, patch(
                'orders.addon_payment.verify_order_debit_links', side_effect=RuntimeError('past payout timing')):
            with self.assertRaisesRegex(RuntimeError, 'past payout timing'):
                staff_refund._facts(refund)
            for changes in ({'pk': 3}, {'order_id': 12}, {'_state': SimpleNamespace(db='store_a')}):
                with self.subTest(changes=changes), patch.multiple(income, **changes):
                    with self.assertRaisesRegex(ValidationError, '返款须早于两席入账'):
                        staff_refund._facts(refund)
            receipt.return_value = None
            with self.assertRaisesRegex(ValidationError, '返款须早于两席入账'):
                staff_refund._facts(refund)
