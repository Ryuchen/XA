from django.db import models
from .money import COIN_UNIT_CHOICES, LEGACY_COIN_UNITS


class DepositRefundApplication(models.Model):
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    profile = models.ForeignKey('users.EscortProfile', on_delete=models.PROTECT, related_name='+')
    business_cycle = models.PositiveIntegerField()
    request_id = models.CharField(max_length=64)
    amount = models.PositiveBigIntegerField()
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    note = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=12, default='PENDING')
    eligible_at = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    refund_transaction = models.OneToOneField('wallet.Transaction', null=True, blank=True,
        on_delete=models.PROTECT, related_name='+')
    processing_request = models.OneToOneField('wallet.IdempotencyKey', null=True, blank=True,
        on_delete=models.PROTECT, related_name='+')
    operator = models.ForeignKey('club_accounts.ClubAccount', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    resolution = models.CharField(max_length=255, blank=True, default='')
    processed_at = models.DateTimeField(null=True, blank=True)
    notification_state = models.CharField(max_length=12, default='PENDING')
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def has_processing_evidence(self):
        return any((self.processing_request_id, self.refund_transaction_id, self.operator_id,
                    self.processed_at, self.resolution))

    class Meta:
        constraints = [models.UniqueConstraint(fields=['account', 'request_id'], name='deposit_application_request_unique'),
                       models.CheckConstraint(condition=models.Q(amount__gt=0), name='deposit_application_amount_positive'),
                       models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]),
                                              name='deposit_application_coin_unit_valid'),
                       models.CheckConstraint(condition=models.Q(status__in=['PENDING', 'REFUNDED', 'REJECTED', 'CANCELLED']),
                                              name='deposit_application_status_valid')]
