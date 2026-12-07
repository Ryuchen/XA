"""License admission for new pass purchases, separate from existing passes."""
from stores.license_benefits import check_new_benefits
from common.api_envelope import error_response


def status(*, lock=False):
    from .pass_rules import pass_sales_enabled
    try:
        if not pass_sales_enabled(lock=lock):
            return 'DISABLED'
    except ValueError:
        return 'UNKNOWN'
    return check_new_benefits('PROVIDER_PASS')[0]


def refusal(outcome):
    if outcome == 'DISABLED':
        return error_response(403, 'PROVIDER_PASS_SALES_DISABLED', '本店已暂停销售通行证')
    if outcome == 'UNKNOWN':
        return error_response(503, 'LICENSE_UNAVAILABLE', '门店授权状态暂时无法核验，请稍后重试')
    if outcome != 'ALLOW':
        return error_response(403, 'PROVIDER_PASS_LICENSE_DENIED', '门店授权暂不允许购买通行证，请联系平台')
    return None
