from django.db import models


class EarlyCompletionRoundsConfirmation(models.Model):
    """One party's confirmed round count for a purchased single-provider order."""

    class Party(models.TextChoices):
        BOSS = 'BOSS', '老板'
        PROVIDER = 'PROVIDER', '陪玩'

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='early_rounds_confirmations')
    assignment = models.ForeignKey('orders.OrderProvider', on_delete=models.PROTECT, related_name='+')
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    party = models.CharField(max_length=8, choices=Party.choices)
    business_cycle = models.PositiveIntegerField()
    purchased_rounds = models.PositiveIntegerField()
    completed_rounds = models.PositiveIntegerField()
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['order', 'party', '-id'], name='early_rounds_confirmation')]
        constraints = [
            models.CheckConstraint(condition=models.Q(party__in=['BOSS', 'PROVIDER'], business_cycle__gt=0,
                completed_rounds__lt=models.F('purchased_rounds')), name='early_rounds_confirmation_valid'),
        ]


class EarlyCompletionHours(models.Model):
    order = models.OneToOneField('orders.Order', on_delete=models.PROTECT, related_name='early_completion_hours')
    reservation = models.ForeignKey('orders.Reservation', on_delete=models.PROTECT, related_name='+')
    assignment = models.ForeignKey('orders.OrderProvider', on_delete=models.PROTECT, related_name='+')
    work_stint = models.ForeignKey('orders.OrderWorkStint', on_delete=models.PROTECT, related_name='+')
    payment = models.ForeignKey('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    purchased_seconds = models.PositiveIntegerField()
    threshold_seconds = models.PositiveSmallIntegerField()
    threshold_version = models.PositiveIntegerField()
    refund = models.OneToOneField('orders.OrderRefund', null=True, blank=True, on_delete=models.PROTECT,
                                  related_name='hourly_completion')
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(purchased_seconds__gte=3600,
                threshold_seconds__gt=0, threshold_seconds__lt=3600), name='early_hours_duration_valid'),
            models.CheckConstraint(condition=models.Q(refund__isnull=True) | models.Q(applied_at__isnull=False),
                                   name='early_hours_refund_after_application'),
        ]


class EarlyCompletionHoursConfirmation(models.Model):
    agreement = models.ForeignKey(EarlyCompletionHours, on_delete=models.PROTECT, related_name='confirmations')
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    party = models.CharField(max_length=8, choices=EarlyCompletionRoundsConfirmation.Party.choices)
    business_cycle = models.PositiveIntegerField()
    actual_seconds = models.PositiveIntegerField()
    confirmed_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=['agreement', 'party', '-id'], name='early_hours_confirmation')]
        constraints = [
            models.CheckConstraint(condition=models.Q(party__in=['BOSS', 'PROVIDER'], business_cycle__gt=0,
                actual_seconds__gt=0), name='early_hours_confirmation_valid'),
        ]
