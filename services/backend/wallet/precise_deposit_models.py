from django.db import models


class PreciseEarningsDeposit(models.Model):
    """An ordinary income deduction and its original deposit target in hundredths."""

    income_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
                                               related_name='precise_earnings_deposit')
    provider_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    store_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    profile = models.ForeignKey('users.EscortProfile', on_delete=models.PROTECT, related_name='precise_earnings_deposits')
    account_business_cycle = models.PositiveIntegerField()
    income_percent = models.PositiveSmallIntegerField()
    deposit_required = models.PositiveBigIntegerField()
    paid_before = models.PositiveBigIntegerField()
    paid_after = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(account_business_cycle__gt=0, income_percent__range=(1, 100),
                                   paid_after__gt=models.F('paid_before'), paid_after__lte=models.F('deposit_required')),
                name='precise_earnings_deposit_amounts_valid',
            ),
        ]
