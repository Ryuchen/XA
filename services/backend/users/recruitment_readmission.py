"""A provider applies again after the existing account re-entry has completed."""

from hashlib import sha256
import json
import re

from django.db import IntegrityError
from django.db.models import F, Prefetch
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from console.models import AdminMembership, AdminRole
from console.permissions import get_account_permissions, is_console_account
from console.recruitment_admission import AdmissionConflict
from engagement.db_conflict import api_lock_conflict
from engagement.models import RetirementAudit
from stores.closure import closure_refusal_response
from stores.context import current_store
from stores.db import transaction
from wallet.models import IdempotencyKey
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .models import ProviderRegistration, RecruitmentAdmission, RecruitmentPosition, RecruitmentResult
from .recruitment_eligibility import current_readmission_evidence
from .recruitment_models import IDENTITY_HASH_PATTERN, POSITION_CODE_PATTERN, RecruitmentReentryApplication


INTAKE_SCOPE = 'recruitment.reentry-intake'


class ReentryInput(serializers.Serializer):
    position_code = serializers.RegexField(r'\A' + POSITION_CODE_PATTERN + r'\Z')
    expected_position_version = serializers.IntegerField(min_value=1, max_value=2147483647)
    client_request_id = serializers.CharField(max_length=64)


def _require_local(principal):
    store = current_store()
    if not store or not principal or principal._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店账号')


def _lock_provider(account_id):
    account = ClubAccount.objects.select_for_update().filter(pk=account_id, account_type=ClubAccount.AccountType.PROVIDER,
        is_active=True, can_login=True, license_membership_active=True).first()
    if account is None:
        raise AdmissionConflict('请先使用本店原陪玩账号完成重新入店')
    return account


def _original_and_retirement(account):
    original = ProviderRegistration.objects.select_for_update().filter(account=account,
        status=ProviderRegistration.Status.APPROVED, recruitment_rule__isnull=False).first()
    if original is None or not re.fullmatch(IDENTITY_HASH_PATTERN, original.id_number_hash):
        raise AdmissionConflict('原招聘申请或本人身份待核对')
    first_admission = RecruitmentAdmission.objects.select_for_update().filter(application=original, account=account,
        admitted_by_id=original.reviewer_id, admitted_at=original.reviewed_at,
        assessment_result__application=original, assessment_result__position_rule_id=original.recruitment_rule_id,
        assessment_result__application_revision=original.revision, assessment_result__identity_hash=original.id_number_hash,
        assessment_result__stage=RecruitmentResult.Stage.ASSESSMENT, assessment_result__passed=True).first()
    retirement = RetirementAudit.objects.select_for_update().filter(account=account,
        business_cycle=account.business_cycle - 2).first()
    snapshot = retirement.snapshot if retirement and isinstance(retirement.snapshot, dict) else {}
    facts, receipt = snapshot.get('facts'), snapshot.get('receipt')
    if (not first_admission or not retirement or first_admission.business_cycle > retirement.business_cycle
            or not first_admission.admitted_at <= retirement.created_at <= timezone.now()
            or not isinstance(facts, dict) or facts.get('account_id') != account.pk
            or facts.get('business_cycle') != retirement.business_cycle
            or not isinstance(receipt, dict) or not receipt.get('request_id')
            or not re.fullmatch(r'[0-9a-f]{64}', str(receipt.get('confirmation_hash', '')))):
        raise AdmissionConflict('原录取和退役周期待核对')
    return original, retirement


def _current_rule(position_id):
    position = RecruitmentPosition.objects.select_for_update().get(pk=position_id)
    rule = position.rules.select_for_update().order_by('-version').first()
    if rule is None or not rule.accepting:
        raise AdmissionConflict('本店岗位已暂停报名')
    return position, rule


def require_current_rule(application):
    _, rule = _current_rule(application.recruitment_rule.position_id)
    if rule.pk != application.recruitment_rule_id:
        raise AdmissionConflict('岗位规则已更新，请本人确认当前规则后重新提交')


def _lock_staff(principal, permissions):
    actor = ClubAccount.objects.select_for_update().filter(pk=principal.pk, business_cycle=principal.business_cycle,
        account_type=ClubAccount.AccountType.STAFF, is_active=True, can_login=True, license_membership_active=True).first()
    if actor is None:
        raise PermissionDenied('本店招聘权限已变化')
    roles = AdminRole.objects.select_for_update().order_by('pk')
    membership = AdminMembership.objects.select_for_update().filter(account=actor, is_active=True).prefetch_related(
        Prefetch('roles', queryset=roles)).first()
    if membership is None:
        raise PermissionDenied('本店招聘权限已变化')
    actor.admin_membership = membership
    if not is_console_account(actor) or not set(permissions).issubset(get_account_permissions(actor)):
        raise PermissionDenied('本店招聘权限已变化')
    return actor


def lock_staff_reentry(request, original_id, application_id, permissions):
    _require_local(request.account)
    target_id = RecruitmentReentryApplication.objects.filter(pk=application_id,
        original_application_id=original_id).values_list('account_id', flat=True).first()
    if target_id is None:
        raise NotFound('本店重入申请不存在')
    account = _lock_provider(target_id)
    original, retirement = _original_and_retirement(account)
    application = RecruitmentReentryApplication.objects.select_for_update().filter(pk=application_id,
        account=account, business_cycle=account.business_cycle, original_application=original,
        original_revision=original.revision, retirement=retirement).first()
    if application is None:
        raise AdmissionConflict('重入申请或账号周期已变化')
    application.original_application = original
    # Rule writers take the position before writing an actor foreign key.
    RecruitmentPosition.objects.select_for_update().get(pk=application.recruitment_rule.position_id)
    actor = _lock_staff(request.account, permissions)
    return application, account, actor


def _application_data(application):
    rule = application.recruitment_rule
    return {'id': application.pk, 'business_cycle': application.business_cycle, 'revision': application.revision,
            'position_code': rule.position.code, 'position_version': rule.version}


def _progress(application, *, staff=False):
    if application is None:
        return None
    status = application.status
    if status == ProviderRegistration.Status.APPROVED and not current_readmission_evidence(
            [application.account_id]).filter(reentry_application=application).exists():
        raise AdmissionConflict('本期录取凭证待核对')
    data = {**_application_data(application), 'status': status}
    results = RecruitmentResult.for_current_application(application)
    for stage in RecruitmentResult.Stage:
        result = results.filter(stage=stage).first()
        item = {'passed': result.passed, 'valid_until': result.valid_until} if result else None
        if staff and item:
            item['id'] = result.pk
        data[stage.value.lower()] = item
    return data


def staff_reentry_progress(request, original_id):
    _require_local(request.account)
    row = RecruitmentReentryApplication.objects.filter(original_application_id=original_id,
        original_application__account_id=F('account_id'), original_application__revision=F('original_revision'),
        original_application__status=ProviderRegistration.Status.APPROVED, business_cycle=F('account__business_cycle'),
        account__is_active=True, account__can_login=True, account__license_membership_active=True).first()
    return Response({'code': 0, 'data': _progress(row, staff=True)}, headers={'Cache-Control': 'no-store'})


class RecruitmentReentryView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def _provider(self, request):
        account = request.account
        _require_local(account)
        if account.account_type != ClubAccount.AccountType.PROVIDER or not account.license_membership_active:
            raise PermissionDenied('请使用当前周期的本店陪玩账号')
        return account

    def get(self, request):
        account = self._provider(request)
        row = RecruitmentReentryApplication.objects.filter(account=account, business_cycle=account.business_cycle,
            business_cycle__exact=F('account__business_cycle'), account__license_membership_active=True).first()
        return Response({'code': 0, 'data': _progress(row)}, headers={'Cache-Control': 'no-store'})

    @api_lock_conflict
    def post(self, request):
        principal = self._provider(request)
        serializer = ReentryInput(data=request.data)
        if not isinstance(request.data, dict) or set(request.data) != set(serializer.fields):
            raise ValidationError('请填写岗位、当前版本和申请编号')
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        key = normalize_request_id(data['client_request_id'])
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('申请编号不可使用服务端保留前缀')
        try:
            with transaction.atomic():
                return self._submit(principal, data, key)
        except IntegrityError:
            raise AdmissionConflict('申请已变化，请查询当前进度') from None

    def _submit(self, principal, data, key):
        account = _lock_provider(principal.pk)
        if account.business_cycle != principal.business_cycle:
            raise AdmissionConflict('账号周期已变化，请重新登录')
        original, retirement = _original_and_retirement(account)
        cycle = account.business_cycle
        digest = sha256(json.dumps([cycle, data], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        receipt = IdempotencyKey.objects.filter(account=account, request_id=key).first()
        application = RecruitmentReentryApplication.objects.select_for_update().filter(account=account,
            business_cycle=cycle).first()
        if receipt:
            if (receipt.scope != INTAKE_SCOPE or receipt.request_fingerprint != digest or not application
                    or not isinstance(receipt.response, dict) or receipt.response.get('id') != application.pk):
                raise AdmissionConflict('申请编号已用于其他请求')
            return Response({'code': 0, 'data': receipt.response}, status=201, headers={'Cache-Control': 'no-store'})
        position, rule = _current_rule(original.recruitment_rule.position_id)
        if position.code != data['position_code'] or rule.version != data['expected_position_version']:
            raise AdmissionConflict('本店原岗位或现行规则版本不匹配')
        if application and (application.status != ProviderRegistration.Status.PENDING or
                application.recruitment_rule_id == rule.pk or application.original_application_id != original.pk
                or application.original_revision != original.revision or application.retirement_id != retirement.pk):
            raise AdmissionConflict('当前周期已有申请，请查询当前进度')
        denied = closure_refusal_response(current_store())
        if denied is not None:
            return denied
        if not claim_idempotency_key(account=account, request_id=key, scope=INTAKE_SCOPE):
            raise AdmissionConflict('申请编号已用于其他请求')
        if application is None:
            application = RecruitmentReentryApplication(account=account, business_cycle=cycle, original_application=original,
                original_revision=original.revision, retirement=retirement, revision=1)
        else:
            application.revision += 1
        application.recruitment_rule = rule
        application.submitted_at = timezone.now()
        application.save()
        response = {**_application_data(application), 'status': ProviderRegistration.Status.PENDING}
        IdempotencyKey.objects.filter(account=account, request_id=key, scope=INTAKE_SCOPE).update(
            request_fingerprint=digest, response=response)
        return Response({'code': 0, 'data': response}, status=201, headers={'Cache-Control': 'no-store'})
