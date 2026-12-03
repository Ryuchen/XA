"""Authorized cross-store view of store service-fee accruals and reversals."""
from django.conf import settings
from django.db import DatabaseError
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from orders.platform_service_fee import COIN_HUNDREDTHS, whole_coins
from orders.platform_service_fee_period import fee_period
from .context import store_context
from .hosts import is_admin_host
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication, account_for_token
from .platform_permissions import platform_may, platform_stores_for, require_live_platform_access


FEE_ACTION = 'platform_service_fee:view'


def _store_identity(store):
    return store.pk, store.slug, store.database_alias, store.initialized_at


def platform_fee_period(account, token, month, *, for_combined_ledger=False):
    """Include stable store identities and directory drift only for the combined ledger."""
    stores = list(platform_stores_for(account, FEE_ACTION).order_by('slug'))
    if not stores and not platform_may(account, FEE_ACTION):
        raise PermissionDenied('无平台服务费查看权限')
    rows = []
    for store in stores:
        row = {'slug': store.slug, 'name': store.name, 'status': 'UNAVAILABLE', 'fees': None}
        if not store.initialized_at:
            row['status'] = 'NOT_INITIALIZED'
        else:
            if for_combined_ledger:
                require_live_platform_access(token, 'platform_ledger:view')
            else:
                require_live_platform_access(token, FEE_ACTION, store_slug=store.slug)
            try:
                with store_context(store):
                    if store.database_alias in settings.DATABASES:
                        row['fees'] = fee_period(month)
                        row['status'] = row['fees']['status']
            except (DatabaseError, ValueError):
                pass
        rows.append(row)

    try:
        actor = account_for_token(token)
    except TokenError as exc:
        raise PermissionDenied('平台服务费查看权限或门店范围已变化') from exc
    current = {_store_identity(store) for store in platform_stores_for(actor, FEE_ACTION)}
    scanned = {_store_identity(store) for store in stores}
    directory_changed = current != scanned
    if ((not current and not platform_may(actor, FEE_ACTION))
            or (directory_changed and not for_combined_ledger)
            or (for_combined_ledger and not platform_may(actor, 'platform_ledger:view'))):
        raise PermissionDenied('平台服务费查看权限或门店范围已变化')
    if directory_changed:
        rows = [row for store, row in zip(stores, rows) if _store_identity(store) in current]

    complete = not directory_changed and all(row['status'] == 'VERIFIED' for row in rows)
    accrued = sum(row['fees']['accrued_coin_hundredths'] for row in rows) if complete else None
    reversed_amount = sum(row['fees']['reversed_coin_hundredths'] for row in rows) if complete else None
    net = accrued - reversed_amount if complete else None
    report = {'month': month.strftime('%Y-%m'), 'status': 'VERIFIED' if complete else 'REVIEW',
            'coin_units_per_coin': COIN_HUNDREDTHS, 'stores': rows,
            'accrued_coin_hundredths': accrued, 'reversed_coin_hundredths': reversed_amount,
            'net_coin_hundredths': net, 'net_coins': whole_coins(net)}
    if for_combined_ledger:
        return report, scanned & current, directory_changed
    return report


class PlatformServiceFeeLedgerView(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]

    def get(self, request):
        from .platform_salary import month_value

        if not is_admin_host(request.get_host()):
            raise PermissionDenied('请在平台管理域查看服务费')
        try:
            month = month_value(request.query_params.get('month'))
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        report = platform_fee_period(request.platform_account, request.auth, month)
        return Response({'code': 0, 'data': report}, headers={'Cache-Control': 'no-store'})
