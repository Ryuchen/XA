from django.db import models


class WeChatRechargeIntent(models.Model):
    """A store's original JSAPI recharge terms, recorded before contacting WeChat."""

    buyer = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    buyer_cycle = models.PositiveIntegerField()
    client_request_id = models.CharField(max_length=64)
    merchant_order_no = models.CharField(max_length=32, unique=True)
    mchid = models.CharField(max_length=32)
    appid = models.CharField(max_length=32)
    openid = models.CharField(max_length=100)
    amount_fen = models.PositiveIntegerField()
    recharge_quote = models.JSONField()
    points_rate = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['buyer', 'client_request_id'], name='wx_recharge_buyer_request_unique'),
            models.CheckConstraint(condition=models.Q(amount_fen__gt=0), name='wx_recharge_positive_fen'),
        ]
