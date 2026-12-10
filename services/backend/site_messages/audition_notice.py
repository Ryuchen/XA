"""Recover a committed audition decision notification exactly once."""
import logging

from .delivery import DeliveryDecision, account_matches_cycle, deliver_delivery_record

log = logging.getLogger(__name__)


def deliver(signup_id):
    from audition.models import AuditionSignup
    from club_accounts.models import ClubAccount
    from .models import AuditionNoticeDelivery

    hint = AuditionSignup.objects.filter(pk=signup_id).values('audit_notice_intent').first()
    intent = hint['audit_notice_intent'] if hint else None
    if not isinstance(intent, dict):
        return
    account_id = intent.get('account_id')

    def lock_and_get_or_create():
        account = (ClubAccount.objects.select_for_update().filter(pk=account_id).first()
                   if type(account_id) is int and account_id > 0 else None)
        signup = AuditionSignup.objects.select_for_update().filter(pk=signup_id).first()
        if (not signup or signup.audit_notice_intent != intent or signup.audited_at is None
                or signup.status not in ('APPROVED', 'REJECTED') or signup.status != intent.get('status')):
            return None, False, None
        delivery, created = AuditionNoticeDelivery.objects.get_or_create(signup=signup)
        return delivery, created, (account, signup)

    def evaluate(ctx):
        account, signup = ctx
        cycle = intent.get('business_cycle')
        if (not account_matches_cycle(account, cycle, account_type='PROVIDER')
                or signup.applicant_account_id != account.pk or signup.applicant_business_cycle != cycle
                or signup.applicant_id != intent.get('user_id')):
            return DeliveryDecision.skip('原报名账号已离店、周期变化或来源不可核验')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            recipient_id=signup.applicant_id,
            title=str(intent.get('title', '')),
            preview=str(intent.get('preview', '')),
            detail=str(intent.get('detail', '')),
        )

    deliver_delivery_record(
        lock_and_get_or_create=lock_and_get_or_create,
        evaluate=evaluate,
        logger=log,
        error_message='试音审核通知待恢复 signup_id=%s',
        error_args=(signup_id,),
    )
