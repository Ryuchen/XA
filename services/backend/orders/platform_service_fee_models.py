from django.db import models


class PlatformServiceFeeAccrual(models.Model):
    """Original store liability for one payment. Amounts are coin hundredths."""

    class Status(models.TextChoices):
        ACCRUED = 'ACCRUED', '已计提'
        NOT_DUE = 'NOT_DUE', '无需计提'
        REVIEW = 'REVIEW', '待核对'

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='platform_service_fees')
    payment = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='platform_service_fee')
    addon_settlement = models.OneToOneField('orders.OrderAddonSettlement', on_delete=models.PROTECT,
                                            related_name='platform_service_fee', null=True, blank=True)
    original_coin_hundredths = models.PositiveBigIntegerField(null=True)
    net_original_coin_hundredths = models.PositiveBigIntegerField(null=True)
    fee_coin_hundredths = models.PositiveBigIntegerField(null=True)
    rate_bps = models.PositiveSmallIntegerField()
    policy_version = models.CharField(max_length=32)
    settled_at = models.DateTimeField()
    license_reference = models.CharField(max_length=36, blank=True)
    license_terms = models.JSONField(default=dict)
    status = models.CharField(max_length=8, choices=Status.choices)
    review_reason = models.CharField(max_length=32, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(
                models.Q(status='ACCRUED', original_coin_hundredths__gt=0,
                         original_coin_hundredths__isnull=False, fee_coin_hundredths__isnull=False, review_reason='')
                & ~models.Q(license_reference='')
                | models.Q(status='REVIEW', fee_coin_hundredths__isnull=True) & ~models.Q(review_reason='')
                | models.Q(status='NOT_DUE', original_coin_hundredths__gt=0,
                           original_coin_hundredths__isnull=False, net_original_coin_hundredths=0,
                           net_original_coin_hundredths__isnull=False, fee_coin_hundredths=0,
                           fee_coin_hundredths__isnull=False, review_reason='', addon_settlement__isnull=False)
            ), name='platform_service_fee_evidence'),
            models.CheckConstraint(condition=(
                models.Q(net_original_coin_hundredths__isnull=True)
                | models.Q(original_coin_hundredths__isnull=False,
                           net_original_coin_hundredths__lte=models.F('original_coin_hundredths'))
            ), name='platform_service_fee_net_basis_valid'),
        ]
