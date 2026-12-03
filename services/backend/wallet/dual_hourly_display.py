"""Read the money and report evidence for an applied SA08 single-seat return."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from club_accounts.models import LegacyAccountMap
from orders.early_completion_hours import (
    DUAL_REFUND_PROOF, HOURLY_UNITS, applied_dual_hourly_refund, dual_hourly_fee_basis, verify_dual_hourly_refund,
)
from orders.financial_lock import lock_existing_order_money
from orders.models import Order
from orders.precise_settlement import _valid_credit
from orders.service_settlement import verify_legacy_service_reports
from orders.settlement import SettlementError
from stores.context import current_store
from stores.db import transaction

from .models import ProviderReport, Transaction
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .settlement_clocks import require_clock


@dataclass(frozen=True)
class SeatIncome:
    provider_id: int | None = None
    report_id: int | None = None
    expected_income: int | None = None
    posted_at: datetime | None = None
    credit: Transaction | None = None

    @property
    def status(self):
        if self.expected_income is None:
            return 'REVIEW'
        return 'SETTLED' if self.posted_at else 'WAITING'

    @property
    def posted_income(self):
        return self.expected_income if self.posted_at else None

    def amounts(self):
        def hundredths(amount):
            return convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if amount is not None else None

        return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': hundredths(self.expected_income),
                'posted_income': hundredths(self.posted_income), 'posted_at': self.posted_at}


UNKNOWN_SEAT = SeatIncome()


@dataclass(frozen=True)
class OrderIncome:
    status: str
    seats: dict[int, SeatIncome]
    shop_income: int | None = None

    def person(self, account_id, provider_id, *, report_id=None):
        seat = self.seats.get(account_id)
        if not seat or seat.provider_id != provider_id or (report_id is not None and seat.report_id != report_id):
            return UNKNOWN_SEAT
        return seat


UNKNOWN_ORDER = OrderIncome('REVIEW', {})


def for_order(order):
    if (order.escort_mode != Order.EscortMode.DOUBLE or order.price_unit_snapshot not in HOURLY_UNITS
            or (order.payment_status not in (Order.PaymentStatus.PARTIALLY_REFUNDED, Order.PaymentStatus.REFUNDED)
                and not order.refunded_at)):
        return None
    store = current_store()
    if not store or order._state.db != store.database_alias:
        return UNKNOWN_ORDER
    if not hasattr(order, '_display_dual_hourly'):
        # A surviving receipt marker is enough to suppress the old split when its link is damaged.
        has_receipt = order.refund_records.filter(
            Q(dual_hourly_completion__isnull=False) | Q(benefit_effects__has_key=DUAL_REFUND_PROOF)).exists()
        order._display_dual_hourly = _read(order.pk) if has_receipt else None
    return order._display_dual_hourly


def for_report(report):
    display = for_order(report.order) if report.order_id else None
    return display.person(report.provider_account_id, report.provider_id, report_id=report.pk) if display else None


def _read(order_id):
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)
            lock_existing_order_money()
            refund = applied_dual_hourly_refund(order)
            if not refund:
                return UNKNOWN_ORDER
            evidence = verify_dual_hourly_refund(order, refund)
            split = evidence.settlement
            credits = list(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME'])
                           .select_related('wallet'))
            assignments = list(order.providers.all())
            identities = dict(LegacyAccountMap.objects.filter(
                account_id__in=[row.provider_account_id for row in assignments],
                account__account_type='PROVIDER',
            ).values_list('account_id', 'legacy_user_id'))
            seats = {}
            for row in assignments:
                amount = (split.affected_provider_income if row.provider_account_id == split.affected_provider_account_id
                          else split.other_provider_income)
                seats[row.provider_account_id] = (
                    _read_seat(order, row, amount, credits, refund.created_at)
                    if identities.get(row.provider_account_id) == row.provider_id else UNKNOWN_SEAT)

            if any(seat.status == 'REVIEW' for seat in seats.values()):
                return OrderIncome('REVIEW', seats)
            if not order.settled_at:
                verified_ids = {seat.credit.pk for seat in seats.values() if seat.credit}
                if {tx.pk for tx in credits} != verified_ids:
                    return OrderIncome('REVIEW', seats)
                return OrderIncome('WAITING', seats, split.shop_income)
            try:
                payment = order.transactions.get(pk=split.principal.payment_id)
                dual_hourly_fee_basis(payment, order.settled_at, evidence.original_coin_hundredths, refund)
            except SettlementError:
                return OrderIncome('REVIEW', seats)
            return OrderIncome('SETTLED', seats, split.shop_income)
    except (DatabaseError, ObjectDoesNotExist, SettlementError, ValidationError, ValueError):
        return UNKNOWN_ORDER


def _read_seat(order, row, amount, credits, refunded_at):
    from engagement.confirmation import aftersale_deadline
    from orders.services import missing_report_evidence

    report = order.provider_reports.filter(provider_id=row.provider_id).first()
    if (not report or (report.provider_account_id, report.amount, report.commission_rate)
            != (row.provider_account_id, row.settlement_base, row.commission_rate)):
        return UNKNOWN_SEAT
    own_credits = [tx for tx in credits if tx.tx_type == Transaction.TxType.INCOME and (
        tx.wallet.account_id == row.provider_account_id or tx.wallet.user_id == row.provider_id)]
    if report.status == ProviderReport.Status.APPROVED:
        try:
            clock = require_clock()
            verify_legacy_service_reports(order, clock, require_approved=True,
                                          provider_ids={row.provider_id}, require_chain=True)
        except SettlementError:
            return UNKNOWN_SEAT
        if not order.completed_at or report.submitted_at < order.completed_at or missing_report_evidence(report):
            return UNKNOWN_SEAT
    elif row.settled_at:
        return UNKNOWN_SEAT
    if not row.settled_at:
        return UNKNOWN_SEAT if own_credits or order.settled_at else SeatIncome(row.provider_id, report.pk, amount)
    deadline = max(refunded_at, aftersale_deadline(order),
                   report.submitted_at + timedelta(hours=order.service_freeze_hours), report.audited_at)
    if not deadline <= row.settled_at <= min(clock.at, order.settled_at or clock.at):
        return UNKNOWN_SEAT
    if len(own_credits) != (1 if amount else 0):
        return UNKNOWN_SEAT
    credit = own_credits[0] if amount else None
    if credit and (not _valid_credit(credit, order_id=order.pk, amount=amount, kind=Transaction.TxType.INCOME,
                                     units=LEGACY_COIN_UNITS)
                   or (credit.wallet.account_id, credit.wallet.user_id) != (row.provider_account_id, row.provider_id)
                   or credit.created_at != row.settled_at or credit.remark != f'订单收入：{order.order_no}'):
        return UNKNOWN_SEAT
    return SeatIncome(row.provider_id, report.pk, amount, row.settled_at, credit)
