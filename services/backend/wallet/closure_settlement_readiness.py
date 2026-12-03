"""Read-only, store-local E3 funds preflight; never a finalization grant."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.utils import timezone

from club_accounts.models import ClubAccount
from engagement.models import PointFundingLot
from stores.context import store_context
from stores.db import transaction
from stores.models import PlatformAuditEvent

from .book_snapshot import read_wallet_book
from .closure_return_audit import _matches as audit_matches, read_event
from .closure_return_sources import CASH_LOT_KINDS, RECHARGE_KEY, verified_source_balances
from .closure_returns import (COIN_TOTAL_FIELDS, PRINCIPAL_RETURN_FEE, SETTLED_STATUSES,
                              ClosureReturnError, _payment_fee, closure_return_list)
from .models import ClosureReturnCase, ClosureReturnOutbox, RechargeRecord
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


SHA256 = re.compile(r'[0-9a-f]{64}')
BUSINESS_BLOCKERS = {
    'EMPTY_ACCOUNT_LIST', 'READY_TO_PREPARE', 'FROZEN', 'NON_PRINCIPAL_BALANCE',
    'NEW_AVAILABLE_BALANCE', 'PAID_WITH_NEW_BALANCE', 'RELEASED_WITH_BALANCE',
}
AMOUNT_FIELDS = (
    'wallet_units', 'principal_units', 'gift_units', 'compensation_units',
    'points_hundredths', 'frozen_units', 'paid_fen',
)


def _blocker(code, *, case=None, account_id=None, business_cycle=None):
    if case is not None:
        return {
            'code': code, 'object_type': 'CLOSURE_RETURN_CASE', 'object_id': str(case.pk),
            'account_id': case.account_id, 'business_cycle': case.business_cycle,
        }
    row = {'code': code, 'object_type': 'BOSS_ACCOUNT' if account_id is not None else 'STORE'}
    if account_id is not None:
        row['object_id'] = str(account_id)
        row['account_id'] = account_id
    if business_cycle is not None:
        row['business_cycle'] = business_cycle
    return row


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _read_failure(store):
    blockers = [{'code': 'READ_INCOMPLETE', 'object_type': 'STORE', 'object_id': str(store.pk)}]
    facts = {
        'version': 'E3_FUNDS_V1',
        'store': {'id': store.pk, 'slug': store.slug, 'database_alias': store.database_alias},
        'blockers': blockers,
    }
    return {
        'status': 'UNKNOWN', 'complete': False, 'counts': None, 'totals': None,
        'blockers': blockers, 'facts_sha256': _digest(facts),
    }


def _common_case_errors(case, *, refund_observed_after=None):
    errors = []
    freeze = case.freeze_transaction
    if (freeze is None or freeze.wallet_id != case.wallet_id or freeze.tx_type != 'CLOSURE_FREEZE'
            or freeze.coin_units_per_coin != case.coin_units_per_coin
            or freeze.status != 'SUCCESS' or freeze.amount != -case.principal_units
            or freeze.balance_after != freeze.balance_before - case.principal_units):
        errors.append('FREEZE_TRANSACTION_INVALID')
    snapshots = list(case.lots.select_related('source_lot').order_by('id'))
    if (not snapshots or sum(row.principal_units for row in snapshots) != case.principal_units
            or any(row.principal_units <= 0 or row.gift_units != 0
                   or row.principal_units != row.remaining_units
                   or row.source_lot.account_id != case.account_id
                   or row.source_lot.source_key != row.source_key
                   or row.source_lot.kind not in CASH_LOT_KINDS
                   or row.source_lot.kind != row.source_kind for row in snapshots)):
        return errors + ['FROZEN_SNAPSHOT_INVALID']
    _, verified, reasons = verified_source_balances(
        case.account, [row.source_lot for row in snapshots], business_cycle=case.business_cycle,
        units=COIN_HUNDREDTHS, refund_observed_after=refund_observed_after,
        snapshot_principal_hundredths={
            row.source_lot_id: convert_coin_units(row.principal_units, case.coin_units_per_coin, COIN_HUNDREDTHS)
            for row in snapshots
        },
    )
    if not verified or reasons:
        errors.append('FROZEN_SNAPSHOT_INVALID')
    return errors


def _prepare_errors(case, events):
    prepare = events.get('PREPARED')
    if (prepare is None or prepare.from_status != 'READY_TO_PREPARE' or prepare.to_status != 'FROZEN'
            or prepare.platform_actor_id != case.prepared_by or not isinstance(prepare.detail, dict)):
        return ['PREPARE_EVENT_INVALID']
    detail = prepare.detail
    if (detail.get('account_id') != case.account_id
            or detail.get('business_cycle') != case.business_cycle
            or detail.get('principal_units') != case.principal_units
            or detail.get('coin_units_per_coin', LEGACY_COIN_UNITS) != case.coin_units_per_coin
            or (case.coin_units_per_coin == COIN_HUNDREDTHS and detail.get('tail_hundredths') != case.tail_hundredths)
            or detail.get('refund_fen') != case.principal_refund_fen
            or detail.get('freeze_transaction_id') != case.freeze_transaction_id):
        return ['PREPARE_EVENT_INVALID']
    if 'source_parts' in detail:
        parts = detail['source_parts']
        captured = list(case.lots.order_by('source_lot_id').values_list('source_lot_id', 'principal_units'))
        if not isinstance(parts, list) or len(parts) != len(captured):
            return ['PREPARE_EVENT_INVALID']
        for part, (lot_id, principal) in zip(parts, captured):
            if (not isinstance(part, dict) or set(part) != {
                'lot_id', 'remaining_before', 'gift_before', 'principal_frozen',
            } or any(type(value) is not int for value in part.values())
                    or (part['lot_id'], part['principal_frozen']) != (lot_id, principal)
                    or part['gift_before'] < 0 or part['remaining_before'] != principal + part['gift_before']):
                return ['PREPARE_EVENT_INVALID']
    return []


def _prepared_receipt_matches(case, event):
    detail, response = event.detail, event.response
    if not isinstance(detail, dict) or not isinstance(response, dict):
        return False
    freeze = case.freeze_transaction
    receipt = {
        'account_id': case.account_id, 'business_cycle': case.business_cycle,
        'principal_units': case.principal_units, 'refund_fen': case.principal_refund_fen, 'paid_fen': 0,
        'wallet_balance': freeze.balance_after, 'wallet_units': freeze.balance_after,
        'wallet_frozen_units': case.principal_units, 'frozen_units': case.principal_units,
    }
    posting = {
        'wallet_before': freeze.balance_before, 'wallet_after': freeze.balance_after,
        'frozen_before': 0, 'frozen_after': case.principal_units,
    }
    return (
        response.get('case_id') == str(case.pk) and response.get('status') == 'FROZEN'
        and response.get('coin_units_per_coin', LEGACY_COIN_UNITS) == case.coin_units_per_coin
        and type(response.get('tail_hundredths', 0)) is int and response.get('tail_hundredths', 0) == case.tail_hundredths
        and all(type(response.get(key)) is int and response[key] == expected for key, expected in receipt.items())
        and all(type(detail.get(key)) is int and detail[key] == expected for key, expected in posting.items())
    )


def _audit_errors(store, case):
    """Read tenant event/outbox facts and matching control audits without repair."""
    errors = []
    event_facts = []
    events = list(case.events.order_by('created_at', 'id'))
    if not events:
        return ['CASE_EVENTS_MISSING'], event_facts
    for event in events:
        event_facts.append({'event_id': str(event.pk), 'kind': event.kind})
        try:
            facts = read_event(store, event.pk)
        except (ValueError, AttributeError, TypeError):
            errors.append('RETURN_EVENT_INVALID')
            continue
        outbox = ClosureReturnOutbox.objects.filter(event_id=event.pk).first()
        if outbox is None:
            errors.append('RETURN_OUTBOX_MISSING')
            continue
        event_facts[-1]['outbox_status'] = outbox.status
        if outbox.status == 'PENDING':
            errors.append('RETURN_OUTBOX_PENDING')
            continue
        if outbox.status == 'REVIEW':
            errors.append('RETURN_AUDIT_REVIEW')
            continue
        if outbox.status != 'RECORDED':
            errors.append('RETURN_OUTBOX_INVALID')
            continue
        event_facts[-1]['audit_id'] = outbox.audit_id
        if outbox.audit_id is None:
            errors.append('RETURN_AUDIT_MISSING')
            continue
        audits = list(PlatformAuditEvent.objects.filter(
            action=facts['action'], target_store_slug=store.slug,
            target_type='closure_return_event', target_id=facts['event_id'],
        ).order_by('id')[:2])
        if not audits:
            errors.append('RETURN_AUDIT_MISSING')
        elif len(audits) != 1 or audits[0].pk != outbox.audit_id or not audit_matches(audits[0], store, facts):
            errors.append('RETURN_AUDIT_MISMATCH')
        elif case.status == 'PAID':
            # Bind the original request, proof and receipt without exposing them in preflight.
            event_facts[-1]['receipt_sha256'] = _digest({
                'actor': str(event.platform_actor_id), 'audit': audits[0].detail, 'response': event.response,
            })
    return list(dict.fromkeys(errors)), event_facts


def _tail_valid(case, detail, response):
    if not isinstance(detail, dict) or not isinstance(response, dict):
        return False
    tail = case.tail_transaction
    amount = case.tail_hundredths
    return bool(
        type(detail.get('tail_hundredths', 0)) is int and detail.get('tail_hundredths', 0) == amount
        and type(response.get('tail_hundredths', 0)) is int
        and response.get('tail_hundredths', 0) == amount
        and detail.get('tail_transaction_id') == case.tail_transaction_id
        and ((tail is None and not amount) or (
            tail is not None and amount > 0 and tail.amount == amount
            and tail.coin_units_per_coin == COIN_HUNDREDTHS and tail.wallet_id != case.wallet_id
            and tail.wallet.account_id is None and tail.wallet.user_id is not None
            and tail.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME
            and tail.tx_type == 'CLOSURE_TAIL' and tail.status == 'SUCCESS'
            and tail.balance_after - tail.balance_before == amount
            and tail.external_tx_id == str(case.pk) and tail.reversal_of_id is None and not tail.reversals.exists()
        ))
    )


def _settled_event_valid(case, event):
    detail, response = event.detail, event.response
    if not _tail_valid(case, detail, response):
        return False
    units = detail.get('coin_units_per_coin', LEGACY_COIN_UNITS)
    if type(units) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or units < case.coin_units_per_coin:
        return False
    principal = case.principal_in(units)
    if units == COIN_HUNDREDTHS and (
        type(detail.get('frozen_before')) is not int or type(detail.get('frozen_after')) is not int
        or detail['frozen_after'] < 0 or detail['frozen_before'] - detail['frozen_after'] != principal
        or response.get('wallet_frozen_units') != detail['frozen_after']
    ):
        return False
    return (
        all(type(response.get(key)) is int for key in ('business_cycle', 'principal_units', 'paid_fen', 'refund_fen'))
        and type(detail.get('amount_fen')) is int and detail['amount_fen'] == case.paid_fen
        and detail.get('channel_status') == 'NOT_REQUESTED'
        and response.get('channel_status') == 'NOT_REQUESTED'
        and response.get('case_id') == str(case.pk)
        and response.get('business_cycle') == case.business_cycle
        and response.get('status') == case.status
        and response.get('paid_fen') == case.paid_fen
        and response.get('refund_fen') == case.principal_refund_fen
        and response.get('coin_units_per_coin', LEGACY_COIN_UNITS) == units
        and response.get('principal_units') == principal
    )


def _tail_settled_errors(case, events):
    errors = _prepare_errors(case, events)
    event = events.get('TAIL_SETTLED')
    if (set(events) != {'PREPARED', 'TAIL_SETTLED'} or event is None
            or event.from_status != 'FROZEN' or event.to_status != 'TAIL_SETTLED'
            or case.principal_refund_fen != 0 or case.paid_fen != 0 or not case.tail_hundredths
            or case.payment_transaction_id is not None or case.proof_sha256 or case.external_reference_sha256
            or not _settled_event_valid(case, event)
            or any(key in event.detail for key in ('payment_transaction_id', 'proof_sha256', 'proof_ref',
                                                   'occurred_at', 'external_reference_sha256'))):
        errors.append('TAIL_SETTLEMENT_INVALID')
    else:
        try:
            if _payment_fee(event) != PRINCIPAL_RETURN_FEE:
                errors.append('TAIL_SETTLEMENT_INVALID')
        except ClosureReturnError:
            errors.append('TAIL_SETTLEMENT_INVALID')
    return errors


def _paid_errors(case, events, *, for_preflight=False):
    errors = _prepare_errors(case, events)
    if len(events) != 2 or set(events) != {'PREPARED', 'PAYMENT_RECORDED'}:
        errors.append('PAYMENT_EVENT_INVALID')
    prepare = events.get('PREPARED')
    if for_preflight and prepare is not None and not _prepared_receipt_matches(case, prepare):
        errors.append('PREPARE_EVENT_INVALID')
    event = events.get('PAYMENT_RECORDED')
    payment = case.payment_transaction
    if (case.wallet.account_id != case.account_id or case.freeze_transaction.reversal_of_id
            or case.freeze_transaction.reversals.exists()):
        errors.append('FREEZE_TRANSACTION_INVALID')
    if (payment is None or payment.wallet_id != case.wallet_id or payment.tx_type != 'CLOSURE_PAYMENT'
            or payment.status != 'SUCCESS' or payment.amount != 0
            or payment.balance_after != payment.balance_before
            or payment.reversal_of_id is not None or payment.reversals.exists()):
        errors.append('PAYMENT_TRANSACTION_INVALID')
    if (case.paid_fen != case.principal_refund_fen
            or not case.paid_at or timezone.is_naive(case.paid_at)
            or not case.offline_occurred_at or timezone.is_naive(case.offline_occurred_at) or not case.paid_by):
        errors.append('PAYMENT_AMOUNT_INVALID')
    if (not SHA256.fullmatch(case.proof_sha256 or '') or not case.proof_ref
            or case.proof_ref != f'closure-proof:{case.pk}'
            or not SHA256.fullmatch(case.external_reference_sha256 or '')
            or not case.external_reference_masked):
        errors.append('PAYMENT_PROOF_INVALID')
    if payment is not None and payment.external_tx_id != case.external_reference_sha256:
        errors.append('PAYMENT_TRANSACTION_INVALID')
    if event is None:
        return list(dict.fromkeys(errors))
    detail = event.detail
    try:
        fee = _payment_fee(event)
        # Older cash receipts remain readable, but closure needs an explicit fee fact.
        has_source_parts = prepare and isinstance(prepare.detail, dict) and 'source_parts' in prepare.detail
        if (for_preflight or has_source_parts) and fee['fee_fen'] != 0:
            errors.append('PAYMENT_EVENT_INVALID')
    except ClosureReturnError:
        errors.append('PAYMENT_EVENT_INVALID')
    if (event.from_status != 'FROZEN' or event.to_status != 'PAID'
            or event.platform_actor_id != case.paid_by or not isinstance(detail, dict)
            or detail.get('amount_fen') != case.paid_fen
            or detail.get('proof_sha256') != case.proof_sha256
            or detail.get('proof_ref') != case.proof_ref
            or detail.get('external_reference_sha256') != case.external_reference_sha256
            or detail.get('external_reference_masked') != case.external_reference_masked
            or not case.offline_occurred_at or detail.get('occurred_at') != case.offline_occurred_at.isoformat()
            or detail.get('payment_transaction_id') != case.payment_transaction_id
            or (payment is not None and payment.coin_units_per_coin !=
                detail.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            or detail.get('channel_status') != 'NOT_REQUESTED'):
        errors.append('PAYMENT_EVENT_INVALID')
    if (not _settled_event_valid(case, event) or type(event.response.get('account_id')) is not int
            or event.response['account_id'] != case.account_id
            or payment is None or event.response.get('wallet_balance') != payment.balance_after
            or not _settlement_balances_match(case, event)):
        errors.append('PAYMENT_EVENT_INVALID')
    return list(dict.fromkeys(errors))


def _release_errors(case, events):
    errors = _prepare_errors(case, events)
    if len(events) != 2 or set(events) != {'PREPARED', 'RELEASED'}:
        errors.append('RELEASE_EVENT_INVALID')
    release = case.release_transaction
    if (release is None or release.wallet_id != case.wallet_id or release.tx_type != 'CLOSURE_RELEASE'
            or release.status != 'SUCCESS' or release.coin_units_per_coin < case.coin_units_per_coin
            or release.amount != case.principal_in(release.coin_units_per_coin)
            or release.balance_after != release.balance_before + release.amount
            or release.reversal_of_id != case.freeze_transaction_id):
        errors.append('RELEASE_TRANSACTION_INVALID')
    if (not case.released_at or timezone.is_naive(case.released_at) or not case.released_by
            or not case.release_reason):
        errors.append('RELEASE_EVENT_INVALID')
    event = events.get('RELEASED')
    if event is None:
        return list(dict.fromkeys(errors))
    detail = event.detail
    response = event.response
    units = detail.get('coin_units_per_coin', LEGACY_COIN_UNITS) if isinstance(detail, dict) else None
    if (event.from_status != 'FROZEN' or event.to_status != 'RELEASED'
            or event.platform_actor_id != case.released_by or not isinstance(detail, dict)
            or type(units) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or units < case.coin_units_per_coin
            or detail.get('reason') != case.release_reason
            or detail.get('principal_units') != case.principal_in(units)
            or detail.get('release_transaction_id') != case.release_transaction_id
            or detail.get('original_freeze_transaction_id') != case.freeze_transaction_id):
        errors.append('RELEASE_EVENT_INVALID')
    if (not isinstance(response, dict) or response.get('case_id') != str(case.pk)
            or response.get('business_cycle') != case.business_cycle
            or response.get('status') != 'RELEASED' or response.get('paid_fen') != 0
            or response.get('coin_units_per_coin', LEGACY_COIN_UNITS) != units
            or response.get('refund_fen') is not None
            or release is not None and response.get('wallet_balance') != release.balance_after):
        errors.append('RELEASE_EVENT_INVALID')
    return list(dict.fromkeys(errors))


def closure_return_event_verified(event, *, allow_later_refund_observation=False):
    """Recompute the original response from the case and its immutable money facts."""
    case = event.case
    if allow_later_refund_observation and (event.kind != 'PREPARED' or case.status != 'FROZEN'
                                          or case.account.business_cycle != case.business_cycle):
        return False
    refund_observed_after = event.created_at if allow_later_refund_observation else None
    detail, response = event.detail, event.response
    if (case.migration_review_required or case.wallet.account_id != case.account_id
            or case.freeze_transaction.reversal_of_id
            or not isinstance(detail, dict) or not isinstance(response, dict)
            or response.get('account_id') != case.account_id or response.get('case_id') != str(case.pk)
            or response.get('business_cycle') != case.business_cycle or response.get('status') != event.to_status
            or type(response.get('wallet_balance')) is not int or type(response.get('wallet_frozen_units')) is not int
            or response.get('wallet_balance') != response.get('wallet_units')
            or response.get('wallet_frozen_units') != response.get('frozen_units')
            or _common_case_errors(case, refund_observed_after=refund_observed_after)):
        return False
    events = {row.kind: row for row in case.events.all()}
    if allow_later_refund_observation and len(events) != 1:
        return False
    if event.kind == 'PREPARED':
        reversals = case.freeze_transaction.reversals.values_list('pk', flat=True)
        return (not _prepare_errors(case, events) and _prepared_receipt_matches(case, event)
                and list(reversals) == ([case.release_transaction_id] if case.status == 'RELEASED' else []))
    if event.kind == 'PAYMENT_RECORDED':
        return (not _paid_errors(case, events)
                and not ClosureReturnCase.objects.filter(status='PAID', external_reference_sha256=case.external_reference_sha256)
                .exclude(pk=case.pk).exists())
    if event.kind == 'TAIL_SETTLED':
        return (not _tail_settled_errors(case, events) and not case.freeze_transaction.reversals.exists()
                and _settlement_balances_match(case, event))
    if event.kind == 'RELEASED':
        if _release_errors(case, events):
            return False
        release = case.release_transaction
        before, after = detail.get('frozen_before'), detail.get('frozen_after')
        return (not release.reversals.exists()
                and list(case.freeze_transaction.reversals.values_list('pk', flat=True)) == [release.pk]
                and detail.get('coin_units_per_coin', LEGACY_COIN_UNITS) == release.coin_units_per_coin
                and response.get('principal_units') == release.amount
                and detail.get('wallet_before') == release.balance_before
                and detail.get('wallet_after') == release.balance_after
                and type(before) is int and type(after) is int and before - after == release.amount
                and after >= 0 and response.get('wallet_frozen_units') == after)
    return False


def _settlement_balances_match(case, event):
    detail, response = event.detail, event.response
    before, after = detail.get('frozen_before'), detail.get('frozen_after')
    balance, frozen = response.get('wallet_balance'), response.get('wallet_frozen_units')
    wallet_units, frozen_units = response.get('wallet_units'), response.get('frozen_units')
    return (all(type(value) is int for value in (before, after, balance, frozen, wallet_units, frozen_units))
            and balance == wallet_units and frozen == frozen_units and after >= 0
            and before - after == case.principal_in(detail.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            and after == frozen and detail.get('wallet_balance_at_settlement', balance) == balance)


def _row_facts(row):
    return {**{key: row.get(key) for key in (
        'case_id', 'account_id', 'business_cycle', 'status', 'wallet_units', 'principal_units',
        'gift_units', 'compensation_units', 'points_hundredths', 'frozen_units', 'refund_fen',
        'paid_fen', 'version', 'blocking_reasons',
    )}, **{key: row[key] for key in ('coin_units_per_coin', 'tail_hundredths') if key in row}}


def _gift_quote_reconciles(snapshot, amount, gift):
    if not isinstance(snapshot, dict):
        return False
    version = snapshot.get('version')
    matches = snapshot.get('matches')
    if (not isinstance(version, str) or not SHA256.fullmatch(version)
            or not isinstance(matches, list) or not matches
            or type(snapshot.get('amount')) is not int or snapshot['amount'] != amount
            or type(snapshot.get('gift_amount')) is not int or snapshot['gift_amount'] != gift
            or type(snapshot.get('remaining')) is not int):
        return False

    remaining = amount
    credited = 0
    matched_ids = set()
    for tier in matches:
        if (not isinstance(tier, dict) or any(type(tier.get(field)) is not int
                for field in ('id', 'amount', 'gift_amount', 'count', 'gift_total'))):
            return False
        if tier['id'] < 1 or tier['id'] in matched_ids or tier['amount'] < 1 or tier['gift_amount'] < 0:
            return False
        matched_ids.add(tier['id'])
        count, remaining = divmod(remaining, tier['amount'])
        subtotal = count * tier['gift_amount']
        if not count or count != tier['count'] or subtotal != tier['gift_total']:
            return False
        credited += subtotal
    return remaining == snapshot['remaining'] and credited == gift


def _unverified_gift_terms(rows):
    # Verify the original matched tiers using the persisted amounts in their
    # own units. They do not contain the full table behind the version hash.
    cycles = {row['account_id']: row['business_cycle'] for row in rows if (row['gift_units'] or 0) > 0}
    if not cycles:
        return set()
    lots = PointFundingLot.objects.filter(
        account_id__in=cycles, kind=PointFundingLot.Kind.RECHARGE, gift_remaining__gt=0,
    ).values_list('account_id', 'source_key')
    sources = []
    unverified = set()
    for account_id, source_key in lots:
        match = RECHARGE_KEY.fullmatch(source_key)
        if match is None:
            unverified.add(account_id)
        else:
            sources.append((int(match[1]), account_id, cycles[account_id]))
    records = RechargeRecord.objects.filter(pk__in={source[0] for source in sources}).values_list(
        'pk', 'account_id', 'account_business_cycle', 'amount', 'gift_amount', 'bonus_snapshot',
    )
    verified = {(pk, account_id, cycle) for pk, account_id, cycle, amount, gift, snapshot in records
                if _gift_quote_reconciles(snapshot, amount, gift)}
    return unverified | {account_id for source, account_id, cycle in sources
                         if (source, account_id, cycle) not in verified}


def _build_funds(store):
    account_total = ClubAccount.objects.filter(account_type=ClubAccount.AccountType.BOSS).count()
    # The existing function always computes all rows before slicing. Dynamic
    # sizing removes external pagination and any hidden later page; a changed
    # account set becomes an explicit incomplete fact instead of a partial scan.
    listing = closure_return_list(page=1, page_size=max(1, account_total))
    rows = listing['list']
    blockers = []
    facts_accounts = []
    blocked_accounts = set()
    complete = bool(listing['summary']['complete'])
    if (listing['total'] != account_total or listing['has_more']
            or len(rows) != account_total or listing['page'] != 1):
        blockers.append(_blocker('ACCOUNT_SET_CHANGED'))
        complete = False
    if not rows:
        blockers.append(_blocker('EMPTY_ACCOUNT_LIST'))
    status_counts = {key: listing['summary']['counts'].get(key, 0)
                     for key in ('READY_TO_PREPARE', 'REVIEW_REQUIRED', 'FROZEN', 'PAID', 'RELEASED')}
    units = listing['summary'].get('coin_units_per_coin', LEGACY_COIN_UNITS)
    if units == COIN_HUNDREDTHS:
        status_counts['TAIL_SETTLED'] = listing['summary']['counts'].get('TAIL_SETTLED', 0)
    unverified_gift_terms = _unverified_gift_terms(rows)
    for row in rows:
        facts_accounts.append(_row_facts(row))
        account_id = row.get('account_id')
        cycle = row.get('business_cycle')
        status = row.get('status')
        reasons = list(row.get('blocking_reasons') or [])
        if status == 'READY_TO_PREPARE':
            blockers.append(_blocker('READY_TO_PREPARE', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
        elif status == 'FROZEN':
            blockers.append(_blocker('FROZEN', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
        elif status == 'REVIEW_REQUIRED':
            for reason in reasons:
                if reason != 'ZERO_BALANCE':
                    blockers.append(_blocker(reason, account_id=account_id, business_cycle=cycle))
                    blocked_accounts.add(account_id)
            if not reasons or (set(reasons) != {'ZERO_BALANCE'}):
                if not reasons:
                    blockers.append(_blocker('FUNDS_REVIEW_REQUIRED', account_id=account_id, business_cycle=cycle))
                    blocked_accounts.add(account_id)
        elif status not in (*SETTLED_STATUSES, 'RELEASED'):
            blockers.append(_blocker('FUNDS_STATE_UNKNOWN', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
        if any(row.get(field) is None for field in AMOUNT_FIELDS):
            blockers.append(_blocker('AMOUNT_UNKNOWN', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
            complete = False
        if (row.get('gift_units') or 0) > 0 or (row.get('compensation_units') or 0) > 0:
            blockers.append(_blocker('NON_PRINCIPAL_BALANCE', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
        if account_id in unverified_gift_terms:
            blockers.append(_blocker('CASH_TERMS_MISMATCH', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
        if 'NEW_AVAILABLE_BALANCE' in reasons:
            blockers.append(_blocker('NEW_AVAILABLE_BALANCE', account_id=account_id, business_cycle=cycle))
            blocked_accounts.add(account_id)
    if not listing['summary']['complete']:
        complete = False

    cases = list(ClosureReturnCase.objects.select_related(
        'account', 'wallet', 'freeze_transaction', 'payment_transaction', 'release_transaction', 'tail_transaction__wallet__user',
    ).order_by('account_id', 'business_cycle', 'created_at', 'id'))
    valid_paid, valid_released, valid_tail = set(), set(), set()
    case_facts = []
    external_groups = defaultdict(list)
    rows_by_account = {row['account_id']: row for row in rows}
    for case in cases:
        events = {event.kind: event for event in case.events.all()}
        if len(events) != case.events.count():
            case_errors = ['CASE_EVENT_INVALID']
        else:
            case_errors = []
        case_errors.extend(_common_case_errors(case))
        if case.migration_review_required:
            case_errors.append('MIGRATION_REVIEW_REQUIRED')
        if case.status == 'PAID':
            case_errors.extend(_paid_errors(case, events, for_preflight=True))
            if case.external_reference_sha256:
                external_groups[case.external_reference_sha256].append(case)
        elif case.status == 'TAIL_SETTLED':
            case_errors.extend(_tail_settled_errors(case, events))
        elif case.status == 'RELEASED':
            case_errors.extend(_release_errors(case, events))
        elif case.status == 'FROZEN':
            case_errors.extend(_prepare_errors(case, events))
            if len(events) != 1:
                case_errors.append('FROZEN_EVENT_INVALID')
            case_errors.append('FROZEN')
        else:
            case_errors.append('FUNDS_STATE_UNKNOWN')
        audit_errors, event_facts = _audit_errors(store, case)
        case_errors.extend(audit_errors)
        case_errors = list(dict.fromkeys(case_errors))
        for code in case_errors:
            blockers.append(_blocker(code, case=case))
            blocked_accounts.add(case.account_id)
        if not case_errors:
            if case.status == 'PAID':
                valid_paid.add(str(case.pk))
            elif case.status == 'TAIL_SETTLED':
                valid_tail.add(str(case.pk))
            elif case.status == 'RELEASED':
                valid_released.add(str(case.pk))
        current = rows_by_account.get(case.account_id)
        if current and current['business_cycle'] == case.business_cycle:
            if case.status in SETTLED_STATUSES and (current.get('wallet_units') or 0) > 0:
                blockers.append(_blocker('PAID_WITH_NEW_BALANCE', case=case))
                blocked_accounts.add(case.account_id)
            if case.status == 'RELEASED' and (current.get('wallet_units') or 0) > 0:
                blockers.append(_blocker('RELEASED_WITH_BALANCE', case=case))
                blocked_accounts.add(case.account_id)
        case_facts.append({
            'case_id': str(case.pk), 'account_id': case.account_id,
            'business_cycle': case.business_cycle, 'status': case.status,
            'principal_units': case.principal_units, 'paid_fen': case.paid_fen,
            **({'coin_units_per_coin': case.coin_units_per_coin, 'tail_transaction_id': case.tail_transaction_id}
               if case.coin_units_per_coin != LEGACY_COIN_UNITS else {}),
            'migration_review_required': case.migration_review_required,
            'migration_review_reason': case.migration_review_reason,
            'external_reference_sha256': case.external_reference_sha256,
            'events': event_facts,
        })
    for group in external_groups.values():
        if len(group) > 1:
            for case in group:
                blockers.append(_blocker('DUPLICATE_EXTERNAL_REFERENCE', case=case))
                blocked_accounts.add(case.account_id)
                valid_paid.discard(str(case.pk))

    completed = zero_balance = 0
    for row in rows:
        account_id = row['account_id']
        if account_id in blocked_accounts:
            continue
        case_id = row.get('case_id')
        if row['status'] in SETTLED_STATUSES and (case_id in valid_paid or case_id in valid_tail):
            if row.get('wallet_units') == 0 and row.get('frozen_units') == 0:
                completed += 1
            continue
        legal_zero = bool(
            row.get('wallet_units') == 0 and row.get('frozen_units') == 0
            and row.get('principal_units') == 0 and row.get('gift_units') == 0
            and row.get('compensation_units') == 0 and row.get('points_hundredths') is not None
            and set(row.get('blocking_reasons') or []) == {'ZERO_BALANCE'}
            and (case_id is None or case_id in valid_released or case_id in valid_paid or case_id in valid_tail)
        )
        if legal_zero:
            completed += 1
            zero_balance += 1

    if any(code not in BUSINESS_BLOCKERS for row in blockers for code in [row['code']]):
        complete = False
    blockers.sort(key=lambda row: (
        row['code'], row['object_type'], row.get('object_id', ''),
        row.get('account_id') or 0, row.get('business_cycle') or 0,
    ))
    counts = {
        **status_counts, 'accounts': account_total, 'completed': completed,
        'zero_balance': zero_balance, 'paid': len(valid_paid), 'released': len(valid_released),
    }
    totals = None
    if complete:
        totals = {field: sum(convert_coin_units(row[field] or 0, row.get('coin_units_per_coin', LEGACY_COIN_UNITS), units)
                             for row in rows) for field in COIN_TOTAL_FIELDS}
        totals.update({field: sum(row[field] or 0 for row in rows) for field in ('points_hundredths', 'refund_fen')})
        totals['paid_fen'] = sum(case.paid_fen for case in cases if str(case.pk) in valid_paid)
    facts = {
        'version': 'E3_FUNDS_V1',
        'store': {'id': store.pk, 'slug': store.slug, 'database_alias': store.database_alias},
        'complete': complete, 'counts': counts, 'totals': totals,
        'accounts': facts_accounts, 'cases': case_facts, 'blockers': blockers,
        **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {}),
    }
    return {
        'status': 'UNKNOWN' if not complete else 'BLOCKED' if blockers else 'CLEAR',
        'complete': complete, 'counts': counts, 'totals': totals,
        'blockers': blockers, 'facts_sha256': _digest(facts),
        **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {}),
    }


def build_closure_funds_readiness(store):
    """Return only serializable funds facts; all database operations are reads."""
    try:
        with store_context(store), (read_wallet_book() if settings.WALLET_BOOK_WRITE_GATE_ENABLED else transaction.atomic()):
            return {'funds': _build_funds(store)}
    except (DatabaseError, InterfaceError):
        # Transport/storage failures are unavailable reads, not unknown zeroes.
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        return {'funds': _read_failure(store)}
