"""Resolve one invite code at the existing staff referral binding entry."""
import json
from hashlib import sha256

from django.contrib.auth import get_user_model
from django.http.request import RawPostDataException
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.db_conflict import api_lock_conflict
from engagement.invite_codes import InviteCodeUnavailable, active_boss, invite_source, read_invite_code
from stores.context import current_store
from wallet.models import IdempotencyKey
from wallet.services import DERIVED_KEY_PREFIX, MAX_REQUEST_ID_LENGTH, claim_idempotency_key, normalize_request_id

from common.canonical_json import digest
from .models import AdminAuditLog
from .permissions import get_account_permissions, is_console_account


SCOPE = 'admin.invite-referral'
AUDIT_RESOURCE = 'invite-referral-binding'


class InviteAttributionConflict(APIException):
    status_code = 409
    default_code = 'INVITE_ATTRIBUTION_REVIEW'
    default_detail = '本店推荐归属已有记录或待核对，请检查老板档案'


def _input(request):
    data = request.data
    fields = {'invite_code', 'client_request_id'}
    if (request.method != 'PATCH' or request.content_type.partition(';')[0] != 'application/json'
            or request.query_params or set(data) != fields):
        raise ValidationError('请提交一个邀请码和请求编号，其他档案字段请单独修改')
    # AdminAuditMiddleware buffers the original body. DRF has already collapsed duplicate JSON keys.
    try:
        pairs = json.loads(request._request.body, object_pairs_hook=list)
    except (ValueError, RawPostDataException):
        raise ValidationError('请提交有效的邀请码请求') from None
    if len(pairs) != len(fields):
        raise ValidationError('邀请码和请求编号均只能提交一次')
    code, raw_key = data['invite_code'], data['client_request_id']
    if not isinstance(code, str) or not 1 <= len(code) <= 512 or not code.isascii() or not code.isprintable():
        raise ValidationError('请填写一个有效的邀请码')
    if not isinstance(raw_key, str) or not 1 <= len(raw_key.strip()) <= MAX_REQUEST_ID_LENGTH:
        raise ValidationError('请求编号无效')
    key = normalize_request_id(raw_key)
    if not key.isprintable() or key.lower().startswith(DERIVED_KEY_PREFIX):
        raise ValidationError('请求编号无效')
    return code, key


def _legacy_binding(owner, inviter):
    user_model = get_user_model()
    legacy_id = LegacyAccountMap.objects.filter(account=owner).values_list('legacy_user_id', flat=True).first()
    if legacy_id is None:
        if user_model.objects.filter(username=owner.username).exists():
            raise InviteAttributionConflict('老板的历史账号归属待核对')
        return None, None
    legacy = user_model.objects.select_for_update().filter(pk=legacy_id, role=user_model.Role.CUSTOMER).first()
    if legacy is None or legacy.inviter_id is not None or legacy.inviter_commission_rate:
        raise InviteAttributionConflict()
    inviter_legacy_id = LegacyAccountMap.objects.filter(account=inviter).values_list('legacy_user_id', flat=True).first()
    if inviter_legacy_id is not None and not user_model.objects.filter(
            pk=inviter_legacy_id, role=user_model.Role.CUSTOMER).exists():
        raise InviteAttributionConflict('邀请人的历史账号归属待核对')
    return legacy, inviter_legacy_id


def _result(receipt, *, replayed):
    source = receipt.response['source']
    return Response({'code': 0, 'data': {'reference_id': receipt.pk, 'client_request_id': receipt.request_id,
        'source_version': source['version'], 'inviter_account_id': source['inviter_account_id'], 'replayed': replayed}},
        headers={'Cache-Control': 'no-store'})


@api_lock_conflict
def bind_invite(request, owner_id):
    """Called in the existing store transaction for the staff profile update."""
    store = current_store()
    if not store or request.account._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店操作权限')
    code, key = _input(request)
    source = read_invite_code(code, store)
    inviter_id = source['inviter_account_id']
    accounts = {row.pk: row for row in ClubAccount.objects.select_for_update().filter(
        pk__in=[owner_id, inviter_id],
    ).order_by('pk')}
    owner, inviter = accounts.get(owner_id), accounts.get(inviter_id)
    actor = ClubAccount.objects.filter(pk=request.account.pk, business_cycle=request.account.business_cycle).first()
    if not is_console_account(actor) or 'user:edit' not in get_account_permissions(actor):
        raise PermissionDenied('本店老板档案编辑权限已变化')
    if not active_boss(inviter) or invite_source(inviter, store) != source:
        raise InviteCodeUnavailable()
    if not active_boss(owner) or owner.business_cycle != 1 or owner_id == inviter_id:
        raise InviteAttributionConflict()

    code_digest = sha256(code.encode('ascii')).hexdigest()
    evidence = {'source': source, 'code_sha256': code_digest,
                'owner_account_id': owner_id, 'owner_business_cycle': owner.business_cycle}
    fingerprint = digest([key, actor.business_cycle, evidence], compact=False)
    receipts = IdempotencyKey.objects.filter(account=actor, request_id=key)
    receipt = receipts.select_for_update().first()
    if receipt is not None:
        if receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint or receipt.response != evidence:
            raise InviteAttributionConflict('请求编号已用于其他内容或原凭证待核对')
        request._request._business_audit_recorded = True
        return _result(receipt, replayed=True)

    if (owner.inviter_id is not None or owner.inviter_commission_rate or inviter.inviter_id == owner_id
            or AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(owner_id)).exists()):
        raise InviteAttributionConflict()
    legacy_owner, legacy_inviter_id = _legacy_binding(owner, inviter)
    if not claim_idempotency_key(account=actor, request_id=key, scope=SCOPE):
        raise InviteAttributionConflict('请求编号已使用，请核对后重试')

    owner.inviter = inviter
    owner.save(update_fields=['inviter', 'updated_at'])
    if legacy_owner is not None and legacy_inviter_id is not None:
        legacy_owner.inviter_id = legacy_inviter_id
        legacy_owner.save(update_fields=['inviter'])
    receipt = receipts.get(scope=SCOPE)
    receipt.request_fingerprint = fingerprint
    receipt.response = evidence
    receipt.save(update_fields=['request_fingerprint', 'response'])
    AdminAuditLog.objects.create(
        operator=request.legacy_user, operator_account=actor, operator_name=(actor.nickname or actor.username)[:150],
        method=request.method, path=request.path, resource=AUDIT_RESOURCE, object_id=str(owner_id), status_code=200,
        request_body={**evidence, 'client_request_id': key, 'reference_id': receipt.pk},
    )
    request._request._business_audit_recorded = True
    return _result(receipt, replayed=False)
