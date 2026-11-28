from django.db import models
from django.db.models import F, Q

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS


class StaffAuditionGroup(models.Model):
    name = models.CharField(max_length=80, unique=True)
    members = models.ManyToManyField('club_accounts.ClubAccount', related_name='staff_audition_groups')


class StaffAudition(models.Model):
    class Status(models.TextChoices):
        REQUESTED = 'REQUESTED', '等待客服接待'
        OPEN = 'OPEN', '试音报名'
        CONFIRMED = 'CONFIRMED', '等待客服执行'
        EXECUTED = 'EXECUTED', '已派单'
        EXPIRED = 'EXPIRED', '已超时'
        CANCELLED = 'CANCELLED', '已撤回'

    session = models.ForeignKey('chat.ChatSession', on_delete=models.PROTECT)
    boss = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    boss_cycle = models.PositiveIntegerField()
    service = models.ForeignKey('orders.ServiceItem', on_delete=models.PROTECT)
    terms = models.JSONField()
    details = models.JSONField()
    client_request_id = models.CharField(max_length=64)
    group = models.ForeignKey(StaffAuditionGroup, on_delete=models.PROTECT, null=True, related_name='auditions')
    active_group = models.OneToOneField(StaffAuditionGroup, on_delete=models.PROTECT, null=True,
                                       related_name='active_audition')
    opened_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, related_name='+')
    opened_at = models.DateTimeField(null=True)
    executed_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, related_name='+')
    ended_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, related_name='+')
    ended_at = models.DateTimeField(null=True)
    order = models.OneToOneField('orders.Order', on_delete=models.PROTECT, null=True, related_name='staff_audition')
    execution_request_id = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.REQUESTED)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['boss', 'client_request_id'], name='staff_audition_boss_request_once'),
            models.CheckConstraint(condition=(
                Q(status__in=['OPEN', 'CONFIRMED'], active_group_id=F('group_id'), active_group__isnull=False,
                  group__isnull=False)
                | Q(status__in=['REQUESTED', 'EXECUTED', 'EXPIRED', 'CANCELLED'], active_group__isnull=True)
            ), name='staff_audition_active_slot_valid'),
            models.CheckConstraint(condition=(
                Q(status='EXECUTED', order__isnull=False, executed_by__isnull=False, ended_at__isnull=False)
                | (~Q(status='EXECUTED') & Q(order__isnull=True, executed_by__isnull=True))
            ), name='staff_audition_execution_valid'),
        ]
        indexes = [models.Index(fields=['status', 'expires_at'], name='staff_audition_expiry_idx')]


class StaffAuditionCandidate(models.Model):
    audition = models.ForeignKey(StaffAudition, on_delete=models.PROTECT, related_name='candidates')
    lead = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    lead_cycle = models.PositiveIntegerField()
    lead_recording = models.ForeignKey('users.VoiceRecording', on_delete=models.PROTECT, related_name='+')
    partner = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, related_name='+')
    partner_cycle = models.PositiveIntegerField(null=True)
    partner_recording = models.ForeignKey('users.VoiceRecording', on_delete=models.PROTECT, null=True, related_name='+')
    created_at = models.DateTimeField()
    partner_confirmed_at = models.DateTimeField(null=True)
    withdrawn_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['audition', 'lead'], name='staff_audition_candidate_once'),
            models.CheckConstraint(condition=Q(partner__isnull=True) | ~Q(lead_id=F('partner_id')),
                                   name='staff_audition_candidate_distinct'),
        ]

    @property
    def provider_ids(self):
        return [self.lead_id, self.partner_id] if self.partner_id else [self.lead_id]


class StaffAuditionConfirmation(models.Model):
    audition = models.ForeignKey(StaffAudition, on_delete=models.PROTECT, related_name='confirmations')
    candidate = models.ForeignKey(StaffAuditionCandidate, on_delete=models.PROTECT)
    client_request_id = models.CharField(max_length=64)
    token_digest = models.CharField(max_length=64)
    quote = models.JSONField()
    quote_coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, editable=False)
    confirmed_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['audition', 'client_request_id'], name='staff_audition_confirmation_once'),
            models.CheckConstraint(condition=Q(quote_coin_units_per_coin__in=(LEGACY_COIN_UNITS, COIN_HUNDREDTHS)),
                                   name='staff_audition_quote_coin_unit_valid'),
        ]
