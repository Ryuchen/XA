"""One store's H5 contract, offline payment verification, and time-based entitlement."""

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import timezone as utc_timezone

from django.db import DatabaseError, InterfaceError, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.utils.connection import ConnectionDoesNotExist
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException

from .context import store_context
from .guarantee import MAX_FEN, GuaranteeError, _evidence
from .models import (
    PlatformAuditEvent, Store, StoreH5Authorization, StoreH5Contract, StoreH5ContractRequest, StoreH5PaymentReceipt,
)
from .platform_accounts import _locked_actor


class H5ContractError(APIException):
    def __init__(self, detail, status=400, code='H5_CONTRACT_INVALID'):
        self.status_code = status
        self.default_code = code
        super().__init__(detail)


class H5EntitlementUnavailable(APIException):
    status_code = 503
    default_code = 'H5_ENTITLEMENT_UNAVAILABLE'
    default_detail = '暂时无法核对本店 H5 下单授权'


def _request_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}', value):
        raise H5ContractError('请提供有效的请求编号')
    return value


def _require_fields(data, fields):
    if not isinstance(data, Mapping) or set(data) != fields | {'client_request_id'}:
        raise H5ContractError('请填写该动作所需的完整信息')
    return _request_id(data['client_request_id'])


def _fen(value):
    if type(value) is not int or not 0 < value <= MAX_FEN:
        raise H5ContractError('金额须为大于零的整数人民币分')
    return value


def _instant(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            parsed = parse_datetime(value)
            if parsed is not None and timezone.is_aware(parsed):
                normalized = parsed.astimezone(utc_timezone.utc)
                if normalized.year >= 1000:
                    return normalized
        except (OverflowError, ValueError):
            pass
    raise H5ContractError('请提供带时区的有效时间')


def _proof(data):
    try:
        digest, ref = _evidence((data['evidence_sha256'], data['evidence_ref']))
    except GuaranteeError as exc:
        raise H5ContractError(str(exc)) from exc
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,47}:[A-Za-z0-9][A-Za-z0-9._:/-]*', ref):
        raise H5ContractError('凭证引用须包含出票方和原收款凭证编号')
    return digest, ref


def _fingerprint(action, terms):
    body = json.dumps([action, terms], sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


def platform_store(store_slug, *, lock=False):
    stores = Store.objects.select_for_update() if lock else Store.objects.all()
    store = stores.filter(slug=store_slug).first()
    if store is None or store.slug != store_slug:
        raise H5ContractError('门店不存在', 404, 'STORE_NOT_FOUND')
    return store


def _locked_contract(store, contract_id):
    contract = StoreH5Contract.objects.select_for_update().filter(store=store, pk=contract_id).first()
    if contract is None:
        raise H5ContractError('本店合同不存在', 404, 'H5_CONTRACT_NOT_FOUND')
    return contract


def _audit(actor, store, action, target, detail):
    PlatformAuditEvent.objects.create(account=actor, target_store_slug=store.slug,
        action=f'h5_contract.{action}', target_type=target._meta.model_name, target_id=str(target.pk), detail=detail)


def _contract_data(row, received):
    return {
        'id': str(row.pk), 'contract_number': row.contract_number, 'contract_version': row.contract_version,
        'currency': 'CNY', 'amount_due_fen': row.amount_due_fen, 'amount_received_fen': received,
        'amount_remaining_fen': row.amount_due_fen - received,
        'starts_at': row.starts_at.isoformat(), 'ends_at': row.ends_at.isoformat(),
        'quoted_by_id': str(row.quoted_by_id), 'created_at': row.created_at.isoformat(),
    }


def _receipt_data(row):
    return {
        'id': str(row.pk), 'client_request_id': row.client_request_id, 'amount_fen': row.amount_fen,
        'received_at': row.received_at.isoformat(), 'evidence_ref': row.evidence_ref,
        'evidence_sha256': row.evidence_sha256, 'verified_by_id': str(row.verified_by_id),
        'verified_at': row.verified_at.isoformat(),
    }


def _authorization_data(row, contract):
    if row is None:
        return None
    return {
        'id': str(row.pk), 'contract_id': str(contract.pk), 'final_payment_id': str(row.final_payment_id),
        'starts_at': contract.starts_at.isoformat(), 'ends_at': contract.ends_at.isoformat(),
        'issued_by_id': str(row.issued_by_id), 'issued_at': row.issued_at.isoformat(),
    }


def _request_data(store, key, row):
    result = {'store_slug': store.slug, 'client_request_id': key, 'status': 'NOT_FOUND'}
    if row is not None:
        result.update(status='APPLIED', result=row.result)
    return result


def read_platform_brand_receipt(store, key):
    from engagement.h5_branding import PLATFORM_ACCOUNT, read_receipt

    # Before first issuance a store without tenant data cannot have published a brand.
    if store.initialized_at is None and not StoreH5Authorization.objects.filter(contract__store=store).exists():
        return None
    try:
        with store_context(store):
            receipt = read_receipt(store, key, actor_type=PLATFORM_ACCOUNT)
    except (DatabaseError, InterfaceError, ConnectionDoesNotExist, ValueError) as exc:
        raise H5ContractError('暂时无法核对本店品牌回执', 503, 'H5_BRAND_UNAVAILABLE') from exc
    return receipt if receipt['status'] != 'NOT_FOUND' else None


def _existing_request(store, key, signature):
    # All callers hold the target Store row lock shared with platform brand writes.
    row = StoreH5ContractRequest.objects.select_for_update().filter(store=store, client_request_id=key.lower()).first()
    if row is not None and row.fingerprint != signature:
        raise H5ContractError('请求编号已用于其他内容', 409, 'REQUEST_ID_CONFLICT')
    if row is None and read_platform_brand_receipt(store, key) is not None:
        raise H5ContractError('请求编号已用于平台品牌操作', 409, 'REQUEST_ID_CONFLICT')
    return row


def _save_result(store, key, signature, actor, result):
    row = StoreH5ContractRequest.objects.create(store=store, client_request_id=key.lower(),
        fingerprint=signature, actor=actor, result=result)
    return _request_data(store, key, row)


def record_quote(token, store_slug, data):
    key = _require_fields(data, {'contract_number', 'contract_version', 'amount_due_fen', 'starts_at', 'ends_at'})
    number, version = data['contract_number'], data['contract_version']
    if not isinstance(number, str) or not number.strip() or len(number.strip()) > 80 or not number.isprintable():
        raise H5ContractError('请提供已签合同编号')
    if type(version) is not int or not 0 < version <= 2 ** 31 - 1:
        raise H5ContractError('合同版本须为正整数')
    number = number.strip()
    due = _fen(data['amount_due_fen'])
    starts, ends = _instant(data['starts_at']), _instant(data['ends_at'])
    if starts >= ends:
        raise H5ContractError('授权结束时间须晚于开始时间')
    signature = _fingerprint('quote', [number, version, due, starts.isoformat(), ends.isoformat()])

    with transaction.atomic(using='default'):
        actor = _locked_actor(token)
        store = platform_store(store_slug, lock=True)
        previous = _existing_request(store, key, signature)
        if previous is not None:
            return _request_data(store, key, previous), False
        contracts = StoreH5Contract.objects.select_for_update().filter(store=store)
        if contracts.filter(contract_number__iexact=number, contract_version=version).exists():
            raise H5ContractError('本店合同编号和版本已登记', 409, 'H5_CONTRACT_ALREADY_QUOTED')
        if contracts.filter(starts_at__lt=ends, ends_at__gt=starts).exists():
            raise H5ContractError('授权期与本店已登记合同重叠，请核对合同', 409, 'H5_CONTRACT_TERM_CONFLICT')
        row = StoreH5Contract.objects.create(store=store, contract_number=number, contract_version=version,
            amount_due_fen=due, starts_at=starts, ends_at=ends, quoted_by=actor)
        result = {'contract': _contract_data(row, 0), 'receipt': None, 'authorization': None}
        _audit(actor, store, 'quoted', row, {'client_request_id': key, **result['contract']})
        return _save_result(store, key, signature, actor, result), True


def _reuse_payment(store, key, signature, actor, contract, previous):
    if previous.contract_id == contract.pk:
        original = StoreH5ContractRequest.objects.filter(store=store, client_request_id=previous.client_request_id.lower()).first()
        if original is not None and original.fingerprint == signature:
            return _save_result(store, key, signature, actor, original.result), False
    raise H5ContractError('该原收款凭证已登记，请核对原记录', 409, 'H5_PAYMENT_EVIDENCE_CONFLICT')


def verify_payment(token, store_slug, contract_id, data):
    key = _require_fields(data, {'amount_fen', 'received_at', 'evidence_ref', 'evidence_sha256'})
    amount = _fen(data['amount_fen'])
    received_at = _instant(data['received_at'])
    digest, ref = _proof(data)
    signature = _fingerprint('verify_payment', [str(contract_id), amount, received_at.isoformat(), ref, digest])

    with transaction.atomic(using='default'):
        actor = _locked_actor(token)
        store = platform_store(store_slug, lock=True)
        contract = _locked_contract(store, contract_id)
        previous = _existing_request(store, key, signature)
        if previous is not None:
            return _request_data(store, key, previous), False
        payments = StoreH5PaymentReceipt.objects.select_for_update()
        prior_payment = payments.filter(Q(evidence_ref__iexact=ref) | Q(evidence_sha256=digest)).first()
        if prior_payment is not None:
            return _reuse_payment(store, key, signature, actor, contract, prior_payment)

        now = timezone.now()
        if received_at > now:
            raise H5ContractError('实收时间不能晚于核款时间')
        # A locking read includes payments committed before this contract lock was acquired.
        total = amount + sum(payments.filter(contract=contract).order_by('pk').values_list('amount_fen', flat=True))
        if total > contract.amount_due_fen:
            raise H5ContractError('累计核验实收不能超过合同价', 409, 'H5_CONTRACT_AMOUNT_EXCEEDED')
        receipt = StoreH5PaymentReceipt.objects.create(contract=contract, client_request_id=key, amount_fen=amount,
            received_at=received_at, evidence_ref=ref, evidence_sha256=digest, verified_by=actor, verified_at=now)
        _audit(actor, store, 'payment_verified', receipt, {
            'contract_id': str(contract.pk), 'client_request_id': key, 'amount_fen': amount,
            'received_at': received_at.isoformat(), 'evidence_sha256': digest, 'amount_received_fen': total,
        })
        authorization = None
        if total == contract.amount_due_fen:
            authorization = StoreH5Authorization.objects.create(contract=contract, final_payment=receipt,
                issued_by=actor, issued_at=now)
            _audit(actor, store, 'authorized', authorization, {
                'contract_id': str(contract.pk), 'client_request_id': key, 'final_payment_id': str(receipt.pk),
                'amount_received_fen': total, 'starts_at': contract.starts_at.isoformat(),
                'ends_at': contract.ends_at.isoformat(),
            })
        result = {'contract': _contract_data(contract, total), 'receipt': _receipt_data(receipt),
                  'authorization': _authorization_data(authorization, contract)}
        return _save_result(store, key, signature, actor, result), True


def read_contract(store, contract_id):
    with transaction.atomic(using='default'):
        contract = _locked_contract(store, contract_id)
        payments = list(StoreH5PaymentReceipt.objects.filter(contract=contract).order_by('verified_at', 'id'))
        authorization = StoreH5Authorization.objects.filter(contract=contract).first()
        return {
            'store_slug': store.slug, 'contract': _contract_data(contract, sum(row.amount_fen for row in payments)),
            'receipts': [_receipt_data(row) for row in payments],
            'authorization': _authorization_data(authorization, contract),
        }


def contract_rows(store):
    return StoreH5Contract.objects.filter(store=store).annotate(
        received_fen=Sum('payments__amount_fen', default=0),
        authorization_issued_at=F('authorization__issued_at'),
    ).order_by('-created_at', '-pk')


def contract_summary(row, now):
    status = 'NOT_PURCHASED'
    if row.authorization_issued_at is not None and row.authorization_issued_at <= now:
        status = _issued_contract_status(row, now)
    return {**_contract_data(row, row.received_fen), 'status': status}


def read_request(store, client_request_id):
    key = _request_id(client_request_id)
    row = StoreH5ContractRequest.objects.filter(store=store, client_request_id=key.lower()).first()
    return _request_data(store, key, row)


def _issued_contract_status(contract, now):
    if now < contract.starts_at:
        return 'SCHEDULED'
    return 'ACTIVE' if now < contract.ends_at else 'EXPIRED'


def entitlement_for_store(store, *, now=None):
    """The safe read projection for new H5 orders at the caller's admission point."""
    if not isinstance(store, Store) or store.pk is None:
        raise H5EntitlementUnavailable()
    now = timezone.now() if now is None else now
    try:
        issued = StoreH5Contract.objects.filter(store_id=store.pk, store__slug=store.slug, authorization__issued_at__lte=now)
        contract = issued.filter(ends_at__gt=now).order_by('starts_at').first()
        if contract is None:
            contract = issued.filter(ends_at__lte=now).order_by('-ends_at').first()
    except (DatabaseError, InterfaceError) as exc:
        raise H5EntitlementUnavailable() from exc
    if contract is None:
        return {'status': 'NOT_PURCHASED', 'can_create_order': False, 'can_customize': False}
    status = _issued_contract_status(contract, now)
    active = status == 'ACTIVE'
    return {
        'status': status, 'starts_at': contract.starts_at.isoformat(), 'ends_at': contract.ends_at.isoformat(),
        'can_create_order': active, 'can_customize': active,
    }
