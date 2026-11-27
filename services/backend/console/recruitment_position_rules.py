"""Versioned rules for a store's recruitment positions."""
from hashlib import sha256
import json
import re

from django.db import IntegrityError
from django.db.models import OuterRef, Subquery
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from engagement.db_conflict import api_lock_conflict
from stores.context import current_store
from stores.db import transaction
from users.recruitment_models import RecruitmentPosition, RecruitmentPositionRule
from wallet.models import IdempotencyKey
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .models import AdminAuditLog
from .pagination import ConsolePagination
from .permissions import HasConsolePerm, IsConsoleUser, get_account_permissions, is_console_account


SCOPE = 'recruitment.position'
WRITE_PERMISSIONS = ('recruitment:view', 'recruitment:config')
CODE = re.compile(r'[a-z][a-z0-9-]{0,31}')


class RecruitmentRuleInput(serializers.Serializer):
    title = serializers.CharField(max_length=80)
    training_standard = serializers.CharField(max_length=3000)
    assessment_standard = serializers.CharField(max_length=3000)
    validity_days = serializers.IntegerField(min_value=1, max_value=32767)
    accepting = serializers.BooleanField()
    expected_version = serializers.IntegerField(min_value=0, max_value=2147483646)
    client_request_id = serializers.CharField(max_length=64)


def _data(rule):
    return {
        'code': rule.position.code, 'version': rule.version, 'title': rule.title,
        'training_standard': rule.training_standard, 'assessment_standard': rule.assessment_standard,
        'validity_days': rule.validity_days, 'accepting': rule.accepting,
        'operator_account_id': rule.operator_id, 'created_at': rule.created_at.isoformat(),
    }


def _require_store(request):
    store = current_store()
    if not store or request.account._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店招聘配置权限')


def _result(rule, **extra):
    return Response({'code': 0, 'data': {**_data(rule), **extra}}, headers={'Cache-Control': 'no-store'})


def _conflict(message):
    return Response({'code': 409, 'msg': message}, status=409)


class RecruitmentPositionRulesListView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = 'recruitment:view'

    def get(self, request):
        _require_store(request)
        latest = RecruitmentPositionRule.objects.filter(position_id=OuterRef('position_id')).order_by('-version')
        rules = RecruitmentPositionRule.objects.filter(pk=Subquery(latest.values('pk')[:1]))
        paginator = ConsolePagination()
        page = paginator.paginate_queryset(rules.select_related('position').order_by('position__code'), request, view=self)
        response = paginator.get_paginated_response([_data(rule) for rule in page])
        response['Cache-Control'] = 'no-store'
        return response


class RecruitmentPositionRulesView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]

    @property
    def default_perm(self):
        return WRITE_PERMISSIONS if self.request.method == 'PUT' else 'recruitment:view'

    def get(self, request, code):
        _require_store(request)
        version = request.query_params.get('version')
        rules = RecruitmentPositionRule.objects.select_related('position').filter(position__code=code)
        if version is not None:
            version = serializers.IntegerField(min_value=1, max_value=2147483647).run_validation(version)
            rules = rules.filter(version=version)
        rule = rules.order_by('-version').first()
        if rule is None:
            return Response({'code': 404, 'msg': '岗位或规则版本不存在'}, status=404)
        return _result(rule)

    @api_lock_conflict
    def put(self, request, code):
        _require_store(request)
        serializer = RecruitmentRuleInput(data=request.data)
        if not CODE.fullmatch(code):
            raise ValidationError('岗位代码须为小写字母开头的字母数字或连字符，最长 32 位')
        if (not isinstance(request.data, dict) or set(request.data) != set(serializer.fields)
                or type(request.data['validity_days']) is not int or type(request.data['expected_version']) is not int
                or type(request.data['accepting']) is not bool or not isinstance(request.data['client_request_id'], str)):
            raise ValidationError('请完整填写岗位规则、有效天数、是否开放、当前版本和请求编号')
        serializer.is_valid(raise_exception=True)
        terms = dict(serializer.validated_data)
        key = normalize_request_id(terms.pop('client_request_id'))
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        version = terms.pop('expected_version')
        fingerprint = sha256(json.dumps([code, version, terms], sort_keys=True,
                                        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        try:
            with transaction.atomic():
                return self._save(request, code=code, version=version, key=key, fingerprint=fingerprint, terms=terms)
        except IntegrityError:
            return _conflict('岗位规则发生并发变化，请用原请求编号重试')

    def _save(self, request, *, code, version, key, fingerprint, terms):
        position = RecruitmentPosition.objects.select_for_update().filter(code=code).first()
        actor = ClubAccount.objects.filter(pk=request.account.pk).first()
        if not is_console_account(actor) or not set(WRITE_PERMISSIONS).issubset(get_account_permissions(actor)):
            raise PermissionDenied('本店招聘配置权限已变化')
        receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
        if receipt:
            if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint
                    or not isinstance(receipt.response, dict) or type(receipt.response.get('rule_id')) is not int):
                return _conflict('请求编号已用于其他岗位规则')
            rule = RecruitmentPositionRule.objects.filter(position=position, pk=receipt.response['rule_id'],
                operator=actor, version=version + 1, **terms).first()
            if rule is None:
                return _conflict('原岗位规则凭证待核对')
            request._request._business_audit_recorded = True
            return _result(rule, replayed=True)
        latest = position.rules.order_by('-version').first() if position else None
        if (latest.version if latest else 0) != version:
            return _conflict('岗位规则已变化，请刷新后重试')
        if not claim_idempotency_key(account=actor, request_id=key, scope=SCOPE):
            return _conflict('请求编号已用于其他岗位规则')
        if position is None:
            position = RecruitmentPosition.objects.create(code=code)
        rule = position.rules.create(version=version + 1, operator=actor, **terms)
        AdminAuditLog.objects.create(
            operator=getattr(request, 'legacy_user', None), operator_account=actor,
            operator_name=actor.nickname or actor.username, method=request.method, path=request.path,
            resource='recruitment-position', object_id=code, status_code=200,
            request_body={'from_version': version, 'to_version': rule.version, 'accepting': rule.accepting},
        )
        IdempotencyKey.objects.filter(account=actor, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response={'rule_id': rule.pk},
        )
        request._request._business_audit_recorded = True
        return _result(rule)
