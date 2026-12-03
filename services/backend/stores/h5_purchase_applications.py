"""Register and recover the current store's annual boss H5 purchase intent."""

import re

from django.db import DatabaseError, InterfaceError

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions, is_console_account
from engagement import h5_branding

from . import h5_contracts, h5_module_requests
from .db import transaction
from .models import StoreH5PurchaseApplication


VERSION_MESSAGE = '模块版本已更新，请查回本次回执后刷新'


def _application_data(row):
    return {
        'id': str(row.pk), 'client_request_id': row.client_request_id,
        'kind': 'PURCHASE', 'status': 'SUBMITTED',
        'created_at': row.created_at.isoformat(), 'note': row.note,
    }


def list_applications(store):
    rows = StoreH5PurchaseApplication.objects.filter(
        store=store, outcome=StoreH5PurchaseApplication.Outcome.APPLIED,
    ).order_by('-created_at', '-pk')
    return [_application_data(row) for row in rows]


def read_receipt(store, request_id):
    brand = h5_branding.read_receipt(store, request_id, actor_type=h5_branding.STORE_STAFF)
    try:
        row = StoreH5PurchaseApplication.objects.filter(store=store, client_request_id=request_id.lower()).first()
    except (DatabaseError, InterfaceError):
        if brand['status'] == 'NOT_FOUND':
            raise
        return brand
    if row is None:
        return brand
    if brand['status'] != 'NOT_FOUND':
        raise h5_module_requests.request_id_conflict()
    receipt = {'store_slug': store.slug, 'client_request_id': request_id, 'status': row.outcome}
    if row.outcome == StoreH5PurchaseApplication.Outcome.APPLIED:
        receipt['result'] = _application_data(row)
    else:
        receipt['message'] = VERSION_MESSAGE
    return receipt


def submit(store, account, data, *, business_cycle):
    key = h5_contracts._require_fields(data, {'expected_version', 'kind', 'note'}).lower()
    if data['kind'] != 'PURCHASE':
        raise h5_contracts.H5ContractError('请提交老板端 H5 年度购买意向')
    expected = data['expected_version']
    if not isinstance(expected, str) or not re.fullmatch(r'0|[1-9][0-9]{0,9}', expected):
        raise h5_contracts.H5ContractError('请提交读取到的模块版本')
    note = data['note'].strip() if isinstance(data['note'], str) else ''
    try:
        length = len(note.encode('utf-16-le')) // 2
    except UnicodeEncodeError:
        length = 0
    if not 1 <= length <= 2000 or '\0' in note:
        raise h5_contracts.H5ContractError('购买意向备注须填写 1 至 2000 字')

    with h5_module_requests.lock_store(store) as locked_store, transaction.atomic():
        if not locked_store.is_active:
            raise h5_contracts.H5ContractError('本店当前无法登记 H5 年度购买意向', 403, 'H5_PURCHASE_NOT_AVAILABLE')
        actor = ClubAccount.objects.select_for_update().filter(
            pk=account.pk, account_no=account.account_no, business_cycle=business_cycle,
        ).first()
        if not is_console_account(actor) or 'module:manage' not in get_account_permissions(actor):
            raise h5_contracts.H5ContractError(
                '本店后台身份或模块管理权限已变化，请重新登录并核对权限', 403, 'H5_PURCHASE_FORBIDDEN',
            )
        row = StoreH5PurchaseApplication.objects.select_for_update().filter(store=locked_store, client_request_id=key).first()
        brand = h5_branding.read_receipt(locked_store, key, actor_type=h5_branding.STORE_STAFF)
        if brand['status'] != 'NOT_FOUND':
            raise h5_module_requests.request_id_conflict()
        if row is None:
            current = h5_branding._latest()
            version = str(current.version) if current else '0'
            outcome = StoreH5PurchaseApplication.Outcome
            row = StoreH5PurchaseApplication.objects.create(
                store=locked_store, client_request_id=key, actor_account_no=actor.account_no,
                expected_version=expected, note=note, outcome=outcome.APPLIED if expected == version else outcome.REJECTED,
            )
        elif (row.actor_account_no, row.expected_version, row.note) != (actor.account_no, expected, note):
            raise h5_module_requests.request_id_conflict()

    if row.outcome == StoreH5PurchaseApplication.Outcome.REJECTED:
        raise h5_contracts.H5ContractError(VERSION_MESSAGE, 409, 'H5_PURCHASE_VERSION_CONFLICT')
