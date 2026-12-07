"""Read one staff invitation receipt and compare it with the current store's profiles."""
import hmac
import json
import re
from collections.abc import Mapping
from hashlib import sha256

from django.contrib.auth import get_user_model
from django.http.request import RawPostDataException
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.invite_codes import InviteCodeUnavailable, active_boss, invite_source, read_invite_code
from stores.context import current_store
from wallet.models import IdempotencyKey

from common.canonical_json import digest
from .invite_referral_binding import AUDIT_RESOURCE, SCOPE
from .models import AdminAuditLog
from .permissions import HasConsolePerm


def _identifier(value):
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2 ** 63:
        raise ValidationError('请核对老板账号和原登记回执编号')
    return value


def _lookup_input(request):
    data = request.data
    fields = {'owner_id', 'invite_code', 'reference_id'}
    if (request.query_params or request.content_type.partition(';')[0] != 'application/json'
            or not isinstance(data, Mapping) or set(data) != fields):
        raise ValidationError('请提供一个老板账号、原邀请码和登记回执编号')
    try:
        pairs = json.loads(request._request.body, object_pairs_hook=list)
    except (ValueError, RawPostDataException):
        raise ValidationError('请核对查询内容') from None
    if len(pairs) != len(fields):
        raise ValidationError('每项查询条件只能填写一次')
    code = data['invite_code']
    if not isinstance(code, str) or not 1 <= len(code) <= 512 or not code.isascii() or not code.isprintable():
        raise ValidationError('请填写一个原邀请码')
    return _identifier(data['owner_id']), code, _identifier(data['reference_id'])


def _original_record(actor, owner_id, code, source, reference_id):
    receipt = IdempotencyKey.objects.filter(pk=reference_id, account=actor, scope=SCOPE).first()
    if receipt is None or not isinstance(receipt.response, dict):
        return None
    cycle = receipt.response.get('owner_business_cycle')
    if type(cycle) is not int or cycle <= 0:
        return None
    evidence = {'source': source, 'code_sha256': sha256(code.encode('ascii')).hexdigest(),
                'owner_account_id': owner_id, 'owner_business_cycle': cycle}
    # Keep the fingerprint tied to the exact v1 binding request and current operator cycle.
    fingerprint = digest([receipt.request_id, actor.business_cycle, evidence], compact=False)
    if receipt.response != evidence or not hmac.compare_digest(receipt.request_fingerprint, fingerprint):
        return None
    audits = list(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(owner_id),
        status_code=200, method='PATCH',
    ).order_by().values_list('operator_account_id', 'request_body')[:2])
    expected_audit = {**evidence, 'client_request_id': receipt.request_id, 'reference_id': receipt.pk}
    if audits != [(actor.pk, expected_audit)]:
        return None
    return receipt


def _legacy_matches(owner, inviter):
    legacy_ids = dict(LegacyAccountMap.objects.filter(account_id__in=[owner.pk, inviter.pk]).values_list(
        'account_id', 'legacy_user_id'))
    user_model = get_user_model()
    if owner.pk not in legacy_ids:
        return not user_model.objects.filter(username=owner.username).exists()
    row = user_model.objects.filter(pk=legacy_ids[owner.pk], role=user_model.Role.CUSTOMER).values_list('inviter_id').first()
    inviter_id = legacy_ids.get(inviter.pk)
    return (row is not None and row[0] == inviter_id
            and (inviter_id is None or user_model.objects.filter(pk=inviter_id, role=user_model.Role.CUSTOMER).exists()))


def _current_issue(store, owner_id, source, receipt):
    inviter_id = source['inviter_account_id']
    accounts = ClubAccount.objects.filter(pk__in=[owner_id, inviter_id]).in_bulk()
    owner, inviter = accounts.get(owner_id), accounts.get(inviter_id)
    if not active_boss(owner) or owner.business_cycle != receipt.response['owner_business_cycle']:
        return '原老板账号状态或周期已变化，请核对本店档案。'
    if not active_boss(inviter) or invite_source(inviter, store) != source:
        return '原邀请码已失效，可凭原登记回执核对。'
    if owner.inviter_id != inviter_id or not _legacy_matches(owner, inviter):
        return '当前推荐关系与原登记不一致，请核对本店档案。'
    return ''


class InviteAttributionLookupView(APIView):
    permission_classes = [HasConsolePerm]
    default_perm = 'user:view'

    def post(self, request):
        store, actor = current_store(), getattr(request, 'account', None)
        if (not store or actor is None or actor._state.db != store.database_alias or request.auth is None
                or request.auth.get('business_cycle') != actor.business_cycle):
            raise PermissionDenied('请重新登录本店后台核对原登记')
        owner_id, code, reference_id = _lookup_input(request)
        try:
            source = read_invite_code(code, store)
        except InviteCodeUnavailable:
            return self.result(request, '邀请码无效或不适用于本店，请核对原邀请码。')
        receipt = _original_record(actor, owner_id, code, source, reference_id)
        if receipt is None:
            return self.result(request, '原登记凭证待核对，请检查老板账号、邀请码及登记回执。')
        reason = _current_issue(store, owner_id, source, receipt)
        record = {'reference_id': str(receipt.pk), 'client_request_id': receipt.request_id,
                  'source_version': source['version'], 'inviter_account_id': str(source['inviter_account_id'])}
        return self.result(request, reason, record)

    @staticmethod
    def result(request, reason, record=None):
        # POST keeps the original code out of the URL. This read uses the original binding audit only.
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': {'state': 'REVIEW' if reason else 'CONFIRMED',
            'reason': reason, 'record': record}}, headers={'Cache-Control': 'no-store'})
