"""Boss H5 module reads, store purchase applications and standard branding."""

from django.db import DatabaseError, InterfaceError, transaction
from django.urls import path
from rest_framework.response import Response
from rest_framework.views import APIView

from common.compliance import ComplianceUnavailable, ComplianceViolation
from console.permissions import HasConsolePerm, get_account_permissions
from stores import h5_contracts, h5_purchase_applications
from stores.context import current_store, store_context
from stores.platform_accounts import _locked_actor
from stores.platform_h5_contracts import PlatformH5ContractBase

from . import h5_branding


def _result(store, *, can_publish, change=None):
    if change is not None and change.version is None:
        raise h5_contracts.H5ContractError(h5_branding.REVISION_MESSAGE, 409, 'H5_BRAND_VERSION_CONFLICT')
    return Response({'code': 0, 'data': h5_branding.module_contract(store, can_publish=can_publish)})


class H5BrandResponseMixin:
    database_error = ('暂时无法核对本店品牌结果，请查原请求', 'H5_BRAND_UNAVAILABLE')

    def handle_exception(self, exc):
        if isinstance(exc, (DatabaseError, InterfaceError)):
            message, code = self.database_error
            exc = h5_contracts.H5ContractError(message, 503, code)
        response = super().handle_exception(exc)
        if isinstance(exc, (h5_contracts.H5ContractError, h5_contracts.H5EntitlementUnavailable,
                            ComplianceUnavailable, ComplianceViolation)):
            response.data['errorCode'] = exc.default_code
        return response

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response


class StoreH5ModuleBase(H5BrandResponseMixin, APIView):
    permission_classes = [HasConsolePerm]
    default_perm = 'module:view'
    database_error = ('暂时无法核对本店模块结果，请查原请求', 'H5_MODULE_UNAVAILABLE')

    def module_result(self, store, account):
        contract = h5_branding.module_contract(store, can_publish=h5_branding.can_publish_as_staff(account))
        contract['requests'] = h5_purchase_applications.list_applications(store)
        if 'module:manage' in get_account_permissions(account):
            contract['allowed_actions'].append('REQUEST_PURCHASE')
        return Response({'code': 0, 'data': contract})


class StoreH5ModulesView(StoreH5ModuleBase):
    def get(self, request):
        return self.module_result(current_store(), request.account)


class StoreH5PurchaseRequestView(StoreH5ModuleBase):
    default_perm = 'module:manage'

    def post(self, request):
        store = current_store()
        business_cycle = request.auth.get('business_cycle') if request.auth is not None else None
        h5_purchase_applications.submit(store, request.account, request.data, business_cycle=business_cycle)
        return self.module_result(store, request.account)


class StoreH5BrandView(H5BrandResponseMixin, APIView):
    permission_classes = [HasConsolePerm]
    default_perm = h5_branding.PUBLISH_PERMISSIONS

    def post(self, request):
        store = current_store()
        change = h5_branding.publish(request, store)
        return _result(store, can_publish=True, change=change)


class StoreH5ModuleReceiptView(StoreH5ModuleBase):
    def get(self, request, client_request_id):
        receipt = h5_purchase_applications.read_receipt(current_store(), client_request_id)
        return Response({'code': 0, 'data': receipt})


class PlatformH5ModulesView(H5BrandResponseMixin, PlatformH5ContractBase):
    def get(self, request, store_slug):
        store = h5_contracts.platform_store(store_slug)
        with store_context(store):
            contract = h5_branding.module_contract(store, can_publish=True)
            contract['requests'] = h5_purchase_applications.list_applications(store)
            return Response({'code': 0, 'data': contract})


class PlatformH5BrandView(H5BrandResponseMixin, PlatformH5ContractBase):
    def post(self, request, store_slug):
        key = h5_contracts._require_fields(request.data, {'expected_version', 'branding'})
        with transaction.atomic(using='default'):
            actor = _locked_actor(request.auth)
            store = h5_contracts.platform_store(store_slug, lock=True)
            if h5_contracts.read_request(store, key)['status'] != 'NOT_FOUND':
                raise h5_contracts.H5ContractError('请求编号已用于合同操作', 409, 'REQUEST_ID_CONFLICT')
            with store_context(store):
                change = h5_branding.publish(request, store, platform_actor=actor)
        with store_context(store):
            return _result(store, can_publish=True, change=change)


store_urlpatterns = [
    path('', StoreH5ModulesView.as_view()),
    path('requests/', StoreH5PurchaseRequestView.as_view()),
    path('branding/', StoreH5BrandView.as_view()),
    path('receipts/<str:client_request_id>/', StoreH5ModuleReceiptView.as_view()),
]
