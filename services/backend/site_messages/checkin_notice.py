"""Project committed full-attendance facts without repeating the reward."""
import logging

from .delivery import DeliveryDecision, account_matches_cycle, deliver_delivery_record

log = logging.getLogger(__name__)


def deliver(progress_id):
    from club_accounts.models import ClubAccount
    from users.models import CheckinMonthProgress
    from .models import CheckinNoticeDelivery

    hint = CheckinMonthProgress.objects.filter(pk=progress_id, full_attendance_notice_intent=True).values(
        'account_id', 'full_attendance_notice_cycle').first()
    if not hint or not hint['account_id'] or not hint['full_attendance_notice_cycle']:
        return

    def lock_and_get_or_create():
        account = ClubAccount.objects.select_for_update().filter(pk=hint['account_id']).first()
        progress = CheckinMonthProgress.objects.select_for_update().filter(
            pk=progress_id, account_id=hint['account_id'], full_attendance_notice_intent=True,
            full_attendance_notice_cycle=hint['full_attendance_notice_cycle'],
            full_attendance_awarded=True, full_attendance_awarded_at__isnull=False,
        ).first()
        if not progress:
            return None, False, None
        delivery, created = CheckinNoticeDelivery.objects.get_or_create(progress=progress)
        return delivery, created, (account, progress)

    def evaluate(ctx):
        account, progress = ctx
        cycle = progress.full_attendance_notice_cycle
        if not account_matches_cycle(account, cycle, account_type='BOSS'):
            return DeliveryDecision.skip('原签到账号已离店或周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            recipient_id=progress.user_id,
            title='月度全勤奖励已获得',
            preview=f'恭喜获得 {progress.full_attendance_reward_name}',
            detail=progress.full_attendance_notice_detail,
            action_url='/pages/checkin/index',
        )

    # No result is committed on failure; the periodic store scan retries.
    deliver_delivery_record(
        lock_and_get_or_create=lock_and_get_or_create,
        evaluate=evaluate,
        logger=log,
        error_message='签到奖励消息待恢复 progress_id=%s',
        error_args=(progress_id,),
    )
