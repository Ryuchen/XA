"""Boss-account closure inventory and atomic principal-return state changes.

Wallet/source writes stay in the target store DB. New write paths use the same
wallet -> account lock order as boss retirement. Immutable ClosureReturnLot rows
own the original frozen shares; PointFundingLot.remaining remains available for
later original refunds and existing order payments.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone as datetime_timezone

from django.conf import settings
from django.db import DatabaseError, IntegrityError, InterfaceError
from django.utils import timezone

from club_accounts.models import ClubAccount
from engagement.models import MemberProfile, PointFundingLot, PointLedger
from engagement.recharge_pricing import lock_recharge_packages
from orders.financial_lock import lock_order_money
from stores.closure import ClosureError, read_platform_closure
from stores.context import current_store, store_context
from stores.db import transaction
from stores.models import Store
from stores.platform_permissions import platform_may

from .book_snapshot import read_wallet_book
from .book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused, admit_wallet_write
from .closure_return_sources import CASH_LOT_KINDS, verified_source_balances
from .models import (
    ClosureReturnCase, ClosureReturnEvent, ClosureReturnLot, ClosureReturnOutbox,
    Transaction, Wallet, get_platform_wallet,
)
from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, coin_cash_parts, convert_coin_units

MAX_UNITS = 2147483647
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}')
SHA256 = re.compile(r'[0-9a-f]{64}')
EXTERNAL_REFERENCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}')
BANK_ACCOUNT = re.compile(r'(?<![A-Za-z0-9])(?:\d[ -]?){12,19}(?![A-Za-z0-9])')
PRINCIPAL_RETURN_FEE = {'fee_fen': 0, 'fee_policy': 'SA02_PRINCIPAL_ZERO_V1'}
SETTLED_STATUSES = (ClosureReturnCase.Status.PAID, ClosureReturnCase.Status.TAIL_SETTLED)
COIN_TOTAL_FIELDS = ('wallet_units', 'principal_units', 'gift_units', 'compensation_units', 'frozen_units')
ROW_FIELDS = (
    'case_id', 'account_id', 'business_cycle', 'account_label', 'status',
    'wallet_units', 'principal_units', 'gift_units', 'compensation_units',
    'points_hundredths', 'frozen_units', 'refund_fen', 'paid_fen', 'version',
    'blocking_reasons', 'updated_at',
)


class ClosureReturnError(ValueError):
    def __init__(self, message, status=400, code='CLOSURE_RETURN_INVALID'):
        super().__init__(message)
        self.status, self.code = status, code


def _request_id(value):
    if not isinstance(value, str) or not REQUEST_ID.fullmatch(value.strip()):
        raise ClosureReturnError('client_request_id 无效')
    return value.strip()


def _integer(value, label, *, positive=False, maximum=MAX_UNITS):
    minimum = 1 if positive else 0
    if type(value) is not int or not minimum <= value <= maximum:
        raise ClosureReturnError(f'{label}无效')
    return value


def _fingerprint(store_id, actor_id, operation, values):
    raw = json.dumps({
        'store_id': store_id, 'actor_id': str(actor_id), 'operation': operation, 'values': values,
    }, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def mask_external_reference(value):
    if not isinstance(value, str):
        raise ClosureReturnError('线下外部编号无效')
    value = unicodedata.normalize('NFKC', value).strip()
    if not EXTERNAL_REFERENCE.fullmatch(value) or BANK_ACCOUNT.search(value):
        raise ClosureReturnError('外部编号须为安全引用，不得包含完整银行账号')
    if len(value) <= 4:
        return '*' * len(value)
    return value[:2] + '*' * min(12, len(value) - 4) + value[-2:]


def _proof(value):
    if not isinstance(value, str) or not SHA256.fullmatch(value.strip().lower()):
        raise ClosureReturnError('proof_sha256 必须为有效的 SHA256')
    return value.strip().lower()


def _points(account):
    profile = MemberProfile.objects.filter(account=account).only('points_balance').first()
    if profile is None:
        return None
    latest = PointLedger.objects.filter(account=account).order_by('-id').only('balance_after').first()
    if latest is None:
        return 0 if profile.points_balance == 0 else None
    return profile.points_balance if latest.balance_after == profile.points_balance else None


def _latest_case(account, *, lock=False):
    rows = ClosureReturnCase.objects.filter(account=account, business_cycle=account.business_cycle)
    if lock:
        rows = rows.select_for_update()
    return rows.order_by('-created_at', '-id').first()


def _updated_at(account, wallet, case=None):
    values = [account.updated_at, wallet.updated_at if wallet else None, case.updated_at if case else None]
    return max(value for value in values if value is not None)


def _unit_fields(units, tail=None):
    if units == LEGACY_COIN_UNITS:
        return {}
    return {'coin_units_per_coin': units, 'tail_hundredths': tail}


def _inventory(account, wallet, lots, points, *, zero_blocks=True):
    reasons = []
    complete = True
    values = {'PREPAID': None, 'GIFT': None, 'COMPENSATION': None}
    if wallet is None:
        reasons.append('WALLET_UNAVAILABLE')
        complete = False
    else:
        units = wallet.coin_units_per_coin
        values, source_complete, source_reasons = verified_source_balances(account, lots, units=units)
        reasons.extend(source_reasons)
        complete = complete and source_complete
        if (any(lot.coin_units_per_coin > units for lot in lots)
                or sum(convert_coin_units(lot.remaining, lot.coin_units_per_coin, units)
                       for lot in lots) != wallet.balance):
            values = {'PREPAID': None, 'GIFT': None, 'COMPENSATION': None}
            reasons.append('WALLET_LOT_MISMATCH')
            complete = False
    if points is None:
        reasons.append('POINTS_UNAVAILABLE')
        complete = False
    if zero_blocks and wallet is not None and wallet.balance == 0 and not lots and wallet.frozen_amount == 0:
        reasons.append('ZERO_BALANCE')
    return values, list(dict.fromkeys(reasons)), complete


def _live_row(account, wallet, lots, points, case=None):
    positive = [lot for lot in lots if lot.remaining > 0]
    values, reasons, complete = _inventory(account, wallet, positive, points)
    if wallet is not None and wallet.frozen_amount:
        reasons.append('EXISTING_FROZEN_BALANCE')
    principal = values['PREPAID']
    if not principal and (values['GIFT'] or values['COMPENSATION']):
        reasons.append('NON_PRINCIPAL_BALANCE')
    reasons = list(dict.fromkeys(reasons))
    ready = not reasons and bool(principal)
    units = wallet.coin_units_per_coin if wallet else LEGACY_COIN_UNITS
    refund_fen, tail = coin_cash_parts(principal, units) if ready else (None, None)
    return {
        'case_id': str(case.pk) if case else None, 'account_id': account.pk,
        'business_cycle': account.business_cycle, 'account_label': account.nickname or account.username,
        'status': 'READY_TO_PREPARE' if ready else 'REVIEW_REQUIRED',
        'wallet_units': wallet.balance if wallet else None, 'principal_units': principal,
        'gift_units': values['GIFT'], 'compensation_units': values['COMPENSATION'],
        'points_hundredths': points, 'frozen_units': wallet.frozen_amount if wallet else None,
        'refund_fen': refund_fen, **_unit_fields(units, tail),
        'paid_fen': 0,
        'version': case.version if case else 0, 'blocking_reasons': reasons,
        'updated_at': _updated_at(account, wallet, case).isoformat(),
    }, complete


def _case_row(case, account, wallet, points):
    lots = list(PointFundingLot.objects.filter(account=account, remaining__gt=0))
    values, blocking, _complete = _inventory(account, wallet, lots, points, zero_blocks=False)
    units = wallet.coin_units_per_coin if wallet else case.coin_units_per_coin
    settled = case.status in SETTLED_STATUSES
    return {
        'case_id': str(case.pk), 'account_id': account.pk, 'business_cycle': case.business_cycle,
        'account_label': account.nickname or account.username, 'status': case.status,
        'wallet_units': wallet.balance if wallet else None, 'principal_units': case.principal_in(units),
        'gift_units': values['GIFT'], 'compensation_units': values['COMPENSATION'], 'points_hundredths': points,
        'frozen_units': wallet.frozen_amount if wallet else None,
        'refund_fen': case.principal_refund_fen if settled or case.status == 'FROZEN' else None,
        'paid_fen': case.paid_fen if settled else 0,
        **_unit_fields(units, case.tail_hundredths if settled or case.status == 'FROZEN' else None),
        'version': case.version, 'blocking_reasons': blocking,
        'updated_at': case.updated_at.isoformat(),
    }


def _frozen_issues(case, account, wallet, lots):
    issues = ['MIGRATION_REVIEW_REQUIRED'] if case.migration_review_required else []
    snapshots = list(case.lots.order_by('source_lot_id'))
    by_id = {lot.pk: lot for lot in lots}
    if (wallet is None or wallet.coin_units_per_coin < case.coin_units_per_coin
            or wallet.frozen_amount < case.principal_in(wallet.coin_units_per_coin) or not snapshots
            or sum(row.principal_units for row in snapshots) != case.principal_units):
        issues.append('FROZEN_WALLET_MISMATCH')
    freeze = case.freeze_transaction
    if (freeze.wallet_id != (wallet.pk if wallet else None) or freeze.tx_type != 'CLOSURE_FREEZE'
            or freeze.coin_units_per_coin != case.coin_units_per_coin
            or freeze.status != 'SUCCESS' or freeze.amount != -case.principal_units
            or freeze.balance_after != freeze.balance_before - case.principal_units
            or freeze.reversal_of_id or freeze.reversals.exists()):
        issues.append('FROZEN_WALLET_MISMATCH')
    for snapshot in snapshots:
        lot = by_id.get(snapshot.source_lot_id)
        if (lot is None or lot.account_id != account.pk or lot.source_key != snapshot.source_key
                or lot.kind not in CASH_LOT_KINDS or lot.kind != snapshot.source_kind or snapshot.gift_units != 0
                or snapshot.principal_units != snapshot.remaining_units):
            issues.append('FROZEN_SOURCE_MISMATCH')
            break
    if not issues:
        # A fully frozen lot has no remaining balance but still needs valid source evidence.
        frozen_lots = [by_id[snapshot.source_lot_id] for snapshot in snapshots]
        _, _, source_reasons = verified_source_balances(
            account, frozen_lots, business_cycle=case.business_cycle, units=wallet.coin_units_per_coin,
        )
        issues.extend(source_reasons)
    return list(dict.fromkeys(issues))


def _frozen_row(case, account, wallet, lots, points):
    positive = [lot for lot in lots if lot.remaining > 0]
    values, current_reasons, current_complete = _inventory(
        account, wallet, positive, points, zero_blocks=False,
    )
    issues = _frozen_issues(case, account, wallet, lots)
    reasons = issues + current_reasons
    if values['PREPAID']:
        reasons.append('NEW_AVAILABLE_BALANCE')
    reasons = list(dict.fromkeys(reasons))
    serious = issues or current_reasons
    status = 'REVIEW_REQUIRED' if serious else 'FROZEN'
    principal = values['PREPAID']
    units = wallet.coin_units_per_coin if wallet else case.coin_units_per_coin
    frozen_principal = case.principal_in(units) if not issues else None
    return {
        'case_id': str(case.pk), 'account_id': account.pk, 'business_cycle': case.business_cycle,
        'account_label': account.nickname or account.username, 'status': status,
        'wallet_units': wallet.balance if wallet else None,
        'principal_units': frozen_principal + principal if principal is not None and frozen_principal is not None else None,
        'gift_units': values['GIFT'], 'compensation_units': values['COMPENSATION'],
        'points_hundredths': points, 'frozen_units': wallet.frozen_amount if wallet else None,
        'refund_fen': case.principal_refund_fen if status == 'FROZEN' else None,
        **_unit_fields(units, case.tail_hundredths if status == 'FROZEN' else None),
        'paid_fen': 0, 'version': case.version, 'blocking_reasons': reasons,
        'updated_at': _updated_at(account, wallet, case).isoformat(),
    }, bool(not issues and current_complete and points is not None)


def _account_projection(account, *, case=None, lock=False, wallet=None):
    if wallet is None:
        rows = Wallet.objects.filter(account=account)
        if lock:
            rows = rows.select_for_update()
        wallet = rows.first()
    lots_query = PointFundingLot.objects.filter(account=account).order_by('id')
    if lock:
        lots_query = lots_query.select_for_update()
    lots = list(lots_query)
    points = _points(account)
    case = case or _latest_case(account, lock=lock)
    if case is not None and case.status == ClosureReturnCase.Status.FROZEN:
        return _frozen_row(case, account, wallet, lots, points)
    current_activity = bool(wallet is not None and (
        wallet.balance or wallet.frozen_amount or any(lot.remaining > 0 for lot in lots)
    ))
    if case is not None and case.status in SETTLED_STATUSES and not current_activity:
        return _case_row(case, account, wallet, points), bool(wallet and points is not None)
    return _live_row(account, wallet, lots, points, case)


def closure_return_row(account, *, case=None, lock=False):
    return _account_projection(account, case=case, lock=lock)[0]


def closure_return_list(*, page=1, page_size=20):
    accounts = ClubAccount.objects.filter(account_type=ClubAccount.AccountType.BOSS).order_by('id')
    total = accounts.count()
    all_rows = []
    complete = True
    counts = {'READY_TO_PREPARE': 0, 'REVIEW_REQUIRED': 0, 'FROZEN': 0, 'PAID': 0, 'RELEASED': 0}
    # Store-wide summary deliberately includes accounts outside the visible page.
    for account in accounts:
        try:
            row, row_complete = _account_projection(account)
        except (DatabaseError, InterfaceError):
            raise
        except Exception:
            row = {
                'case_id': None, 'account_id': account.pk, 'business_cycle': account.business_cycle,
                'account_label': account.nickname or account.username, 'status': 'REVIEW_REQUIRED',
                'wallet_units': None, 'principal_units': None, 'gift_units': None,
                'compensation_units': None, 'points_hundredths': None, 'frozen_units': None,
                'refund_fen': None, 'paid_fen': None, 'version': 0,
                'blocking_reasons': ['READ_INCOMPLETE'], 'updated_at': account.updated_at.isoformat(),
            }
            row_complete = False
        complete = complete and row_complete
        counts[row['status']] = counts.get(row['status'], 0) + 1
        all_rows.append(row)
    totals = None
    units = max((row.get('coin_units_per_coin', LEGACY_COIN_UNITS) for row in all_rows), default=LEGACY_COIN_UNITS)
    if complete:
        totals = {field: sum(convert_coin_units(row[field] or 0, row.get('coin_units_per_coin', LEGACY_COIN_UNITS), units)
                             for row in all_rows) for field in COIN_TOTAL_FIELDS}
        totals.update({field: sum(row[field] or 0 for row in all_rows)
                       for field in ('points_hundredths', 'refund_fen', 'paid_fen')})
    rows = all_rows[(page - 1) * page_size:page * page_size]
    return {
        'list': rows, 'total': total, 'page': page, 'page_size': page_size,
        'has_more': page * page_size < total,
        'summary': {'complete': complete, 'counts': counts, 'totals': totals,
                    **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {})},
    }


def _historical_row(case):
    kind = {
        'FROZEN': 'PREPARED', 'PAID': 'PAYMENT_RECORDED', 'TAIL_SETTLED': 'TAIL_SETTLED', 'RELEASED': 'RELEASED',
    }.get(case.status)
    event = case.events.filter(kind=kind).first() if kind else None
    if event is None or not isinstance(event.response, dict):
        raise ClosureReturnError('原周期返还回执待核对', 409, 'CLOSURE_RETURN_HISTORY_INVALID')
    row = {key: event.response.get(key) for key in ROW_FIELDS}
    for key in ('coin_units_per_coin', 'tail_hundredths'):
        if key in event.response:
            row[key] = event.response[key]
    if kind in ('PAYMENT_RECORDED', 'TAIL_SETTLED'):
        row.update(_payment_fee(event))
    return row


def _payment_fee(event):
    detail, receipt = event.detail, event.response
    if not isinstance(detail, dict) or not isinstance(receipt, dict):
        raise ClosureReturnError('返还手续费凭证待核对', 409, 'CLOSURE_RETURN_HISTORY_INVALID')
    if not any(key in detail or key in receipt for key in PRINCIPAL_RETURN_FEE):
        return {key: None for key in PRINCIPAL_RETURN_FEE}
    for source in (detail, receipt):
        for key, expected in PRINCIPAL_RETURN_FEE.items():
            if type(source.get(key)) is not type(expected) or source[key] != expected:
                raise ClosureReturnError('返还手续费凭证待核对', 409, 'CLOSURE_RETURN_HISTORY_INVALID')
    return PRINCIPAL_RETURN_FEE


def closure_return_detail(case_id):
    case = ClosureReturnCase.objects.select_related('account').filter(pk=case_id).first()
    if case is None:
        raise ClosureReturnError('返还单不存在', 404, 'CLOSURE_RETURN_NOT_FOUND')
    account = ClubAccount.objects.filter(pk=case.account_id, account_type='BOSS').first()
    if account is None:
        raise ClosureReturnError('返还账号不存在或类型已变化', 409, 'CLOSURE_RETURN_ACCOUNT_REVIEW')
    if (account.business_cycle != case.business_cycle
            or case.status in (*SETTLED_STATUSES, ClosureReturnCase.Status.RELEASED)):
        row = _historical_row(case)
    else:
        row = closure_return_row(account, case=case)
    events = list(case.events.order_by('created_at', 'id'))
    if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        if not events:
            raise ClosureReturnError('原返还事件待核对', 409, 'CLOSURE_RETURN_HISTORY_INVALID')
        for event in events:
            _verify_return_event(event, require_recorded_audit=True)
    return {**row, 'channel_status': 'NOT_REQUESTED', 'events': [{
        'event_id': str(event.pk), 'kind': event.kind,
        'client_request_id': event.client_request_id, 'platform_actor_id': str(event.platform_actor_id),
        'from_status': event.from_status, 'to_status': event.to_status,
        'detail': event.detail, 'created_at': event.created_at.isoformat(),
    } for event in events]}


def _revalidate_control(actor, store):
    current = Store.objects.filter(pk=store.pk, slug=store.slug, database_alias=store.database_alias).first()
    if current is None:
        raise ClosureReturnError('门店身份已变化', 409, 'STORE_IDENTITY_CONFLICT')
    if not platform_may(actor, 'closure:manage', store_slug=current.slug):
        raise ClosureReturnError('缺少该门店的闭店管理权限', 403, 'PLATFORM_FORBIDDEN')
    try:
        status = read_platform_closure(current)['status']
    except ClosureError as exc:
        raise ClosureReturnError(str(exc), exc.status, exc.code) from exc
    if status != 'SETTLEMENT_PENDING':
        raise ClosureReturnError('门店尚未进入待结清状态', 409, 'CLOSURE_NOT_SETTLEMENT_PENDING')


def _lock_wallet_account(account_id, cycle, *, wallet_id=None):
    rows = Wallet.objects.select_for_update().filter(account_id=account_id)
    if wallet_id is not None:
        rows = rows.filter(pk=wallet_id)
    wallet = rows.first()
    if wallet is None:
        raise ClosureReturnError('老板钱包不存在或归属不一致', 409, 'CLOSURE_RETURN_WALLET_REVIEW')
    account = ClubAccount.objects.select_for_update().filter(
        pk=account_id, account_type=ClubAccount.AccountType.BOSS,
    ).first()
    if account is None:
        raise ClosureReturnError('老板账号不存在', 404, 'CLOSURE_RETURN_ACCOUNT_NOT_FOUND')
    if type(cycle) is not int or cycle <= 0 or account.business_cycle != cycle:
        raise ClosureReturnError('老板账号业务周期已变化，请重新清点', 409, 'CLOSURE_RETURN_CYCLE_CONFLICT')
    return wallet, account


def _prior(request_id, fingerprint, kind, *, actor, case_id=None, account_id=None, lock=False):
    events = ClosureReturnEvent.objects.select_related('case')
    if lock:
        events = events.select_for_update()
    prior = events.filter(client_request_id=request_id).first()
    if prior is None:
        return None
    if (prior.kind != kind or prior.platform_actor_id != actor.pk
            or case_id is not None and str(prior.case_id) != str(case_id)
            or account_id is not None and prior.case.account_id != account_id):
        raise ClosureReturnError('请求编号已用于其他返还内容', 409, 'REQUEST_ID_CONFLICT')
    if not SHA256.fullmatch(prior.request_fingerprint or ''):
        raise ClosureReturnError('原返还指纹待核对，请保留原请求编号', 503, 'CLOSURE_RETURN_HISTORY_INVALID')
    if not hmac.compare_digest(prior.request_fingerprint, fingerprint):
        raise ClosureReturnError('请求编号已用于其他返还内容', 409, 'REQUEST_ID_CONFLICT')
    if not isinstance(prior.response, dict):
        raise ClosureReturnError('原返还回执待核对，请保留原请求编号', 503, 'CLOSURE_RETURN_HISTORY_INVALID')
    if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        _verify_return_event(prior, status=503)
    if kind in ('PAYMENT_RECORDED', 'TAIL_SETTLED'):
        _payment_fee(prior)
    return {**prior.response, 'replayed': True}, False, prior.pk


def _verify_return_event(event, *, status=409, require_recorded_audit=False):
    from .closure_settlement_readiness import closure_return_event_verified

    if not closure_return_event_verified(event):
        # A later refund observation blocks the current funds, while a delivered freeze receipt can still be read.
        if not closure_return_event_verified(event, allow_later_refund_observation=True):
            raise ClosureReturnError('原返还流水或回执待核对，请保留原请求编号', status, 'CLOSURE_RETURN_HISTORY_INVALID')
        require_recorded_audit = True
    if require_recorded_audit:
        from .closure_return_audit import already_recorded

        try:
            recorded = already_recorded(current_store(), event.pk)
        except ValueError as exc:
            raise ClosureReturnError('原返还审计待核对，请保留原请求编号', 503,
                                     'CLOSURE_RETURN_AUDIT_REVIEW') from exc
        if not recorded:
            raise ClosureReturnError('返还金额已登记，平台审计待补，请保留原请求编号', 503,
                                     'CLOSURE_RETURN_AUDIT_UNAVAILABLE')


def _read_prior(request_id, fingerprint, kind, *, actor, **scope):
    try:
        with read_wallet_book():
            return _prior(request_id, fingerprint, kind, actor=actor, **scope)
    except ClosureReturnError:
        raise
    except (ValueError, DatabaseError, InterfaceError) as exc:
        raise ClosureReturnError('返还原请求暂不可核对，请按原号重试', 503,
                                 'CLOSURE_RETURN_READ_UNAVAILABLE') from exc


@contextmanager
def _return_mutation(actor, store, request_id, fingerprint, kind, **scope):
    with store_context(store):
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            _revalidate_control(actor, store)
            prior = _read_prior(request_id, fingerprint, kind, actor=actor, **scope)
            if prior:
                _revalidate_control(actor, store)
                yield prior
                return
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused as exc:
                pending = exc
            except WalletBookGateUnavailable as exc:
                raise ClosureReturnError(str(exc.detail), exc.status_code, exc.default_code) from exc
            else:
                if not ClosureReturnEvent.objects.filter(client_request_id=request_id).exists():
                    # Payment and refund evidence may change without taking the wallet lock.
                    lock_recharge_packages()
                _revalidate_control(actor, store)
                yield _prior(request_id, fingerprint, kind, actor=actor, lock=True, **scope)
                return
        # A preceding writer may have committed while this request waited.
        _revalidate_control(actor, store)
        prior = _read_prior(request_id, fingerprint, kind, actor=actor, **scope)
        if prior is None:
            raise ClosureReturnError(str(pending.detail), pending.status_code, pending.default_code)
        _revalidate_control(actor, store)
        yield prior


def _event(case, kind, request_id, fingerprint, actor, from_status, to_status, detail, response):
    event = ClosureReturnEvent.objects.create(
        case=case, kind=kind, client_request_id=request_id, request_fingerprint=fingerprint,
        platform_actor_id=actor.pk, from_status=from_status, to_status=to_status,
        detail=detail, response=response,
    )
    ClosureReturnOutbox.objects.create(event=event)
    return event


def prepare_return(actor, store, data):
    fields = {
        'account_id', 'business_cycle', 'expected_wallet_units', 'expected_principal_units', 'client_request_id',
    }
    if not isinstance(data, dict) or set(data) not in (fields, fields | {'coin_units_per_coin'}):
        raise ClosureReturnError('请严格填写账号、周期、预期钱包、预期本金和请求编号')
    units = data.get('coin_units_per_coin', LEGACY_COIN_UNITS)
    if type(units) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise ClosureReturnError('店币单位无效')
    account_id = _integer(data['account_id'], 'account_id', positive=True)
    cycle = _integer(data['business_cycle'], 'business_cycle', positive=True)
    expected_wallet = _integer(data['expected_wallet_units'], 'expected_wallet_units', maximum=coin_amount_limit(units))
    expected_principal = _integer(data['expected_principal_units'], 'expected_principal_units', maximum=coin_amount_limit(units))
    request_id = _request_id(data['client_request_id'])
    values = {
        'account_id': account_id, 'business_cycle': cycle,
        'expected_wallet_units': expected_wallet, 'expected_principal_units': expected_principal,
    }
    if 'coin_units_per_coin' in data:
        values['coin_units_per_coin'] = units
    fingerprint = _fingerprint(store.pk, actor.pk, 'PREPARED', values)
    try:
        with _return_mutation(actor, store, request_id, fingerprint, 'PREPARED', account_id=account_id) as replay:
            if replay:
                return replay
            wallet, account = _lock_wallet_account(account_id, cycle)
            if wallet.coin_units_per_coin != units:
                raise ClosureReturnError('店币单位已变化，请重新清点', 409, 'CLOSURE_RETURN_EXPECTATION_CONFLICT')
            active = ClosureReturnCase.objects.select_for_update().filter(
                account=account, business_cycle=cycle, active_key='ACTIVE',
            ).first()
            if active is not None:
                raise ClosureReturnError('该账号周期已有冻结中的返还单', 409, 'CLOSURE_RETURN_CASE_CONFLICT')
            row, complete = _account_projection(account, lock=True, wallet=wallet)
            if not complete or row['status'] != 'READY_TO_PREPARE':
                raise ClosureReturnError('账户现金来源不完整或暂无可退本金', 409,
                                         'CLOSURE_RETURN_REVIEW_REQUIRED')
            if row['wallet_units'] != expected_wallet or row['principal_units'] != expected_principal:
                raise ClosureReturnError('钱包或本金已变化，请重新清点', 409, 'CLOSURE_RETURN_EXPECTATION_CONFLICT')
            if expected_principal <= 0:
                raise ClosureReturnError('零本金无需建立返还冻结单', 409, 'CLOSURE_RETURN_EMPTY')
            lots = list(PointFundingLot.objects.select_for_update().filter(
                account=account, remaining__gt=0,
            ).order_by('id'))
            source_parts = []
            for lot in lots:
                if lot.kind not in CASH_LOT_KINDS:
                    continue
                gift = lot.gift_remaining or 0
                principal = lot.remaining - gift
                if principal:
                    source_parts.append((lot, convert_coin_units(principal, lot.coin_units_per_coin, units), gift))
            if sum(principal for _, principal, _ in source_parts) != expected_principal:
                raise ClosureReturnError('可退本金批次已变化，请重新清点', 409, 'CLOSURE_RETURN_LOT_MISMATCH')
            if wallet.frozen_amount + expected_principal > coin_amount_limit(units):
                raise ClosureReturnError('冻结金额超出账本上限', 409, 'CLOSURE_RETURN_LIMIT_EXCEEDED')
            _revalidate_control(actor, store)
            balance_before, frozen_before = wallet.balance, wallet.frozen_amount
            freeze = Transaction.objects.create(
                wallet=wallet, tx_type=Transaction.TxType.CLOSURE_FREEZE, amount=-expected_principal,
                coin_units_per_coin=units,
                balance_before=balance_before, balance_after=balance_before - expected_principal,
                status=Transaction.Status.SUCCESS, remark='闭店老板本金返还冻结',
            )
            case = ClosureReturnCase.objects.create(
                account=account, business_cycle=cycle, wallet=wallet, status='FROZEN', active_key='ACTIVE',
                principal_units=expected_principal, coin_units_per_coin=units,
                version=1, freeze_transaction=freeze, prepared_by=actor.pk,
            )
            snapshots = []
            for lot, principal, _ in source_parts:
                snapshots.append(ClosureReturnLot(
                    case=case, source_lot=lot, source_key=lot.source_key, source_kind=lot.kind,
                    remaining_units=principal, principal_units=principal, gift_units=0,
                ))
            ClosureReturnLot.objects.bulk_create(snapshots)
            for lot, _principal, gift in source_parts:
                changed = PointFundingLot.objects.filter(pk=lot.pk, remaining=lot.remaining,
                    gift_remaining=lot.gift_remaining).update(remaining=gift)
                if changed != 1:
                    raise ClosureReturnError('本金批次发生并发变化', 409, 'CLOSURE_RETURN_LOT_MISMATCH')
            changed = Wallet.objects.filter(pk=wallet.pk, balance=balance_before, frozen_amount=frozen_before).update(
                balance=balance_before - expected_principal,
                frozen_amount=frozen_before + expected_principal, updated_at=timezone.now(),
            )
            if changed != 1:
                raise ClosureReturnError('钱包发生并发变化，请按原请求核对', 409, 'CLOSURE_RETURN_WALLET_CONFLICT')
            wallet.refresh_from_db()
            row = closure_return_row(account, case=case)
            response = {
                **row, 'replayed': False, 'wallet_balance': wallet.balance,
                'wallet_frozen_units': wallet.frozen_amount,
            }
            event = _event(case, 'PREPARED', request_id, fingerprint, actor, 'READY_TO_PREPARE', 'FROZEN', {
                'account_id': account.pk, 'business_cycle': cycle, 'principal_units': expected_principal,
                **_unit_fields(units, case.tail_hundredths),
                'refund_fen': case.principal_refund_fen, 'wallet_before': balance_before,
                'wallet_after': wallet.balance, 'frozen_before': frozen_before,
                'frozen_after': wallet.frozen_amount, 'lot_ids': [lot.source_lot_id for lot in snapshots],
                'freeze_transaction_id': freeze.pk,
                'source_parts': [
                    {'lot_id': lot.pk, 'remaining_before': convert_coin_units(lot.remaining, lot.coin_units_per_coin, units),
                     'gift_before': convert_coin_units(gift, lot.coin_units_per_coin, units),
                     'principal_frozen': principal}
                    for lot, principal, gift in source_parts
                ],
            }, response)
            return response, True, event.pk
    except IntegrityError as exc:
        raise ClosureReturnError('返还单或请求编号发生竞争，请用原请求编号核对', 409,
                                 'CLOSURE_RETURN_CONCURRENCY_CONFLICT') from exc


def _locked_case(case_id):
    initial = ClosureReturnCase.objects.filter(pk=case_id).only(
        'account_id', 'business_cycle', 'wallet_id',
    ).first()
    if initial is None:
        raise ClosureReturnError('返还单不存在', 404, 'CLOSURE_RETURN_NOT_FOUND')
    wallet, account = _lock_wallet_account(
        initial.account_id, initial.business_cycle, wallet_id=initial.wallet_id,
    )
    case = ClosureReturnCase.objects.select_for_update().select_related('freeze_transaction').filter(
        pk=case_id, account=account, business_cycle=initial.business_cycle, wallet=wallet,
    ).first()
    if case is None:
        raise ClosureReturnError('返还单账号或周期不一致', 409, 'CLOSURE_RETURN_HISTORY_INVALID')
    if case.migration_review_required:
        raise ClosureReturnError('旧返还单迁移证据待人工核对，禁止实付或解除', 409, 'MIGRATION_REVIEW_REQUIRED')
    return case, account, wallet


def _validate_frozen_sources(case, account, wallet):
    if (wallet.coin_units_per_coin < case.coin_units_per_coin
            or wallet.frozen_amount < case.principal_in(wallet.coin_units_per_coin)):
        raise ClosureReturnError('原钱包冻结金额待核对', 409, 'CLOSURE_RETURN_WALLET_REVIEW')
    freeze = Transaction.objects.select_for_update().filter(pk=case.freeze_transaction_id, wallet=wallet).first()
    if (freeze is None or freeze.tx_type != 'CLOSURE_FREEZE' or freeze.status != 'SUCCESS'
            or freeze.coin_units_per_coin != case.coin_units_per_coin
            or freeze.amount != -case.principal_units
            or freeze.balance_after != freeze.balance_before - case.principal_units
            or freeze.reversal_of_id or freeze.reversals.exists()):
        raise ClosureReturnError('原冻结流水待核对', 409, 'CLOSURE_RETURN_FREEZE_REVIEW')
    snapshots = list(case.lots.order_by('source_lot_id'))
    ids = [row.source_lot_id for row in snapshots]
    lots = list(PointFundingLot.objects.select_for_update().filter(account=account, pk__in=ids).order_by('id'))
    if len(lots) != len(snapshots) or not snapshots or sum(row.principal_units for row in snapshots) != case.principal_units:
        raise ClosureReturnError('原本金冻结份额不完整', 409, 'CLOSURE_RETURN_LOT_MISMATCH')
    by_id = {lot.pk: lot for lot in lots}
    for snapshot in snapshots:
        lot = by_id.get(snapshot.source_lot_id)
        if (lot is None or lot.source_key != snapshot.source_key
                or lot.kind not in CASH_LOT_KINDS or lot.kind != snapshot.source_kind
                or snapshot.gift_units != 0 or snapshot.principal_units != snapshot.remaining_units):
            raise ClosureReturnError('原本金批次身份已变化，冻结保持不变', 409, 'CLOSURE_RETURN_LOT_MISMATCH')
    _values, provable, reasons = verified_source_balances(account, lots, units=wallet.coin_units_per_coin)
    if not provable or reasons:
        raise ClosureReturnError('原充值凭证或本金上限待核对', 409, 'CLOSURE_RETURN_LOT_MISMATCH')
    return snapshots, by_id


def record_payment(actor, store, case_id, data):
    if not isinstance(data, dict) or set(data) != {
        'amount_fen', 'external_reference', 'proof_sha256', 'occurred_at', 'client_request_id',
    }:
        raise ClosureReturnError('请严格填写实付金额、外部编号、凭证摘要、发生时间和请求编号')
    amount = _integer(data['amount_fen'], 'amount_fen', positive=True)
    masked = mask_external_reference(data['external_reference'])
    normalized_reference = unicodedata.normalize('NFKC', data['external_reference']).strip()
    reference_digest = hashlib.sha256(normalized_reference.casefold().encode('utf-8')).hexdigest()
    proof = _proof(data['proof_sha256'])
    occurred_at = data['occurred_at']
    if not isinstance(occurred_at, datetime) or timezone.is_naive(occurred_at):
        raise ClosureReturnError('occurred_at 必须包含时区')
    occurred_at = occurred_at.astimezone(datetime_timezone.utc)
    request_id = _request_id(data['client_request_id'])
    values = {
        'case_id': str(case_id), 'amount_fen': amount, 'external_reference': normalized_reference,
        'proof_sha256': proof, 'occurred_at': occurred_at.isoformat(),
    }
    return _settle_return(actor, store, case_id, request_id, values, payment={
        'paid_fen': amount, 'proof_sha256': proof, 'external_reference_masked': masked,
        'external_reference_sha256': reference_digest, 'offline_occurred_at': occurred_at,
    })


def settle_tail(actor, store, case_id, data):
    if not isinstance(data, dict) or set(data) != {'client_request_id'}:
        raise ClosureReturnError('零实付结清只接受原请求编号')
    request_id = _request_id(data['client_request_id'])
    return _settle_return(actor, store, case_id, request_id, {'case_id': str(case_id)}, payment=None)


def _credit_tail(case):
    amount = case.tail_hundredths
    if not amount:
        return None
    shop = get_platform_wallet(for_update=True)
    if (shop.pk == case.wallet_id or shop.coin_units_per_coin != COIN_HUNDREDTHS
            or shop.balance + amount > coin_amount_limit(COIN_HUNDREDTHS)):
        raise ClosureReturnError('门店钱包单位或余额待核对，原本金保持冻结', 409, 'CLOSURE_RETURN_TAIL_WALLET_REVIEW')
    before = shop.balance
    shop.balance += amount
    shop.save(update_fields=['balance', 'updated_at'])
    return Transaction.objects.create(
        wallet=shop, tx_type=Transaction.TxType.CLOSURE_TAIL, coin_units_per_coin=COIN_HUNDREDTHS,
        amount=amount, balance_before=before, balance_after=shop.balance,
        status=Transaction.Status.SUCCESS, remark=f'闭店本金不足人民币一分尾额归店：{case.pk}',
        external_tx_id=str(case.pk),
    )


def _settle_return(actor, store, case_id, request_id, values, *, payment):
    kind = 'PAYMENT_RECORDED' if payment else 'TAIL_SETTLED'
    target = ClosureReturnCase.Status.PAID if payment else ClosureReturnCase.Status.TAIL_SETTLED
    amount = payment['paid_fen'] if payment else 0
    fingerprint = _fingerprint(store.pk, actor.pk, kind, values)
    try:
        with _return_mutation(actor, store, request_id, fingerprint, kind, case_id=case_id) as replay:
            if replay:
                return replay
            if payment:
                lock_order_money()
            case, account, wallet = _locked_case(case_id)
            if case.status != ClosureReturnCase.Status.FROZEN:
                raise ClosureReturnError('仅冻结中的返还单可以结清', 409, 'CLOSURE_RETURN_STATE_CONFLICT')
            if amount != case.principal_refund_fen:
                raise ClosureReturnError('实付须等于应返人民币分数', 409, 'CLOSURE_RETURN_AMOUNT_CONFLICT')
            if payment and ClosureReturnCase.objects.select_for_update().filter(
                    status='PAID', external_reference_sha256=payment['external_reference_sha256']).exists():
                raise ClosureReturnError('此线下实付编号已用于本店另一返还单', 409,
                                         'CLOSURE_RETURN_REFERENCE_CONFLICT')
            _validate_frozen_sources(case, account, wallet)
            _revalidate_control(actor, store)
            units = wallet.coin_units_per_coin
            frozen_before = wallet.frozen_amount
            frozen_after = frozen_before - case.principal_in(units)
            changed = Wallet.objects.filter(pk=wallet.pk, balance=wallet.balance, frozen_amount=frozen_before,
                                            coin_units_per_coin=units).update(
                frozen_amount=frozen_after, updated_at=timezone.now(),
            )
            if changed != 1:
                raise ClosureReturnError('钱包发生并发变化', 409, 'CLOSURE_RETURN_WALLET_CONFLICT')
            wallet.refresh_from_db()
            tail = _credit_tail(case)
            now = timezone.now()
            changes = {
                'status': target, 'active_key': None, 'paid_fen': amount, 'tail_transaction': tail,
                'version': case.version + 1, 'updated_at': now,
            }
            detail = {
                'amount_fen': amount, **PRINCIPAL_RETURN_FEE, 'frozen_before': frozen_before,
                'frozen_after': wallet.frozen_amount, 'wallet_balance_at_settlement': wallet.balance,
                'channel_status': 'NOT_REQUESTED',
            }
            if units != LEGACY_COIN_UNITS:
                detail.update(coin_units_per_coin=units, tail_hundredths=case.tail_hundredths,
                              tail_transaction_id=tail.pk if tail else None)
            if payment:
                posting = Transaction.objects.create(
                    wallet=wallet, tx_type=Transaction.TxType.CLOSURE_PAYMENT, amount=0,
                    coin_units_per_coin=units, balance_before=wallet.balance, balance_after=wallet.balance,
                    status=Transaction.Status.SUCCESS, remark=f'闭店本金线下实付登记，扣减原冻结：{case.pk}',
                    external_tx_id=payment['external_reference_sha256'],
                )
                proof_ref = f'closure-proof:{case.pk}'
                changes.update(payment, proof_ref=proof_ref, payment_transaction=posting, paid_by=actor.pk, paid_at=now)
                detail.update(
                    external_reference_masked=payment['external_reference_masked'],
                    external_reference_sha256=payment['external_reference_sha256'],
                    proof_sha256=payment['proof_sha256'], proof_ref=proof_ref,
                    occurred_at=payment['offline_occurred_at'].isoformat(), payment_transaction_id=posting.pk,
                )
            changed = ClosureReturnCase.objects.filter(pk=case.pk, status='FROZEN', version=case.version).update(**changes)
            if changed != 1:
                raise ClosureReturnError('结清与解除发生竞争，请核对原事件', 409, 'CLOSURE_RETURN_STATE_CONFLICT')
            case.refresh_from_db()
            row = _case_row(case, account, wallet, _points(account))
            response = {
                **row, **PRINCIPAL_RETURN_FEE, 'channel_status': 'NOT_REQUESTED', 'replayed': False,
                'wallet_balance': wallet.balance, 'wallet_frozen_units': wallet.frozen_amount,
            }
            event = _event(case, kind, request_id, fingerprint, actor, 'FROZEN', target, detail, response)
            return response, True, event.pk
    except IntegrityError as exc:
        raise ClosureReturnError('结清发生竞争，请用原请求编号核对', 409,
                                 'CLOSURE_RETURN_CONCURRENCY_CONFLICT') from exc


def release_return(actor, store, case_id, data):
    if not isinstance(data, dict) or set(data) != {'reason', 'client_request_id'}:
        raise ClosureReturnError('请严格填写解除原因和请求编号')
    reason = data['reason']
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
        raise ClosureReturnError('请填写 500 字以内的解除原因')
    reason = reason.strip()
    request_id = _request_id(data['client_request_id'])
    fingerprint = _fingerprint(store.pk, actor.pk, 'RELEASED', {'case_id': str(case_id), 'reason': reason})
    try:
        with _return_mutation(actor, store, request_id, fingerprint, 'RELEASED', case_id=case_id) as replay:
            if replay:
                return replay
            case, account, wallet = _locked_case(case_id)
            if case.status != ClosureReturnCase.Status.FROZEN:
                raise ClosureReturnError('已实付或非冻结返还单不可解除', 409, 'CLOSURE_RETURN_STATE_CONFLICT')
            snapshots, lots = _validate_frozen_sources(case, account, wallet)
            units = wallet.coin_units_per_coin
            principal = case.principal_in(units)
            if wallet.balance + principal > coin_amount_limit(units):
                raise ClosureReturnError('解除后钱包金额超出账本上限', 409, 'CLOSURE_RETURN_LIMIT_EXCEEDED')
            _revalidate_control(actor, store)
            balance_before, frozen_before = wallet.balance, wallet.frozen_amount
            for snapshot in snapshots:
                lot = lots[snapshot.source_lot_id]
                try:
                    restored = convert_coin_units(snapshot.principal_units, case.coin_units_per_coin, lot.coin_units_per_coin)
                except ValueError as exc:
                    raise ClosureReturnError('原批次单位待核对', 409, 'CLOSURE_RETURN_LOT_MISMATCH') from exc
                if lot.remaining + restored > coin_amount_limit(lot.coin_units_per_coin):
                    raise ClosureReturnError('解除后批次金额超出账本上限', 409, 'CLOSURE_RETURN_LIMIT_EXCEEDED')
                changed = PointFundingLot.objects.filter(pk=lot.pk, remaining=lot.remaining).update(
                    remaining=lot.remaining + restored,
                )
                if changed != 1:
                    raise ClosureReturnError('原批次发生并发变化', 409, 'CLOSURE_RETURN_LOT_MISMATCH')
            changed = Wallet.objects.filter(pk=wallet.pk, balance=balance_before, frozen_amount=frozen_before).update(
                balance=balance_before + principal,
                frozen_amount=frozen_before - principal, updated_at=timezone.now(),
            )
            if changed != 1:
                raise ClosureReturnError('钱包发生并发变化', 409, 'CLOSURE_RETURN_WALLET_CONFLICT')
            wallet.refresh_from_db()
            release = Transaction.objects.create(
                wallet=wallet, tx_type=Transaction.TxType.CLOSURE_RELEASE, amount=principal, coin_units_per_coin=units,
                balance_before=balance_before, balance_after=wallet.balance,
                status=Transaction.Status.SUCCESS, reversal_of=case.freeze_transaction,
                remark=f'闭店本金未实付解除：{case.pk}',
            )
            now = timezone.now()
            changed = ClosureReturnCase.objects.filter(pk=case.pk, status='FROZEN', version=case.version).update(
                status='RELEASED', active_key=None, release_transaction=release, released_by=actor.pk,
                released_at=now, release_reason=reason, version=case.version + 1, updated_at=now,
            )
            if changed != 1:
                raise ClosureReturnError('实付与解除发生竞争，请核对原事件', 409, 'CLOSURE_RETURN_STATE_CONFLICT')
            case.refresh_from_db()
            row = _case_row(case, account, wallet, _points(account))
            response = {
                **row, 'replayed': False, 'wallet_balance': wallet.balance,
                'wallet_frozen_units': wallet.frozen_amount,
            }
            event = _event(case, 'RELEASED', request_id, fingerprint, actor, 'FROZEN', 'RELEASED', {
                'reason': reason, 'principal_units': principal,
                **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {}),
                'wallet_before': balance_before, 'wallet_after': wallet.balance,
                'frozen_before': frozen_before, 'frozen_after': wallet.frozen_amount,
                'release_transaction_id': release.pk, 'original_freeze_transaction_id': case.freeze_transaction_id,
            }, response)
            return response, True, event.pk
    except IntegrityError as exc:
        raise ClosureReturnError('解除发生竞争，请用原请求编号核对', 409,
                                 'CLOSURE_RETURN_CONCURRENCY_CONFLICT') from exc
