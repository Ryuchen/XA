"""Per-store staff notices for actual provider deposit applications."""
from django.conf import settings
from stores.db import transaction

from .delivery import (
    DeliveryDecision,
    deliver_intent,
    record_intent,
    refresh_sent_messages,
    require_atomic,
)


def enabled():
    return bool(getattr(settings, 'DEPOSIT_APPLICATION_NOTICE_RECOVERY_ENABLED', False))


def record_all(application, *, retry=False):
    require_atomic('押金申请通知须与申请同事务保存')
    from club_accounts.models import ClubAccount
    from console.permissions import get_account_permissions, is_console_account
    from .models import DepositApplicationNotice
    recipients = [row for row in ClubAccount.objects.filter(account_type='STAFF', is_active=True, can_login=True)
                  if is_console_account(row) and 'escort:deposit_refund' in get_account_permissions(row)]
    queued, already_sent = 0, 0
    for account in recipients:
        notice, created = DepositApplicationNotice.objects.get_or_create(
            application=application, account=account, defaults={'business_cycle': account.business_cycle})
        if not created and notice.business_cycle != account.business_cycle:
            if retry:
                continue
            raise ValueError('押金申请通知接收周期不一致')
        if notice.status == 'SENT':
            already_sent += 1
            continue
        if (retry and notice.status == 'SKIPPED'
                and notice.note == '客服账号周期或处理权限已变化'):
            notice.status, notice.note, notice.completed_at = 'PENDING', '', None
            notice.save(update_fields=['status', 'note', 'completed_at'])
        if notice.status == 'PENDING':
            queued += 1
            transaction.on_commit(lambda pk=notice.pk: deliver(pk), robust=True)
    application.notification_state = 'QUEUED' if queued or already_sent else 'NO_STAFF'
    application.save(update_fields=['notification_state'])
    return {'queued': queued, 'already_recorded': already_sent, 'state': application.notification_state}


def record_rejection(application):
    if not transaction.get_connection().in_atomic_block or application.status != 'REJECTED':
        raise RuntimeError('拒绝通知须与申请处理同事务保存')
    from .models import DepositApplicationNotice
    record_intent(
        DepositApplicationNotice,
        lookup={'application': application, 'account_id': application.account_id},
        defaults={'business_cycle': application.business_cycle},
        mismatch_error='申请人通知周期不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(notice_id):
    from club_accounts.models import ClubAccount
    from console.permissions import get_account_permissions, is_console_account
    from wallet.models import DepositRefundApplication
    from .models import DepositApplicationNotice

    def lock_targets(initial):
        application = DepositRefundApplication.objects.select_for_update().filter(pk=initial['application_id']).first()
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        notice = DepositApplicationNotice.objects.select_for_update().filter(pk=notice_id).first()
        return notice, (application, account)

    def evaluate(notice, ctx):
        application, account = ctx
        owner_notice = bool(application and notice.account_id == application.account_id)
        if not application or (owner_notice and application.status != 'REJECTED') or (not owner_notice and application.status != 'PENDING'):
            return DeliveryDecision.skip('申请已处理或取消')
        if (application.profile.account_id != application.account_id
                or application.account.business_cycle != application.business_cycle
                or not application.account.license_membership_active):
            return DeliveryDecision.skip('申请人原业务周期已变化')
        if type(notice.business_cycle) is not int or notice.business_cycle <= 0:
            return DeliveryDecision.review('客服原业务周期待核对')
        if (not account or account.business_cycle != notice.business_cycle
                or (owner_notice and (account.account_type != 'PROVIDER' or not account.license_membership_active))
                or (not owner_notice and (account.account_type != 'STAFF' or not is_console_account(account)
                    or 'escort:deposit_refund' not in get_account_permissions(account)))):
            return DeliveryDecision.skip('客服账号周期或处理权限已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=notice.business_cycle,
            msg_type='SYSTEM',
            title='退押金申请未通过' if owner_notice else '有退押金申请',
            preview='请查看申请处理原因。' if owner_notice else '陪玩提交了退押金申请，请核验资格后处理。',
        )

    deliver_intent(
        notice_id,
        model=DepositApplicationNotice,
        initial_fields=('account_id', 'application_id'),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )


def refresh_delivered(application):
    from .models import DepositApplicationNotice

    def resolve(_notice):
        title = '退押金申请已处理' if application.status == 'REFUNDED' else '退押金申请已结束'
        return title, '请查看申请处理记录。'

    refresh_sent_messages(
        DepositApplicationNotice.objects.filter(application=application, status='SENT', message__isnull=False),
        resolve,
    )
