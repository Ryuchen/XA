"""订单房图片、分段报单凭证的查看权限。"""
from club_accounts.models import ClubAccount
from common.media_access import register_readers
from console.permissions import get_account_permissions, is_console_account


def _console_has(account, permission):
    return is_console_account(account) and permission in get_account_permissions(account)


def read_room_message_image(account, image, application_voice=None):
    from orders.rooms import message_role
    role = message_role(image.message.room.order, account)
    return (role in ('BOSS', 'PROVIDER', 'STAFF')
            or (role == 'FORMER_PROVIDER' and image.message.author_id == account.pk))


def read_segment_report_image(account, image, application_voice=None):
    return (account.account_type == ClubAccount.AccountType.PROVIDER
            and image.report.segment.provider_account_id == account.pk)


def read_segment_report_submission(account, obj, application_voice=None):
    submission = obj.submission if obj._meta.label_lower == 'orders.ordersegmentsubmissionimage' else obj
    if account.account_type == ClubAccount.AccountType.PROVIDER:
        return submission.report.segment.provider_account_id == account.pk
    return _console_has(account, 'report:view')


def read_participation_segment(account, segment, application_voice=None):
    if account.account_type == ClubAccount.AccountType.PROVIDER:
        return segment.provider_account_id == account.pk
    return _console_has(account, 'report:view')


READERS = {
    'orders.orderroommessageimage': read_room_message_image,
    'orders.ordersegmentreportimage': read_segment_report_image,
    'orders.ordersegmentreportsubmission': read_segment_report_submission,
    'orders.ordersegmentsubmissionimage': read_segment_report_submission,
    'orders.orderparticipationsegment': read_participation_segment,
}
register_readers(READERS)