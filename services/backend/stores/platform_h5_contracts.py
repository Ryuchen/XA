"""Independent platform routes for H5 contracts and receipt recovery."""

from django.db import DatabaseError, IntegrityError, InterfaceError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import h5_contracts
from .hosts import is_admin_host
from .platform_accounts import AccountChangeError
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication
from .platform_permissions import platform_may


class PlatformH5ContractBase(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not is_admin_host(request.get_host()) or not platform_may(request.platform_account, 'stores:manage'):
            raise h5_contracts.H5ContractError('需要平台超级管理员权限', 403, 'PLATFORM_FORBIDDEN')

    def handle_exception(self, exc):
        if isinstance(exc, (h5_contracts.H5ContractError, h5_contracts.H5EntitlementUnavailable)):
            status, code, message = exc.status_code, exc.default_code, str(exc.detail)
        elif isinstance(exc, AccountChangeError):
            status, code, message = exc.status, 'PLATFORM_AUTHORITY_CHANGED', str(exc)
        elif isinstance(exc, IntegrityError):
            status, code, message = 409, 'H5_CONTRACT_CONFLICT', '合同或凭证已登记，请核对原记录'
        elif isinstance(exc, (DatabaseError, InterfaceError)):
            status, code, message = 503, 'H5_CONTRACT_UNAVAILABLE', 'H5 合同服务暂不可用，请核对原请求'
        else:
            return super().handle_exception(exc)
        return Response({'code': status, 'errorCode': code, 'msg': message}, status=status)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response


class PlatformH5QuoteView(PlatformH5ContractBase):
    def post(self, request, store_slug):
        result, created = h5_contracts.record_quote(request.auth, store_slug, request.data)
        return Response({'code': 0, 'data': result}, status=201 if created else 200)


class PlatformH5ContractView(PlatformH5ContractBase):
    def get(self, request, store_slug, contract_id):
        store = h5_contracts.platform_store(store_slug)
        return Response({'code': 0, 'data': h5_contracts.read_contract(store, contract_id)})


class PlatformH5PaymentView(PlatformH5ContractBase):
    def post(self, request, store_slug, contract_id):
        result, created = h5_contracts.verify_payment(request.auth, store_slug, contract_id, request.data)
        return Response({'code': 0, 'data': result}, status=201 if created else 200)


class PlatformH5RequestReceiptView(PlatformH5ContractBase):
    def get(self, request, store_slug, client_request_id):
        from engagement.h5_branding import PLATFORM_ACCOUNT, read_receipt
        from .context import store_context

        store = h5_contracts.platform_store(store_slug)
        result = h5_contracts.read_request(store, client_request_id)
        if store.initialized_at is not None:
            try:
                with store_context(store):
                    brand = read_receipt(store, client_request_id, actor_type=PLATFORM_ACCOUNT)
            except (DatabaseError, InterfaceError, ValueError) as exc:
                if result['status'] == 'NOT_FOUND':
                    raise h5_contracts.H5ContractError(
                        '暂时无法核对本店品牌回执', 503, 'H5_BRAND_UNAVAILABLE',
                    ) from exc
            else:
                if brand['status'] != 'NOT_FOUND':
                    if result['status'] != 'NOT_FOUND':
                        raise h5_contracts.H5ContractError('请求编号同时对应合同和品牌操作', 409, 'REQUEST_ID_CONFLICT')
                    result = brand
        return Response({'code': 0, 'data': result})


class PlatformH5EntitlementView(PlatformH5ContractBase):
    def get(self, request, store_slug):
        store = h5_contracts.platform_store(store_slug)
        return Response({'code': 0, 'data': h5_contracts.entitlement_for_store(store)})
