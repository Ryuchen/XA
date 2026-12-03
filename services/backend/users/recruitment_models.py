import re

from django.db import models
from django.db.models import F, OuterRef, Q, Subquery


POSITION_CODE_PATTERN = r'[a-z][a-z0-9-]{0,31}'
IDENTITY_HASH_PATTERN = r'[0-9a-f]{64}'


def identity_hash_hex(expression):
    # HEX encodes the stored bytes as uppercase ASCII on both MySQL and SQLite.
    return models.Func(expression, function='HEX', output_field=models.CharField())


class RecruitmentPosition(models.Model):
    """Stable identity for a position in the current store."""

    code = models.SlugField(max_length=32, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)


class RecruitmentPositionRule(models.Model):
    """Terms of one recruitment position as configured by the store."""

    position = models.ForeignKey(RecruitmentPosition, on_delete=models.PROTECT, related_name='rules')
    version = models.PositiveIntegerField()
    title = models.CharField(max_length=80)
    training_standard = models.TextField()
    assessment_standard = models.TextField()
    validity_days = models.PositiveSmallIntegerField()
    accepting = models.BooleanField()
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['position', 'version'], name='recruitment_position_rule_version'),
            models.CheckConstraint(condition=models.Q(version__gt=0, validity_days__gt=0),
                                   name='recruitment_position_rule_positive'),
        ]

    @classmethod
    def current_rules(cls):
        latest = cls.objects.filter(position_id=OuterRef('position_id')).order_by('-version')
        return cls.objects.filter(pk=Subquery(latest.values('pk')[:1]))


class RecruitmentReentryApplication(models.Model):
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    business_cycle = models.PositiveIntegerField()
    original_application = models.ForeignKey('users.ProviderRegistration', on_delete=models.PROTECT, related_name='+')
    original_revision = models.PositiveIntegerField()
    retirement = models.OneToOneField('engagement.RetirementAudit', on_delete=models.PROTECT, related_name='+')
    recruitment_rule = models.ForeignKey(RecruitmentPositionRule, on_delete=models.PROTECT, related_name='+')
    revision = models.PositiveIntegerField()
    submitted_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['account', 'business_cycle'], name='recruitment_reentry_cycle'),
        ]

    @property
    def id_number_hash(self):
        return self.original_application.id_number_hash

    @property
    def status(self):
        return 'APPROVED' if hasattr(self, 'recruitment_admission') else 'PENDING'


def application_reference(application):
    if isinstance(application, RecruitmentReentryApplication):
        return {'reentry_application': application}
    return {'application': application}


class RecruitmentResult(models.Model):
    """A store examiner's attestation tied to one applicant identity revision."""

    class Stage(models.TextChoices):
        TRAINING = 'TRAINING', '培训'
        ASSESSMENT = 'ASSESSMENT', '考核'

    application = models.ForeignKey('users.ProviderRegistration', null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='recruitment_results')
    reentry_application = models.ForeignKey(RecruitmentReentryApplication, null=True, blank=True, on_delete=models.PROTECT,
                                            related_name='recruitment_results')
    position_rule = models.ForeignKey(RecruitmentPositionRule, on_delete=models.PROTECT, related_name='+')
    application_revision = models.PositiveIntegerField()
    identity_hash = models.CharField(max_length=64)
    stage = models.CharField(max_length=12, choices=Stage.choices)
    passed = models.BooleanField()
    source_reference = models.CharField(max_length=128)
    training_result = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    occurred_at = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-occurred_at', '-id']
        indexes = [models.Index(fields=['application', 'application_revision', 'stage', '-occurred_at'],
                                name='recruitment_result_lookup')]
        constraints = [
            models.UniqueConstraint(fields=['application', 'application_revision', 'stage', 'source_reference'],
                                    name='recruitment_result_source'),
            models.UniqueConstraint(fields=['reentry_application', 'application_revision', 'stage', 'source_reference'],
                                    name='recruitment_reentry_result_source'),
            models.CheckConstraint(condition=(Q(application__isnull=False, reentry_application__isnull=True)
                | Q(application__isnull=True, reentry_application__isnull=False)), name='recruitment_result_one_application'),
            models.CheckConstraint(condition=(
                Q(stage='TRAINING', training_result__isnull=True, valid_until__isnull=True)
                | Q(stage='ASSESSMENT', training_result__isnull=False, passed=False, valid_until__isnull=True)
                | Q(stage='ASSESSMENT', training_result__isnull=False, passed=True, valid_until__gt=F('occurred_at'),
                    valid_until__isnull=False)
            ), name='recruitment_result_stage'),
        ]

    @classmethod
    def for_current_application(cls, application):
        digest = application.id_number_hash
        if not re.fullmatch(IDENTITY_HASH_PATTERN, digest):
            return cls.objects.none()
        return cls.objects.alias(evidence_identity_hex=identity_hash_hex('identity_hash')).filter(
            **application_reference(application), application_revision=application.revision,
            position_rule_id=application.recruitment_rule_id,
            evidence_identity_hex=identity_hash_hex(models.Value(digest)),
        )


class RecruitmentAdmission(models.Model):
    """Admission for one account cycle and its corresponding application."""

    application = models.OneToOneField('users.ProviderRegistration', null=True, blank=True, on_delete=models.PROTECT,
                                      related_name='recruitment_admission')
    reentry_application = models.OneToOneField(RecruitmentReentryApplication, null=True, blank=True, on_delete=models.PROTECT,
                                               related_name='recruitment_admission')
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    business_cycle = models.PositiveIntegerField()
    assessment_result = models.ForeignKey(RecruitmentResult, on_delete=models.PROTECT, related_name='+')
    admitted_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    admitted_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['account', 'business_cycle'], name='recruitment_admission_cycle'),
            models.CheckConstraint(condition=Q(business_cycle__gt=0), name='recruitment_admission_cycle_positive'),
            models.CheckConstraint(condition=(Q(application__isnull=False, reentry_application__isnull=True)
                | Q(application__isnull=True, reentry_application__isnull=False)), name='recruitment_admission_one_application'),
        ]
