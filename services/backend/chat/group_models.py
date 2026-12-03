from django.db import models
from django.utils import timezone


class StoreUserGroup(models.Model):
    """A user group in the current store's business database."""

    name = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)
    campaigns_enabled = models.BooleanField(default=False)


class StoreUserGroupMember(models.Model):
    """One admission to a group, tied to the account cycle at admission."""

    group = models.ForeignKey(StoreUserGroup, on_delete=models.PROTECT, related_name='memberships')
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    business_cycle = models.PositiveIntegerField()
    account_type = models.CharField(max_length=20)
    joined_at = models.DateTimeField(auto_now_add=True)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['group', 'removed_at', 'account', 'business_cycle'],
                                name='store_group_member_lookup_idx')]
        constraints = [models.CheckConstraint(condition=models.Q(business_cycle__gt=0),
                                              name='store_group_member_cycle_valid')]


class StoreUserGroupChange(models.Model):
    """Original result and operator evidence for an accepted group request."""

    class Action(models.TextChoices):
        CREATE = 'CREATE', '建群'
        ADD = 'ADD', '添加成员'
        REMOVE = 'REMOVE', '移除成员'
        PROMOTE = 'PROMOTE', '发送活动通知'

    group = models.ForeignKey(StoreUserGroup, on_delete=models.PROTECT, related_name='+')
    member = models.ForeignKey(StoreUserGroupMember, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    operator_business_cycle = models.PositiveIntegerField()
    permission = models.CharField(max_length=64)
    client_request_id = models.CharField(max_length=64)
    request_fingerprint = models.CharField(max_length=64)
    action = models.CharField(max_length=7, choices=Action.choices)
    changed = models.BooleanField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['operator', 'client_request_id'], name='store_group_request_unique'),
            models.CheckConstraint(condition=models.Q(operator_business_cycle__gt=0),
                                   name='store_group_operator_cycle_valid'),
            models.CheckConstraint(condition=(models.Q(action__in=['CREATE', 'PROMOTE'],
                                                       member__isnull=True, changed=True)
                                              | models.Q(action__in=['ADD', 'REMOVE'], member__isnull=False)),
                                   name='store_group_change_member_valid'),
        ]


class StoreUserGroupCampaign(models.Model):
    """An accepted notification request bound to one local HOT activity snapshot."""

    operation = models.OneToOneField(StoreUserGroupChange, on_delete=models.PROTECT, related_name='campaign')
    activity_id = models.PositiveBigIntegerField()
    activity_updated_at = models.DateTimeField()


class StoreUserGroupCampaignRecipient(models.Model):
    """One original admission and its durable in-store message result."""

    class SkipReason(models.TextChoices):
        GROUP_DISABLED = 'GROUP_DISABLED', '群宣发已停用'
        ACTIVITY_NOT_AVAILABLE = 'ACTIVITY_NOT_AVAILABLE', '活动已下架或无法读取'
        ACTIVITY_CHANGED = 'ACTIVITY_CHANGED', '活动记录已变化'
        MEMBERSHIP_CHANGED = 'MEMBERSHIP_CHANGED', '群成员或账号周期已变化'

    campaign = models.ForeignKey(StoreUserGroupCampaign, on_delete=models.PROTECT, related_name='recipients')
    member = models.ForeignKey(StoreUserGroupMember, on_delete=models.PROTECT, related_name='+')
    account_id = models.PositiveBigIntegerField()
    message = models.OneToOneField('site_messages.Message', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='+')
    skipped_reason = models.CharField(max_length=24, choices=SkipReason.choices, default='', blank=True)
    last_error = models.CharField(max_length=100, default='', blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['completed_at', 'next_attempt_at', 'id'], name='store_group_campaign_due_idx')]
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'account_id'], name='store_group_campaign_account_unique'),
            models.CheckConstraint(
                condition=(models.Q(completed_at__isnull=True, message__isnull=True, skipped_reason='')
                           | models.Q(completed_at__isnull=False, message__isnull=False, skipped_reason='', last_error='')
                           | (models.Q(completed_at__isnull=False, message__isnull=True, last_error='')
                              & ~models.Q(skipped_reason=''))),
                name='store_group_campaign_result_valid',
            ),
        ]
