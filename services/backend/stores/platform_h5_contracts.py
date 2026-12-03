"""Independent platform routes for H5 contracts and receipt recovery."""

from django.db import DatabaseError, IntegrityError, InterfaceError
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt import utils as jwt_utils
from rest_framework_simplejwt.exceptions import TokenError

from console.pagination import ConsolePagination

from . import h5_contracts
from .hosts import is_admin_host
from .platform_accounts import AccountChangeError
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication, account_for_token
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
    def get(self, request, store_slug):
        store = h5_contracts.platform_store(store_slug)
        paginator = ConsolePagination()
        page = paginator.paginate_queryset(h5_contracts.contract_rows(store), request, view=self)
        now = timezone.now()
        response = paginator.get_paginated_response([h5_contracts.contract_summary(row, now) for row in page])
        try:
            actor = account_for_token(request.auth)
            allowed = platform_may(actor, 'stores:manage')
            request.auth.check_exp(current_time=jwt_utils.aware_utcnow())
        except TokenError as exc:
            raise AccountChangeError('平台登录已失效，请重新登录', 401) from exc
        if not allowed:
            raise h5_contracts.H5ContractError('需要平台超级管理员权限', 403, 'PLATFORM_FORBIDDEN')
        return response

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
        store = h5_contracts.platform_store(store_slug)
        result = h5_contracts.read_request(store, client_request_id)
        try:
            brand = h5_contracts.read_platform_brand_receipt(store, client_request_id)
        except h5_contracts.H5ContractError as exc:
            if exc.default_code != 'H5_BRAND_UNAVAILABLE' or result['status'] == 'NOT_FOUND':
                raise
        else:
            if brand is not None:
                if result['status'] != 'NOT_FOUND':
                    raise h5_contracts.H5ContractError(
                        '请求编号同时对应合同和品牌操作，请核对原记录', 409, 'REQUEST_ID_CONFLICT',
                    )
                result = brand
        return Response({'code': 0, 'data': result})


class PlatformH5EntitlementView(PlatformH5ContractBase):
    def get(self, request, store_slug):
        store = h5_contracts.platform_store(store_slug)
        return Response({'code': 0, 'data': h5_contracts.entitlement_for_store(store)})
