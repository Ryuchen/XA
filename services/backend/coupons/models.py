from django.conf import settings
from django.core.validators import MaxValueValidator
from django.db import models
from django.utils import timezone


class Coupon(models.Model):
    """优惠券模板（俱乐部发放的券种）。"""

    class DiscountType(models.TextChoices):
        THRESHOLD = 'THRESHOLD', '满减'
        DIRECT = 'DIRECT', '无门槛'
        RATE = 'RATE', '折扣/服务券'
        QUALIFICATION = 'QUALIFICATION', '套餐资格券'

    name = models.CharField(max_length=100, verbose_name='券名称')
    discount_type = models.CharField(
        max_length=20,
        choices=DiscountType.choices,
        default=DiscountType.THRESHOLD,
        verbose_name='类型',
    )
    threshold = models.IntegerField(default=0, verbose_name='使用门槛（浪花账务值）')
    amount = models.IntegerField(verbose_name='面额（浪花账务值）')
    discount_rate = models.PositiveSmallIntegerField(default=100, validators=[MaxValueValidator(100)])
    scope = models.CharField(max_length=20, default='ALL', choices=[('ALL','通用'),('COMPANION','陪玩'),('SAFE_BOX','33 安全箱'),('EXPERIENCE','68 体验单')])
    scope_variant = models.CharField(max_length=60, blank=True, default='')
    # None 保留历史范围；列表为发券时的套餐快照，空列表明确不可核销。
    service_ids = models.JSONField(null=True, blank=True, default=None)
    limit_units = models.PositiveSmallIntegerField(default=0)
    is_public = models.BooleanField(default=True)
    grant_key = models.CharField(max_length=160, null=True, blank=True, unique=True, editable=False)
    valid_to = models.DateTimeField(null=True, blank=True, verbose_name='有效期至（空为永久）')
    max_discount = models.PositiveIntegerField(default=0, help_text='单张优惠上限，0为不另设上限')
    experience_kind = models.CharField(max_length=16, blank=True, default='', choices=[('', '普通优惠券'), ('NEW_VALUE', '新客超值资格'), ('DAILY_VALUE', '每日超值资格')])
    platform = models.CharField(max_length=10, blank=True, default='', choices=[('', '端手游共用'), ('PC', '端游'), ('MOBILE', '手游')])
    total_qty = models.PositiveIntegerField(default=0, verbose_name='发放总量（0为不限）')
    claimed_qty = models.PositiveIntegerField(default=0, verbose_name='已领取数量')
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='是否启用')
    sort_order = models.PositiveIntegerField(default=0, verbose_name='排序')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '优惠券'
        verbose_name_plural = '优惠券'
        ordering = ['sort_order', '-created_at']
        indexes = [
            models.Index(
                fields=['is_active', 'valid_to', 'sort_order'],
                name='coupon_claimable_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(threshold__gte=0),
                name='coupon_threshold_nonnegative',
            ),
            models.CheckConstraint(
                condition=(models.Q(discount_type='QUALIFICATION', amount=0)
                           | models.Q(discount_type='RATE', amount__gte=0)
                           | models.Q(discount_type__in=['THRESHOLD', 'DIRECT'], amount__gt=0)),
                name='coupon_amount_positive',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(total_qty=0)
                    | models.Q(claimed_qty__lte=models.F('total_qty'))
                ),
                name='coupon_claimed_qty_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(discount_type__in=['THRESHOLD', 'DIRECT', 'RATE', 'QUALIFICATION']),
                name='coupon_discount_type_valid',
            ),
            models.CheckConstraint(condition=models.Q(discount_rate__lte=100), name='coupon_rate_valid'),
        ]

    def __str__(self):
        return self.name

    @property
    def is_claimable(self):
        if not self.is_active or not self.is_public:
            return False
        if self.discount_type == self.DiscountType.QUALIFICATION and not self.service_ids:
            return False
        if self.valid_to and self.valid_to <= timezone.now():
            return False
        if self.total_qty and self.claimed_qty >= self.total_qty:
            return False
        return True


class UserCoupon(models.Model):
    """用户领取的优惠券记录。"""

    class Status(models.TextChoices):
        UNUSED = 'UNUSED', '未使用'
        USED = 'USED', '已使用'
        EXPIRED = 'EXPIRED', '已过期'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='coupons',
        null=True,
        blank=True,
    )
    account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='coupons',
    )
    coupon = models.ForeignKey(
        Coupon,
        on_delete=models.CASCADE,
        related_name='user_coupons',
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UNUSED,
        db_index=True,
        verbose_name='状态',
    )
    order = models.ForeignKey(
        'orders.Order',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='used_coupons',
    )
    business_cycle = models.PositiveIntegerField(default=1, editable=False)
    claim_period = models.CharField(max_length=10, default='ONCE', editable=False)
    claim_key = models.CharField(max_length=160, null=True, blank=True, unique=True, editable=False)
    expires_at = models.DateTimeField(null=True, blank=True, editable=False)
    claimed_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)
    # 核销时冻结；后续修改券模板不能改变已用资格的退款政策。
    restore_on_refund = models.BooleanField(default=True, editable=False)
    # Kept under its historical field name; grade changes preserve issued terms.
    vip_terms_locked_by_downgrade = models.BooleanField(default=False, editable=False)

    class Meta:
        verbose_name = '用户优惠券'
        verbose_name_plural = '用户优惠券'
        unique_together = ('user', 'coupon', 'business_cycle', 'claim_period')
        ordering = ['-claimed_at']
        constraints = [
            models.UniqueConstraint(
                fields=['account', 'coupon', 'business_cycle', 'claim_period'],
                name='uniq_account_coupon',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['UNUSED', 'USED', 'EXPIRED']),
                name='user_coupon_status_valid',
            ),
        ]
        indexes = [
            models.Index(
                fields=['account', 'status', '-claimed_at'],
                name='user_coupon_account_idx',
            ),
        ]

    def __str__(self):
        return f'{self.account_id or self.user_id} - {self.coupon.name}'

    @property
    def is_usable(self):
        if self.status != self.Status.UNUSED:
            return False
        deadline = self.expires_at or self.coupon.valid_to
        return (self.coupon.is_active and (deadline is None or deadline > timezone.now())
                and (not self.account_id or self.business_cycle == self.account.business_cycle))

    @property
    def valid_to(self):
        return self.expires_at or self.coupon.valid_to

    @property
    def availability_status(self):
        """Display the same current availability enforced during purchase."""
        if self.status != self.Status.UNUSED:
            return self.status
        if self.valid_to and self.valid_to <= timezone.now():
            return 'EXPIRED'
        if not self.coupon.is_active:
            return 'DISABLED'
        if self.account_id and self.business_cycle != self.account.business_cycle:
            return 'PREVIOUS_CYCLE'
        return self.Status.UNUSED


class SharedHourlyCouponPayment(models.Model):
    """The redeemed threshold coupon and both seat allocations at reservation payment."""

    payment = models.OneToOneField('wallet.Transaction', primary_key=True, on_delete=models.PROTECT,
                                   related_name='shared_hourly_coupon')
    coupon = models.ForeignKey(UserCoupon, on_delete=models.PROTECT, related_name='+')
    signed_terms = models.TextField(editable=False)


class VipMonthlyCutover(models.Model):
    """Store-local one-time boundary; there is deliberately no edit API."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    activated_at = models.DateTimeField()
    platform_actor_id = models.CharField(max_length=64)
    operation_id = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='vip_monthly_cutover_singleton')]


class VipMonthlyCouponGrant(models.Model):
    """One store-local issuance decision per account, cycle and month."""
    class Source(models.TextChoices):
        SYSTEM = 'SYSTEM', '系统发放'
        LEGACY = 'LEGACY', '历史已发券'

    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                related_name='vip_monthly_coupon_grants')
    business_cycle = models.PositiveIntegerField()
    month = models.DateField()
    source = models.CharField(max_length=12, choices=Source.choices)
    # Snapshot IDs, not foreign keys: deleting a tier must not erase an issuance.
    tier_id_snapshot = models.PositiveBigIntegerField(null=True, blank=True)
    tier_level_snapshot = models.PositiveSmallIntegerField(null=True, blank=True)
    issued_count = models.PositiveIntegerField()
    issued_discount = models.PositiveSmallIntegerField(null=True, blank=True)
    terms_frozen = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['account', 'business_cycle', 'month'], name='uniq_vip_monthly_grant'),
            models.CheckConstraint(condition=models.Q(source__in=['SYSTEM', 'LEGACY']), name='vip_monthly_grant_source'),
            models.CheckConstraint(condition=models.Q(issued_discount__isnull=True) | models.Q(issued_discount__lte=100),
                                   name='vip_monthly_grant_discount'),
        ]
