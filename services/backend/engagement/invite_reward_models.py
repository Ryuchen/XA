from django.db import models


class InviteRewardRuleVersion(models.Model):
    """Terms published for future payments in this store."""

    effective_at = models.DateTimeField(db_index=True)
    minimum_net_coin_hundredths = models.PositiveBigIntegerField()
    reward_point_hundredths = models.PositiveBigIntegerField()
    request = models.OneToOneField('wallet.IdempotencyKey', on_delete=models.PROTECT, related_name='+')

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(reward_point_hundredths__gt=0), name='invite_rule_positive_reward',
            ),
        ]


class InviteRewardReceipt(models.Model):
    """One posted points award for the original invitation in this store."""

    invitation = models.OneToOneField('wallet.IdempotencyKey', on_delete=models.PROTECT, related_name='invite_reward')
    request = models.OneToOneField('wallet.IdempotencyKey', on_delete=models.PROTECT, related_name='+')
    rule = models.ForeignKey(InviteRewardRuleVersion, on_delete=models.PROTECT)
    payment = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='+', null=True)
    card_payment = models.OneToOneField(
        'wallet.StoreCardOrderPayment', on_delete=models.PROTECT, related_name='+', null=True,
    )
    ledger = models.OneToOneField('engagement.PointLedger', on_delete=models.PROTECT, related_name='+')
    buyer_business_cycle = models.PositiveIntegerField()
    inviter_business_cycle = models.PositiveIntegerField()
    paid_coin_hundredths = models.PositiveBigIntegerField()
    refunded_coin_hundredths = models.PositiveBigIntegerField()
    refund_ids = models.JSONField(default=list)
    earlier_payments = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(paid_coin_hundredths__gt=0,
                                   refunded_coin_hundredths__lte=models.F('paid_coin_hundredths')),
                name='invite_reward_original_amounts',
            ),
            models.CheckConstraint(
                condition=(models.Q(payment__isnull=False, card_payment__isnull=True)
                           | models.Q(payment__isnull=True, card_payment__isnull=False)),
                name='invite_reward_one_original_payment',
            ),
        ]
