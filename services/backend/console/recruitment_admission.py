"""Validate, authorize and attest the first enrollment of a recruited provider."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json

from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from club_accounts.models import ClubAccount
from users.models import ProviderRegistration, RecruitmentAdmission, RecruitmentResult
from users.recruitment_eligibility import current_readmission_evidence, original_admission_evidence
from users.recruitment_models import RecruitmentReentryApplication, application_reference
from wallet.models import IdempotencyKey
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .models import AdminAuditLog
from .permissions import get_account_permissions, is_console_account


SCOPE = 'recruitment.admission'
PERMISSIONS = ('registration:view', 'registration:audit', 'recruitment:view', 'recruitment:admit')


class AdmissionConflict(APIException):
    status_code = 409


@dataclass(frozen=True)
class AdmissionAttempt:
    result_id: int
    actor: ClubAccount
    at: datetime
    request_id: str
    fingerprint: str


def admission_response(admission):
    data = {
        'id': admission.application_id, 'account_id': admission.account_id,
        'status': ProviderRegistration.Status.APPROVED, 'admission_id': admission.pk,
        'business_cycle': admission.business_cycle, 'assessment_result_id': admission.assessment_result_id,
        'admitted_by_id': admission.admitted_by_id,
        'admitted_at': admission.admitted_at.astimezone(UTC).isoformat(),
    }
    if admission.reentry_application_id:
        data.update(id=admission.reentry_application_id, reentry_application_id=admission.reentry_application_id)
    return Response({'code': 0, 'data': data}, status=201, headers={'Cache-Control': 'no-store'})


def prepare_admission(request, application, data, *, actor=None):
    if actor is None:
        actor = ClubAccount.objects.filter(pk=request.account.pk, business_cycle=request.account.business_cycle).first()
    if not is_console_account(actor) or not set(PERMISSIONS).issubset(get_account_permissions(actor)):
        raise PermissionDenied('本店招聘录取权限已变化')
    if application.recruitment_rule_id is None:
        raise NotFound('本店岗位申请不存在')
    key = normalize_request_id(data['client_request_id'])
    if key.startswith(DERIVED_KEY_PREFIX):
        raise ValidationError('请求编号不可使用服务端保留前缀')
    fingerprint = sha256(json.dumps([application.pk, data], ensure_ascii=False,
                                    sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
    if receipt:
        if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint
                or not isinstance(receipt.response, dict) or type(receipt.response.get('admission_id')) is not int):
            raise AdmissionConflict('请求编号已用于其他录取或业务')
        if isinstance(application, RecruitmentReentryApplication):
            admissions = current_readmission_evidence([application.account_id])
        else:
            admissions = original_admission_evidence(application)
        original = admissions.filter(pk=receipt.response['admission_id'], **application_reference(application),
            account_id=application.account_id, admitted_by=actor, assessment_result_id=data['assessment_result_id']).first()
        if original is None:
            raise AdmissionConflict('原录取凭证待核对')
        request._request._business_audit_recorded = True
        return original
    if application.revision != data['revision'] or application.status != ProviderRegistration.Status.PENDING:
        raise AdmissionConflict('申请资料或状态已变化，请刷新后录取')

    evidence = RecruitmentResult.for_current_application(application)
    if isinstance(application, RecruitmentReentryApplication):
        from users.recruitment_readmission import require_current_rule
        require_current_rule(application)
        evidence = evidence.select_for_update()
    assessment = evidence.filter(stage=RecruitmentResult.Stage.ASSESSMENT).first()
    training = evidence.filter(stage=RecruitmentResult.Stage.TRAINING).first()
    now = timezone.now()
    if (assessment is None or assessment.pk != data['assessment_result_id'] or not assessment.passed
            or training is None or not training.passed or assessment.training_result_id != training.pk
            or not application.submitted_at <= training.occurred_at <= assessment.occurred_at <= now
            or assessment.valid_until is None or now >= assessment.valid_until
            or assessment.valid_until != assessment.occurred_at + timedelta(days=application.recruitment_rule.validity_days)):
        raise AdmissionConflict('当前资料缺少配对且仍有效的培训及考核实绩')
    return AdmissionAttempt(assessment.pk, actor, now, key, fingerprint)


def record_admission(request, application, account, attempt):
    if not claim_idempotency_key(account=attempt.actor, request_id=attempt.request_id, scope=SCOPE):
        raise AdmissionConflict('请求编号已用于其他录取或业务')
    admission = RecruitmentAdmission.objects.create(**application_reference(application), account=account,
        business_cycle=account.business_cycle, assessment_result_id=attempt.result_id,
        admitted_by=attempt.actor, admitted_at=attempt.at)
    references = {'application_id': application.pk}
    if admission.reentry_application_id:
        references = {'application_id': application.original_application_id,
                      'reentry_application_id': application.pk, 'retirement_id': application.retirement_id,
                      'position_rule_id': application.recruitment_rule_id}
    AdminAuditLog.objects.create(operator=getattr(request, 'legacy_user', None), operator_account=attempt.actor,
        operator_name=attempt.actor.nickname or attempt.actor.username, method=request.method, path=request.path,
        resource='recruitment-admission', object_id=str(admission.pk), status_code=201,
        request_body={**references, 'revision': application.revision,
                      'account_id': account.pk, 'business_cycle': admission.business_cycle,
                      'assessment_result_id': attempt.result_id})
    IdempotencyKey.objects.filter(account=attempt.actor, request_id=attempt.request_id, scope=SCOPE).update(
        request_fingerprint=attempt.fingerprint, response={'admission_id': admission.pk},
    )
    request._request._business_audit_recorded = True
    return admission_response(admission)
