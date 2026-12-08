"""钱包凭据类图片的查看权限。"""
from club_accounts.models import ClubAccount
from common.media_access import register_readers
from console.permissions import get_account_permissions, is_console_account


def _console_has(account, permission):
    return is_console_account(account) and permission in get_account_permissions(account)


def read_provider_report(account, report, application_voice=None):
    if account.account_type == ClubAccount.AccountType.PROVIDER:
        if report.provider_account_id == account.pk:
            return True
        if report.provider_account_id is None:
            from club_accounts.models import LegacyAccountMap
            if LegacyAccountMap.objects.filter(account=account, legacy_user_id=report.provider_id).exists():
                return True
    # The console report list intentionally excludes drafts.
    if report.status == 'DRAFT':
        return False
    return _console_has(account, 'report:view')


def read_provider_report_image(account, image, application_voice=None):
    return read_provider_report(account, image.report)


def read_recharge_record(account, record, application_voice=None):
    return _console_has(account, 'recharge:view')


def read_cash_deposit_topup(account, topup, application_voice=None):
    return _console_has(account, 'escort:deposit_topup')


def read_store_card_cash_proof(account, proof, application_voice=None):
    from wallet.store_card_cash_proof import may_read_cash_proof
    return may_read_cash_proof(account, proof)


def read_store_card_bank_entry(account, entry, application_voice=None):
    from wallet.store_card_bank import may_read_bank_entry
    return may_read_bank_entry(account, entry)


READERS = {
    'wallet.providerreport': read_provider_report,
    'wallet.providerreportimage': read_provider_report_image,
    'wallet.rechargerecord': read_recharge_record,
    'wallet.cashdeposittopup': read_cash_deposit_topup,
    'wallet.storecardcashproof': read_store_card_cash_proof,
    'wallet.storecardbankentry': read_store_card_bank_entry,
}
register_readers(READERS)