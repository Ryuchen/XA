"""Recruitment eligibility for new business in a provider's current cycle."""
from stores.context import current_database

from .models import ProviderRegistration


MISSING_CURRENT_ADMISSION = '本店招聘录取凭证待核对，请完成当前周期录取'


def recruitment_acceptance_error(account):
    if account is None:
        return ''
    if account._state.db != current_database():
        return MISSING_CURRENT_ADMISSION
    application = ProviderRegistration.objects.filter(account_id=account.pk, recruitment_rule__isnull=False).values(
        'id', 'status', 'recruitment_rule_id', 'recruitment_admission__account_id',
        'recruitment_admission__business_cycle', 'recruitment_admission__assessment_result__application_id',
        'recruitment_admission__assessment_result__position_rule_id',
    ).first()
    if application is None:
        return ''
    if (application['status'] != ProviderRegistration.Status.APPROVED
            or application['recruitment_admission__account_id'] != account.pk
            or application['recruitment_admission__business_cycle'] != account.business_cycle
            or application['recruitment_admission__assessment_result__application_id'] != application['id']
            or application['recruitment_admission__assessment_result__position_rule_id'] != application['recruitment_rule_id']):
        return MISSING_CURRENT_ADMISSION
    return ''
