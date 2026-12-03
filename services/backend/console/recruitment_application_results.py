"""Store-local training and assessment records for a recruitment application."""
from datetime import UTC, timedelta
from hashlib import sha256
import json

from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from engagement.db_conflict import api_lock_conflict
from stores.context import current_store
from stores.db import transaction
from users.models import ProviderRegistration, RecruitmentResult
from users.recruitment_models import application_reference
from users.recruitment_readmission import lock_staff_reentry, require_current_rule
from wallet.models import IdempotencyKey
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .models import AdminAuditLog
from .pagination import ConsolePagination
from .permissions import HasConsolePerm, IsConsoleUser, get_account_permissions, is_console_account


SCOPE = 'recruitment.result'
READ_PERMISSIONS = ('recruitment:view', 'registration:view')
WRITE_PERMISSIONS = (*READ_PERMISSIONS, 'recruitment:assess')


class RecruitmentResultInput(serializers.Serializer):
    stage = serializers.ChoiceField(choices=RecruitmentResult.Stage.values)
    passed = serializers.BooleanField()
    revision = serializers.IntegerField(min_value=1, max_value=2147483647)
    source_reference = serializers.RegexField(r'\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z', max_length=128)
    occurred_at = serializers.DateTimeField()
    client_request_id = serializers.CharField(max_length=64)


class RecruitmentReentryResultInput(RecruitmentResultInput):
    reentry_application_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)


def _data(result):
    data = {
        'id': result.pk, 'application_id': result.application_id, 'revision': result.application_revision,
        'position_rule_id': result.position_rule_id, 'stage': result.stage, 'passed': result.passed,
        'source_reference': result.source_reference, 'training_result_id': result.training_result_id,
        'occurred_at': result.occurred_at.astimezone(UTC).isoformat(),
        'valid_until': result.valid_until.astimezone(UTC).isoformat() if result.valid_until else None,
        'recorded_by_id': result.recorded_by_id, 'recorded_at': result.recorded_at.astimezone(UTC).isoformat(),
    }
    if result.reentry_application_id:
        data['application_id'] = result.reentry_application.original_application_id
        data['reentry_application_id'] = result.reentry_application_id
    return data


def _conflict(message):
    return Response({'code': 409, 'msg': message}, status=409)


def _require_store(request):
    store = current_store()
    if not store or request.account._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店招聘权限')


class RecruitmentApplicationResultsView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]

    @property
    def default_perm(self):
        return WRITE_PERMISSIONS if self.request.method == 'POST' else READ_PERMISSIONS

    def get(self, request, application_id):
        _require_store(request)
        if not ProviderRegistration.objects.filter(pk=application_id, recruitment_rule__isnull=False).exists():
            raise NotFound('本店岗位申请不存在')
        results = RecruitmentResult.objects.filter(application_id=application_id)
        paginator = ConsolePagination()
        page = paginator.paginate_queryset(results, request, view=self)
        response = paginator.get_paginated_response([_data(row) for row in page])
        response['Cache-Control'] = 'no-store'
        return response

    @api_lock_conflict
    def post(self, request, application_id):
        _require_store(request)
        reentry = isinstance(request.data, dict) and 'reentry_application_id' in request.data
        serializer = (RecruitmentReentryResultInput if reentry else RecruitmentResultInput)(data=request.data)
        if (not isinstance(request.data, dict) or set(request.data) != set(serializer.fields)
                or type(request.data['passed']) is not bool or type(request.data['revision']) is not int):
            raise ValidationError('请填写实绩阶段、结果、资料版本、凭证编号、时间和请求编号')
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        reentry_id = data.pop('reentry_application_id', None)
        key = normalize_request_id(data.pop('client_request_id'))
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        revision = data.pop('revision')
        occurred_at = data['occurred_at']
        payload = [application_id, revision, {**data, 'occurred_at': occurred_at.astimezone(UTC).isoformat()}]
        if reentry_id:
            payload.insert(1, reentry_id)
        fingerprint = sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        try:
            with transaction.atomic():
                return self._save(request, application_id, key, revision, data, fingerprint, reentry_id=reentry_id)
        except IntegrityError:
            return _conflict('实绩凭证已有登记或发生并发变化，请核对后重试')

    def _save(self, request, application_id, key, revision, data, fingerprint, *, reentry_id):
        if reentry_id:
            application, _, actor = lock_staff_reentry(request, application_id, reentry_id, WRITE_PERMISSIONS)
        else:
            application = ProviderRegistration.objects.select_for_update().filter(pk=application_id,
                recruitment_rule__isnull=False).first()
            if application is None:
                raise NotFound('本店岗位申请不存在')
            actor = ClubAccount.objects.filter(pk=request.account.pk).first()
            if not is_console_account(actor) or not set(WRITE_PERMISSIONS).issubset(get_account_permissions(actor)):
                raise PermissionDenied('本店招聘核验权限已变化')
        reference = application_reference(application)
        receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
        if receipt:
            if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint
                    or not isinstance(receipt.response, dict) or type(receipt.response.get('result_id')) is not int):
                return _conflict('请求编号已用于其他业务')
            original = RecruitmentResult.objects.filter(pk=receipt.response['result_id'], **reference,
                application_revision=revision, recorded_by=actor, **data).first()
            if original is None:
                return _conflict('原实绩记录待核对')
            request._request._business_audit_recorded = True
            return Response({'code': 0, 'data': _data(original)}, status=201, headers={'Cache-Control': 'no-store'})
        if application.revision != revision or application.status != ProviderRegistration.Status.PENDING:
            return _conflict('申请资料或状态已变化，请刷新后登记')
        if reentry_id:
            require_current_rule(application)
            if RecruitmentResult.objects.filter(Q(application_id=application_id)
                    | Q(reentry_application__account_id=application.account_id), stage=data['stage'],
                    source_reference=data['source_reference']).exists():
                return _conflict('该实绩凭证已登记，请核对本期实际培训或考核')
        occurred_at = data['occurred_at']
        if not application.submitted_at <= occurred_at <= timezone.now():
            raise ValidationError('实绩发生时间须在当前版资料提交之后，且不可晚于当前时间')
        training = None
        valid_until = None
        if data['stage'] == RecruitmentResult.Stage.ASSESSMENT:
            training = RecruitmentResult.for_current_application(application).filter(
                stage=RecruitmentResult.Stage.TRAINING, occurred_at__lte=occurred_at,
            ).first()
            if training is None or not training.passed:
                return _conflict('请先核验并登记本版申请已通过的培训')
            if data['passed']:
                valid_until = occurred_at + timedelta(days=application.recruitment_rule.validity_days)
        if not claim_idempotency_key(account=actor, request_id=key, scope=SCOPE):
            return _conflict('请求编号已用于其他业务')
        result = RecruitmentResult.objects.create(**reference, application_revision=revision,
            position_rule_id=application.recruitment_rule_id, identity_hash=application.id_number_hash,
            training_result=training, valid_until=valid_until, recorded_by=actor, **data)
        AdminAuditLog.objects.create(operator=getattr(request, 'legacy_user', None), operator_account=actor,
            operator_name=actor.nickname or actor.username, method=request.method, path=request.path,
            resource='recruitment-result', object_id=str(result.pk), status_code=201,
            request_body={'application_id': application_id, 'revision': revision,
                          'rule_id': result.position_rule_id, 'stage': result.stage, 'passed': result.passed,
                          **({'reentry_application_id': reentry_id} if reentry_id else {})})
        IdempotencyKey.objects.filter(account=actor, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response={'result_id': result.pk},
        )
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': _data(result)}, status=201, headers={'Cache-Control': 'no-store'})
