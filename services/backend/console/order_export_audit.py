"""Read CSV audit receipts with separate tenant and platform identities."""
from uuid import UUID

from django.db import DatabaseError, InterfaceError
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from club_accounts.authentication import ClubAccountAuthentication, ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.tokens import account_for_claims
from stores.context import current_store
from stores.hosts import STORE_SLUG
from stores.license_audit import restrict_audit_logs
from stores.models import StoreOrderExportAudit
from stores.platform_auth import IsPlatformAuthenticated, PlatformAuthentication, PlatformAuthenticationUnavailable
from stores.platform_permissions import platform_may, require_live_platform_access
from stores.platform_views import admin_origin

from .pagination import ConsolePagination
from .store_roles import ORDER_EXPORT_AUDIT_VIEW, may_read_store_order_export_audit


class OrderExportAuditUnavailable(APIException):
    status_code = 503
    default_detail = '订单导出审计暂不可用，请稍后重试'
    default_code = 'order_export_audit_unavailable'


class OrderExportAuditView(APIView):
    def handle_exception(self, exc):
        if isinstance(exc, (DatabaseError, InterfaceError,
                            ClubAccountAuthenticationUnavailable, PlatformAuthenticationUnavailable)):
            exc = OrderExportAuditUnavailable()
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response

    def audit_page(self, request, queryset, *, allow_store_filter=False):
        params = request.query_params
        allowed = {'page', 'page_size', 'export_id'}
        if allow_store_filter:
            allowed.add('store_slug')
        if set(params) - allowed or any(len(values) != 1 for _, values in params.lists()):
            raise ValidationError('导出审计筛选条件无效')
        if 'store_slug' in params:
            slug = params['store_slug']
            if not STORE_SLUG.fullmatch(slug):
                raise ValidationError('门店标识无效')
            queryset = queryset.filter(store__slug=slug)
        if 'export_id' in params:
            try:
                export_id = UUID(params['export_id'])
            except ValueError as exc:
                raise ValidationError('导出凭证无效') from exc
            queryset = queryset.filter(export_id=export_id)
        pagination = ConsolePagination()
        rows = pagination.paginate_queryset(queryset.select_related('store'), request, view=self)
        return pagination.get_paginated_response([{
            'store_slug': row.store.slug,
            'export_id': str(row.export_id),
            'operator_account_id': str(row.operator_account_id),
            'operator_business_cycle': row.operator_business_cycle,
            'operator_name': row.operator_name,
            'status_code': row.status_code,
            'request_body': row.request_body,
            'created_at': row.created_at,
        } for row in rows])


class StaffOrderExportAuditView(OrderExportAuditView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        store = current_store()
        if (store is None or not admin_origin(request)
                or not may_read_store_order_export_audit(request.account)):
            raise PermissionDenied('无本店订单导出审计权限')
        if request.headers.get('X-Store-Slug') is not None:
            raise ValidationError('导出审计按登录门店查询')
        queryset = StoreOrderExportAudit.objects.filter(store_id=store.pk)
        response = self.audit_page(request, restrict_audit_logs(queryset, use_snapshot=False))
        try:
            if isinstance(request.successful_authenticator, ClubAccountAuthentication):
                account = account_for_claims(request.auth)
            else:
                account = ClubAccount.objects.filter(pk=request.account.pk).first()
            allowed = may_read_store_order_export_audit(account)
        except TokenError as exc:
            raise PermissionDenied('无本店订单导出审计权限') from exc
        if not allowed:
            raise PermissionDenied('无本店订单导出审计权限')
        return response


class PlatformOrderExportAuditView(OrderExportAuditView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]

    def get(self, request):
        if not admin_origin(request) or not platform_may(request.platform_account, ORDER_EXPORT_AUDIT_VIEW):
            raise PermissionDenied('无平台订单导出审计权限')
        response = self.audit_page(request, StoreOrderExportAudit.objects.all(), allow_store_filter=True)
        try:
            require_live_platform_access(request.auth, ORDER_EXPORT_AUDIT_VIEW)
        except PermissionDenied as exc:
            raise PermissionDenied('平台订单导出审计权限已变更') from exc
        return response
