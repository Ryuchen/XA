"""Standard boss H5 branding, published and read in the current store's database."""

import re
from contextlib import nullcontext

from django.db import IntegrityError
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.compliance import (STORE_INTRODUCTION, STORE_NAME, check_content, normalize_actor_label,
                               record_content_receipt)
from console.models import AdminAuditLog
from console.permissions import get_account_permissions, is_console_account
from stores import h5_contracts, h5_module_requests
from stores.context import current_store
from stores.db import transaction
from stores.models import StoreH5PurchaseApplication

from .h5_publishing import snapshot_digest
from .models import H5BrandChange


PUBLISH_PERMISSIONS = ('module:manage', 'engagement:edit')
STORE_STAFF = 'STORE_STAFF'
PLATFORM_ACCOUNT = 'PLATFORM_ACCOUNT'
TEXT_FIELDS = {'display_name': (1, 30), 'welcome': (0, 60), 'support_label': (1, 12)}
BRAND_FIELDS = (*TEXT_FIELDS, 'primary_color', 'density')
REVISION_MESSAGE = '品牌发布版本已更新，请查回本次回执后刷新'


def _text(value, field):
    minimum, maximum = TEXT_FIELDS[field]
    if isinstance(value, str):
        value = value.strip()
        if (value.isprintable() or not value) and '<' not in value and '>' not in value:
            if minimum <= len(value.encode('utf-16-le')) // 2 <= maximum:
                return value
    raise h5_contracts.H5ContractError(f'{field} 须填写 {minimum} 至 {maximum} 字纯文本')


def _branding(value):
    if not isinstance(value, dict) or set(value) != set(BRAND_FIELDS):
        raise h5_contracts.H5ContractError('只允许填写标准品牌的五个字段')
    clean = {field: _text(value[field], field) for field in TEXT_FIELDS}
    color, density = value['primary_color'], value['density']
    if not isinstance(color, str) or not re.fullmatch(r'#[0-9A-Fa-f]{6}', color):
        raise h5_contracts.H5ContractError('主色须为六位十六进制颜色')
    if density not in ('comfortable', 'compact'):
        raise h5_contracts.H5ContractError('展示密度无效')
    return {**clean, 'primary_color': color.upper(), 'density': density}


def _scope(store):
    selected = current_store()
    if (selected is None or store is None or (selected.pk, selected.slug, selected.database_alias)
            != (store.pk, store.slug, store.database_alias)):
        raise h5_contracts.H5ContractError('请求与当前门店不一致', 403, 'H5_BRAND_STORE_MISMATCH')


def _latest(*, lock=False):
    changes = H5BrandChange.objects.select_for_update() if lock else H5BrandChange.objects.all()
    return changes.filter(version__isnull=False).order_by('-version').first()


def _snapshot(change):
    return {key: change.branding[key] for key in BRAND_FIELDS}


def published_branding(store):
    _scope(store)
    if store.is_active:
        change = _latest()
        if change is not None:
            return _snapshot(change)
    return None


def can_publish_as_staff(account):
    return is_console_account(account) and set(PUBLISH_PERMISSIONS) <= get_account_permissions(account)


def _initial_brand(store):
    try:
        name = _text(store.name[:30], 'display_name')
    except h5_contracts.H5ContractError:
        name = '电竞俱乐部'
    return {'display_name': name, 'primary_color': '#2563EB', 'welcome': '选择心仪陪玩，开启一局好时光',
            'support_label': '联系客服', 'density': 'comfortable'}


def module_contract(store, *, can_publish):
    _scope(store)
    entitlement = h5_contracts.entitlement_for_store(store)
    current = _latest()
    return {
        'store_slug': store.slug, 'version': str(current.version) if current else '0',
        'read_at': timezone.now().isoformat(), 'h5': entitlement,
        'branding': _snapshot(current) if current else _initial_brand(store),
        'allowed_actions': ['SAVE_BRANDING'] if can_publish and entitlement['can_customize'] is True else [],
        'requests': [],
    }


def read_receipt(store, request_id, *, actor_type):
    _scope(store)
    key = h5_contracts._request_id(request_id)
    change = H5BrandChange.objects.filter(client_request_id=key.lower(), actor_type=actor_type).first()
    result = {'store_slug': store.slug, 'client_request_id': key, 'status': 'NOT_FOUND'}
    if change is not None:
        if change.version is None:
            result.update(status='REJECTED', message=REVISION_MESSAGE)
        else:
            result.update(status='APPLIED', result={
                'version': str(change.version), 'branding': _snapshot(change),
                'published_at': change.created_at.isoformat(),
            })
    return result


def _require_entitlement(store):
    if h5_contracts.entitlement_for_store(store)['can_customize'] is not True:
        raise h5_contracts.H5ContractError('本店标准品牌发布授权暂未生效', 403, 'H5_BRAND_NOT_ALLOWED')


def _prior(change, signature, actor_type, actor_id):
    if (change.fingerprint, change.actor_type, change.actor_id) != (signature, actor_type, actor_id):
        raise h5_contracts.H5ContractError('请求编号已用于其他内容', 409, 'REQUEST_ID_CONFLICT')
    return change


def _record_publication(request, change, checks, actor_account, *, expected):
    receipt_ids = [record_content_receipt(
        'h5_branding', change.pk, field, result, actor_account=actor_account,
        actor_type=change.actor_type, actor_id=change.actor_id,
    ).pk for field, result in checks if result is not None]
    AdminAuditLog.objects.create(
        operator=getattr(request, 'legacy_user', None) if actor_account else None,
        operator_account=actor_account, operator_name=normalize_actor_label(change.actor_type, change.actor_id),
        method=request.method, path=request.path[:255], resource='h5-brand-publish', object_id=str(change.pk),
        status_code=200, request_body={
            'version': str(change.version), 'expected_version': expected, 'client_request_id': change.client_request_id,
            'content_sha256': snapshot_digest(change.branding), 'compliance_receipt_ids': receipt_ids,
        }, ip=request.META.get('REMOTE_ADDR'),
    )


def publish(request, store, *, platform_actor=None):
    _scope(store)
    key = h5_contracts._require_fields(request.data, {'expected_version', 'branding'}).lower()
    expected = request.data['expected_version']
    if not isinstance(expected, str) or not re.fullmatch(r'0|[1-9][0-9]{0,9}', expected):
        raise h5_contracts.H5ContractError('请提交读取到的品牌版本')
    branding = _branding(request.data['branding'])
    signature = h5_contracts._fingerprint('brand', [expected, branding])
    actor_type = PLATFORM_ACCOUNT if platform_actor is not None else STORE_STAFF
    actor_id = str((platform_actor or request.account).pk)
    facts = {'client_request_id': key, 'fingerprint': signature, 'actor_type': actor_type, 'actor_id': actor_id}
    store_lock = (h5_module_requests.lock_store(store, unavailable_error=h5_contracts.H5EntitlementUnavailable)
                  if actor_type == STORE_STAFF else nullcontext(store))

    try:
        with store_lock as store, transaction.atomic():
            actor_account = None
            if actor_type == STORE_STAFF:
                actor_account = ClubAccount.objects.select_for_update().filter(pk=request.account.pk).first()
                if not can_publish_as_staff(actor_account):
                    raise h5_contracts.H5ContractError('缺少本店品牌管理或发布权限', 403, 'H5_BRAND_FORBIDDEN')
                if StoreH5PurchaseApplication.objects.select_for_update().filter(store=store, client_request_id=key).exists():
                    raise h5_module_requests.request_id_conflict()
            prior = H5BrandChange.objects.select_for_update().filter(client_request_id=key).first()
            if prior is not None:
                return _prior(prior, signature, actor_type, actor_id)
            if platform_actor is not None and h5_contracts.read_request(store, key)['status'] != 'NOT_FOUND':
                raise h5_contracts.H5ContractError('请求编号已用于合同操作', 409, 'REQUEST_ID_CONFLICT')
            current = _latest(lock=True)
            _require_entitlement(store)
            revision = current.version if current else 0
            if str(revision) != expected:
                return H5BrandChange.objects.create(**facts)
            checks = [(STORE_NAME, branding['display_name']), (STORE_INTRODUCTION, branding['welcome']),
                      (STORE_INTRODUCTION, branding['support_label'])]
            results = [(field, check_content(field, value, enabled=store.content_compliance_enabled))
                       for field, value in checks if value]
            _require_entitlement(store)
            change = H5BrandChange.objects.create(version=revision + 1, branding=branding, **facts)
            _record_publication(request, change, results, actor_account, expected=expected)
    except IntegrityError:
        prior = H5BrandChange.objects.filter(client_request_id=key).first()
        if prior is not None:
            return _prior(prior, signature, actor_type, actor_id)
        raise h5_contracts.H5ContractError(REVISION_MESSAGE, 409, 'H5_BRAND_VERSION_CONFLICT') from None
    return change
