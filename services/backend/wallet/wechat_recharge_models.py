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
    notify_url = models.URLField(max_length=300, blank=True)
    payment_expires_at = models.DateTimeField(null=True, blank=True)
    last_submit_at = models.DateTimeField(null=True, blank=True)
    prepay_id = models.CharField(max_length=64, blank=True)
    channel_closed_at = models.DateTimeField(null=True, blank=True)
    channel_close_evidence = models.TextField(blank=True)
    refund_transaction_id = models.CharField(max_length=32, unique=True, null=True, blank=True)
    refund_observation = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['buyer', 'client_request_id'], name='wx_recharge_buyer_request_unique'),
            models.CheckConstraint(condition=models.Q(amount_fen__gt=0), name='wx_recharge_positive_fen'),
        ]


class WeChatRechargeReceipt(models.Model):
    """Verified channel evidence, before any wallet posting by store staff."""

    intent = models.OneToOneField(WeChatRechargeIntent, on_delete=models.PROTECT, related_name='channel_receipt')
    transaction_id = models.CharField(max_length=32, unique=True)
    paid_at = models.DateTimeField()
    notification_id = models.CharField(max_length=36, unique=True, null=True, blank=True)
    evidence_signature = models.TextField()
    recharge = models.OneToOneField('wallet.RechargeRecord', on_delete=models.PROTECT, related_name='wechat_receipt',
                                    null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class WeChatRechargeClosureRefund(models.Model):
    """Authenticated original cash returned for one unposted closure receipt."""

    receipt = models.OneToOneField(WeChatRechargeReceipt, on_delete=models.PROTECT, related_name='closure_refund')
    closure_notice_id = models.UUIDField()
    merchant_refund_no = models.CharField(max_length=64, unique=True)
    channel_refund_id = models.CharField(max_length=32, unique=True)
    amount_fen = models.PositiveIntegerField()
    refunded_at = models.DateTimeField()
    finance_account_id = models.UUIDField()
    evidence_signature = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class WeChatRechargeExternalRefund(models.Model):
    """One independently verified cash return for an unposted recharge."""

    receipt = models.ForeignKey(WeChatRechargeReceipt, on_delete=models.PROTECT, related_name='external_refunds')
    merchant_refund_no = models.CharField(max_length=64, unique=True)
    channel_refund_id = models.CharField(max_length=32, unique=True)
    amount_fen = models.PositiveIntegerField()
    refunded_at = models.DateTimeField()
    finance_account_id = models.UUIDField()
    evidence_signature = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(amount_fen__gt=0),
                                              name='wechat_external_refund_positive')]


class WeChatRechargeRefundRequest(models.Model):
    """A finance instruction and its original merchant refund number."""

    receipt = models.ForeignKey(WeChatRechargeReceipt, on_delete=models.PROTECT, related_name='refund_requests')
    closure_notice_id = models.UUIDField()
    finance_account_id = models.UUIDField()
    client_request_id = models.CharField(max_length=64)
    merchant_refund_no = models.CharField(max_length=64, unique=True)
    reason = models.CharField(max_length=80)
    terms_signature = models.TextField()
    last_send_at = models.DateTimeField(null=True, blank=True)
    channel_observation = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['receipt', 'client_request_id'],
                                                name='wechat_recharge_refund_request_uniq')]
