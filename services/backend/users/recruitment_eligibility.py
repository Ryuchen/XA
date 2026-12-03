"""Recruitment eligibility for new business in a provider's current cycle."""
from django.db.models import F

from stores.context import current_database

from .models import ProviderRegistration, RecruitmentAdmission, RecruitmentResult
from .recruitment_models import IDENTITY_HASH_PATTERN, identity_hash_hex


MISSING_CURRENT_ADMISSION = '本店招聘录取凭证待核对，请完成当前周期录取'


def _applications():
    return ProviderRegistration.objects.filter(recruitment_rule__isnull=False).values(
        'id', 'account_id', 'status', 'recruitment_rule_id', 'recruitment_admission__account_id',
        'recruitment_admission__business_cycle', 'recruitment_admission__assessment_result__application_id',
        'recruitment_admission__assessment_result__position_rule_id',
    )


def _acceptance_error(account, application):
    if application is None:
        return ''
    if (application['status'] != ProviderRegistration.Status.APPROVED
            or application['recruitment_admission__account_id'] != account.pk
            or application['recruitment_admission__business_cycle'] != account.business_cycle
            or application['recruitment_admission__assessment_result__application_id'] != application['id']
            or application['recruitment_admission__assessment_result__position_rule_id'] != application['recruitment_rule_id']):
        return MISSING_CURRENT_ADMISSION
    return ''


def _current_admissions(account_ids):
    return RecruitmentAdmission.objects.filter(account_id__in=account_ids, business_cycle=F('account__business_cycle'))


def _with_original_assessment(admissions, original_hash):
    return admissions.alias(
        assessment_identity_hex=identity_hash_hex('assessment_result__identity_hash'),
        original_identity_hex=identity_hash_hex(original_hash),
    ).filter(
        assessment_identity_hex=F('original_identity_hex'),
        assessment_result__stage=RecruitmentResult.Stage.ASSESSMENT, assessment_result__passed=True,
        **{f'{original_hash}__regex': rf'\A{IDENTITY_HASH_PATTERN}\Z'},
    )


def original_admission_evidence(application):
    admissions = RecruitmentAdmission.objects.filter(
        application=application, account_id=application.account_id,
        application__status=ProviderRegistration.Status.APPROVED,
        admitted_by_id=application.reviewer_id, admitted_at=application.reviewed_at,
        assessment_result__application=application,
        assessment_result__position_rule_id=application.recruitment_rule_id,
        assessment_result__application_revision=application.revision,
    )
    return _with_original_assessment(admissions, 'application__id_number_hash')


def current_readmission_evidence(account_ids):
    admissions = _current_admissions(account_ids).filter(reentry_application__isnull=False,
        account_id=F('reentry_application__account_id'), business_cycle=F('reentry_application__business_cycle'),
        reentry_application__original_application__account_id=F('account_id'),
        reentry_application__original_application__status=ProviderRegistration.Status.APPROVED,
        reentry_application__original_application__revision=F('reentry_application__original_revision'),
        assessment_result__reentry_application_id=F('reentry_application_id'),
        assessment_result__position_rule_id=F('reentry_application__recruitment_rule_id'),
        assessment_result__application_revision=F('reentry_application__revision'),
    )
    return _with_original_assessment(admissions, 'reentry_application__original_application__id_number_hash')


def recruitment_acceptance_error(account):
    if account is None:
        return ''
    if account._state.db != current_database():
        return MISSING_CURRENT_ADMISSION
    application = _applications().filter(account_id=account.pk).first()
    if application is None and _current_admissions([account.pk]).filter(business_cycle=account.business_cycle).exists():
        return MISSING_CURRENT_ADMISSION
    error = _acceptance_error(account, application)
    if error and current_readmission_evidence([account.pk]).filter(business_cycle=account.business_cycle).exists():
        return ''
    return error


def roster_recruitment_errors(accounts):
    database = current_database()
    local_ids = [account.pk for account in accounts if account._state.db == database]
    by_account = {row['account_id']: row for row in _applications().filter(account_id__in=local_ids).order_by()}
    errors = {account.pk: _acceptance_error(account, by_account.get(account.pk))
            if account._state.db == database else MISSING_CURRENT_ADMISSION for account in accounts}
    pending = {account.pk: account.business_cycle for account in accounts
               if account._state.db == database and errors[account.pk]}
    if pending:
        for account_id, cycle in current_readmission_evidence(pending).values_list('account_id', 'business_cycle'):
            if pending[account_id] == cycle:
                errors[account_id] = ''
    # A recorded admission still identifies a recruited account if its application link is missing.
    missing = {account.pk: account.business_cycle for account in accounts
               if account._state.db == database and account.pk not in by_account}
    for account_id, cycle in _current_admissions(missing).values_list('account_id', 'business_cycle'):
        if missing[account_id] == cycle:
            errors[account_id] = MISSING_CURRENT_ADMISSION
    return errors
