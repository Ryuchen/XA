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
