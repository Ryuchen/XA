"""Use the current store's H5 entitlement to admit a boss's new business."""
from functools import wraps

from django.conf import settings
from rest_framework.response import Response

from club_accounts.models import ClubAccount
from stores.context import current_store


class H5OrderAdmissionDenied(Exception):
    def __init__(self, status_code, error_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


def require_h5_order_entitlement(account):
    if (account is None or account.account_type != ClubAccount.AccountType.BOSS
            or not getattr(settings, 'H5_ORDER_ENTITLEMENT_ENABLED', True)):
        return
    from stores.h5_contracts import H5EntitlementUnavailable, entitlement_for_store
    try:
        entitlement = entitlement_for_store(current_store())
    except H5EntitlementUnavailable as exc:
        raise H5OrderAdmissionDenied(exc.status_code, exc.default_code, str(exc.detail)) from exc
    if entitlement['can_create_order'] is not True:
        raise H5OrderAdmissionDenied(403, 'H5_ORDER_NOT_ALLOWED', '本店暂未开放自主下单，请联系门店客服')


def h5_order_entitlement_response(view):
    """Translate a refusal after rolling back any in-progress store transaction."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except H5OrderAdmissionDenied as exc:
            return Response({'code': exc.status_code, 'errorCode': exc.error_code, 'msg': str(exc)},
                            status=exc.status_code)
    return wrapped
