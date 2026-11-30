"""Release add-on earnings with the corresponding transferred service segments."""
from django.conf import settings

from .models import OrderSegmentAddonSettlement, OrderSegmentReport
from .settlement import SettlementError
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.settlement_clocks import (ClockConflict, receipt, record,
                                      require_clock, verify)


def _parts(manifest):
    funding = manifest.plan.get('points_funding') or manifest.plan.get('ordinary_transfer_funding') or {}
    return funding.get('addons', [])


def enabled():
    from .addon_settlement import enabled as addon_enabled
    return bool(getattr(settings, 'ADDON_SEGMENT_SETTLEMENT_INTERNAL_TESTING', False) and addon_enabled())


def validate_records(order, manifest, people, known, *, clock=None, prior=None, account_id=None):
    clock = require_clock(clock)
    from .segment_settlement import _valid_tx

    parts = _parts(manifest)
    expected = {(p['payment_id'], p['segment_id']): p for p in parts}
    if len(expected) != len(parts):
        raise SettlementError('加购履约段重复')
    query = manifest.addon_settlements.select_for_update().select_related(
        'segment', 'report', 'payment__intent', 'income_transaction__wallet')
    if account_id is not None:
        query = query.filter(segment__provider_account_id=account_id)
    rows = list(query)
    deposits = set()
    for row in rows:
        part = expected.get((row.payment_id, row.segment_id))
        person = people.get(row.segment.provider_account_id)
        if (not part or not person or row.payment.intent.order_id != order.pk
                or row.report.segment_id != row.segment_id or row.segment_id not in person.segment_ids
                or part['provider_account_id'] != row.segment.provider_account_id
                or row.amount != part['provider_income_units'] or row.settled_at != person.settled_at
                or row.payment.settlements.filter(segment_id=row.segment_id).exists()):
            raise SettlementError('加购逐段结算记录待核对')
        verify(order, 'PERSON', person.pk, 'PERSON', person.settled_at, clock)
        verify(order, 'ADDON', row.pk, 'ADDON', row.settled_at, clock)
        person_clock = receipt(order, 'PERSON', person.pk, 'PERSON')
        addon_clock = receipt(order, 'ADDON', row.pk, 'ADDON')
        if (not person_clock or not addon_clock
                or person_clock.clock_evidence != addon_clock.clock_evidence):
            raise ClockConflict('加购与主单逐段结算未使用同一时钟证据')
        if row.amount:
            income = row.income_transaction
            units = COIN_HUNDREDTHS if prior is not None and person.pk not in prior else LEGACY_COIN_UNITS
            if not _valid_tx(income, order=order, account_id=person.account_id,
                    amount=convert_coin_units(row.amount, LEGACY_COIN_UNITS, units),
                    kind=Transaction.TxType.INCOME, units=units):
                raise SettlementError('加购逐段收益流水待核对')
            if units == COIN_HUNDREDTHS:
                from club_accounts.models import LegacyAccountMap
                from wallet.models import IncomeHold, RefundDepositIncomeApplication
                from .segment_wallet_cutover import precise_deposit_pair

                if (income.remark != f'订单收入：{order.order_no} 加购 {row.payment_id}'
                        or income.created_at < row.settled_at
                        or not LegacyAccountMap.objects.filter(account_id=person.account_id,
                            legacy_user_id=income.wallet.user_id).exists()
                        or IncomeHold.objects.filter(income_transaction=income).exists()):
                    raise SettlementError('百分位加购逐段收益的时点或归属待核对')
                application = RefundDepositIncomeApplication.objects.filter(source_transaction=income).select_related('profile').first()
                if application and (application.available_amount != income.amount or application.applied_amount
                        or application.account_id != person.account_id or application.profile.account_id != person.account_id
                        or application.profile.user_id != income.wallet.user_id or application.repayments.exists()):
                    raise SettlementError('百分位加购逐段收益的押金补差待核对')
                debit, credit = precise_deposit_pair(order, income, [row.segment_id])
                if debit:
                    deposits.update((debit.pk, credit.pk))
            elif prior is not None and person.pk in prior:
                from .segment_wallet_cutover import legacy_addon_deposit_pair

                debit, credit = legacy_addon_deposit_pair(order, manifest, income, [row.segment_id],
                    remark=f'订单收入：{order.order_no} 加购 {row.payment_id}')
                if debit:
                    deposits.update((debit.pk, credit.pk))
            known.add(row.income_transaction_id)
        elif row.income_transaction_id:
            raise SettlementError('零收益加购存在流水')
    paid = {(row.payment_id, row.segment_id) for row in rows}
    required = {key for key, part in expected.items() if part['provider_account_id'] in people}
    if paid != required:
        raise SettlementError('已结算陪玩的加购记录不完整')
    return deposits


def settle_person(order, manifest, person, profile, *, now, trace_id, units):
    from .services import _credit_wallet
    from wallet.income import hold_provider_income

    clock = require_clock(now)
    person_clock = receipt(order, 'PERSON', person.pk, 'PERSON')
    if (not person_clock or person_clock.observed_at != clock.at
            or person_clock.clock_evidence != clock.evidence):
        raise ClockConflict('逐人结算时钟证据缺失或与加购结算不一致')
    parts = _parts(manifest)
    for part in parts:
        if part['provider_account_id'] != person.account_id:
            continue
        if part['segment_id'] not in person.segment_ids:
            raise SettlementError('加购不属于陪玩的履约段')
        report = OrderSegmentReport.objects.get(segment_id=part['segment_id'])
        amount = part['provider_income_units']
        income = _credit_wallet(order=order, amount=convert_coin_units(amount, LEGACY_COIN_UNITS, units),
            tx_type=Transaction.TxType.INCOME, coin_units_per_coin=units,
            remark=f'订单收入：{order.order_no} 加购 {part["payment_id"]}', event='order.addon_settle.segment',
            trace_id=trace_id, user_id=profile.user_id, account_id=profile.account_id, log_after_commit=True)
        if income:
            hold_provider_income(income, profile=profile, hold_hours=0, deposit_percent=order.service_deposit_percent,
                                 apply_without_hold=True, allow_precise_earnings_deposit=units == COIN_HUNDREDTHS)
        addon = OrderSegmentAddonSettlement.objects.create(payment_id=part['payment_id'], segment_id=part['segment_id'],
            manifest=manifest, report=report, amount=amount, income_transaction=income, settled_at=clock.at)
        record(order, 'ADDON', addon.pk, 'ADDON', clock)
