"""陪玩身份材料与语音样本的查看权限。"""
from django.conf import settings

from club_accounts.models import ClubAccount
from common.media_access import register_readers
from console.permissions import get_account_permissions, is_console_account


def _console_has(account, permission):
    return is_console_account(account) and permission in get_account_permissions(account)


def read_application_voice(account, recording, proof):
    """SA05 试听：老板按报名凭证看、陪玩只看自己的。"""
    if any(type(proof.get(key)) is not int or proof[key] <= 0 for key in ('id', 'application_id', 'order_id')):
        return False
    voice = recording.submissions.filter(pk=proof['id'], application_id=proof['application_id'],
        application__order_id=proof['order_id'], owner_id=recording.owner_id).select_related(
        'application__order', 'owner__escort_profile__user').first()
    if voice is None:
        return False
    application, owner = voice.application, voice.owner
    if owner.pk == application.applicant_id:
        cycle = application.applicant_business_cycle
    elif owner.pk == application.partner_id:
        cycle = application.partner_business_cycle
    else:
        return False
    if account.account_type == ClubAccount.AccountType.PROVIDER:
        return account.pk == owner.pk
    if account.account_type == ClubAccount.AccountType.BOSS:
        if application.order.customer_account_id != account.pk:
            return False
    elif not _console_has(account, 'order:view'):
        return False
    if application.status == 'SELECTED':
        return True
    if (application.status != 'PENDING' or owner.business_cycle != cycle
            or owner.account_type != ClubAccount.AccountType.PROVIDER or not owner.is_active
            or not owner.can_login or not owner.license_membership_active):
        return False
    profile = getattr(owner, 'escort_profile', None)
    if (not profile or not profile.user.is_active or not profile.is_verified
            or (settings.PROVIDER_WECHAT_GATE_ENABLED and profile.wechat_acceptance_error())):
        return False
    from orders.applications import ApplicationError, check_application_intake
    try:
        check_application_intake(application.order)
    except ApplicationError:
        return False
    from users.recruitment_eligibility import recruitment_acceptance_error
    return not recruitment_acceptance_error(owner)


def read_voice_recording(account, recording, application_voice=None):
    if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER) and not account.can_view:
        return False
    if application_voice is not None:
        return read_application_voice(account, recording, application_voice)
    return account.account_type == ClubAccount.AccountType.PROVIDER and recording.owner_id == account.pk


def read_escort_profile(account, profile, application_voice=None):
    if account.account_type == ClubAccount.AccountType.PROVIDER and profile.account_id == account.pk:
        return True
    return _console_has(account, 'escort:view')


def read_provider_registration(account, registration, application_voice=None):
    return _console_has(account, 'registration:view')


READERS = {
    'users.voicerecording': read_voice_recording,
    'users.escortprofile': read_escort_profile,
    'users.providerregistration': read_provider_registration,
}
register_readers(READERS)