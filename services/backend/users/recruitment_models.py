from django.db import models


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
