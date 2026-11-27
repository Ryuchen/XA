from django.db import models
from django.db.models import F, OuterRef, Q, Subquery


POSITION_CODE_PATTERN = r'[a-z][a-z0-9-]{0,31}'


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


class RecruitmentResult(models.Model):
    """A store examiner's attestation tied to one applicant identity revision."""

    class Stage(models.TextChoices):
        TRAINING = 'TRAINING', '培训'
        ASSESSMENT = 'ASSESSMENT', '考核'

    application = models.ForeignKey('users.ProviderRegistration', on_delete=models.PROTECT,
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
            models.CheckConstraint(condition=(
                Q(stage='TRAINING', training_result__isnull=True, valid_until__isnull=True)
                | Q(stage='ASSESSMENT', training_result__isnull=False, passed=False, valid_until__isnull=True)
                | Q(stage='ASSESSMENT', training_result__isnull=False, passed=True, valid_until__gt=F('occurred_at'),
                    valid_until__isnull=False)
            ), name='recruitment_result_stage'),
        ]

    @classmethod
    def for_current_application(cls, application):
        return cls.objects.filter(application=application, application_revision=application.revision,
                                  position_rule_id=application.recruitment_rule_id,
                                  identity_hash=application.id_number_hash)


class RecruitmentAdmission(models.Model):
    """Initial admission and its original account cycle, written with account creation."""

    application = models.OneToOneField('users.ProviderRegistration', on_delete=models.PROTECT,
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
        ]
