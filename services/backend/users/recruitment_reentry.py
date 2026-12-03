"""Read-only review of prior recruitment evidence; not an admission decision."""
from datetime import timedelta
from hmac import compare_digest

from django.utils import timezone

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions, is_console_account
from console.recruitment_admission import PERMISSIONS as ADMISSION_PERMISSIONS
from engagement.models import RetirementAudit
from stores.context import current_store
from .models import ProviderRegistration, RecruitmentAdmission, RecruitmentPositionRule, RecruitmentResult


def review_prior_recruitment(account, *, operator, identity_hash, position_code, application_revision):
    """Review original evidence against trusted identity facts for a current store reviewer."""
    store = current_store()
    if not store or any(
        not isinstance(principal, ClubAccount) or principal._state.adding
        or principal._state.db != store.database_alias
        for principal in (account, operator)
    ):
        return 'store_mismatch'
    actor = ClubAccount.objects.filter(pk=operator.pk, business_cycle=operator.business_cycle).first()
    if not is_console_account(actor) or not set(ADMISSION_PERMISSIONS).issubset(get_account_permissions(actor)):
        return 'permission_denied'

    if not ClubAccount.objects.filter(
        pk=account.pk, account_type=ClubAccount.AccountType.PROVIDER,
        business_cycle=account.business_cycle, license_membership_active=False,
        is_active=True, can_login=True,
    ).exists():
        return 'account_cycle_unavailable'

    retirement = RetirementAudit.objects.filter(
        account=account, business_cycle=account.business_cycle - 1,
    ).first()
    if not retirement:
        return 'retirement_missing'
    previous = RecruitmentAdmission.objects.select_related(
        'application__recruitment_rule__position', 'assessment_result__training_result',
    ).filter(account=account, business_cycle=retirement.business_cycle, application__isnull=False).first()
    if not previous:
        return 'evidence_missing'
    application = previous.application
    original = application.recruitment_rule
    if (application.account_id != account.pk or application.status != ProviderRegistration.Status.APPROVED
            or application.revision != application_revision or not application.id_number_hash.isascii()
            or not isinstance(identity_hash, str) or not identity_hash or not identity_hash.isascii()
            or not compare_digest(application.id_number_hash, identity_hash)):
        return 'identity_or_revision_mismatch'
    if application.reviewer_id != previous.admitted_by_id or application.reviewed_at != previous.admitted_at:
        return 'evidence_mismatch'
    if not original or original.position.code != position_code:
        return 'position_mismatch'
    current = RecruitmentPositionRule.current_rules().filter(position_id=original.position_id).first()
    if not current or not current.accepting:
        return 'position_unavailable'
    if ((original.training_standard, original.assessment_standard) !=
            (current.training_standard, current.assessment_standard)):
        return 'standards_changed'

    assessment = previous.assessment_result
    training = assessment.training_result
    pair = ((training, RecruitmentResult.Stage.TRAINING), (assessment, RecruitmentResult.Stage.ASSESSMENT))
    if any(not evidence or evidence.application_id != application.pk or evidence.stage != stage
           or evidence.position_rule_id != original.pk or evidence.application_revision != application_revision
           or not evidence.identity_hash.isascii() or not compare_digest(evidence.identity_hash, identity_hash)
           or not evidence.passed or not evidence.source_reference.strip()
           or not evidence.occurred_at <= evidence.recorded_at <= previous.admitted_at
           for evidence, stage in pair):
        return 'evidence_mismatch'
    now = timezone.now()
    if not (application.submitted_at <= training.occurred_at <= assessment.occurred_at
            <= previous.admitted_at <= retirement.created_at <= now):
        return 'evidence_mismatch'
    expiry = assessment.occurred_at + timedelta(days=original.validity_days)
    if assessment.valid_until != expiry:
        return 'evidence_mismatch'
    if now >= min(expiry, assessment.occurred_at + timedelta(days=current.validity_days)):
        return 'evidence_expired'

    # Historic rows contain no authoritative revocation state. A passing row
    # alone cannot prove it was not revoked; do not return reusable evidence.
    return 'revocation_unverified'
