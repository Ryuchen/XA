"""Store-scoped finance access to a late recharge's original WeChat refund."""
from django.db import DatabaseError, IntegrityError
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from wallet.wechat_recharge import RechargeIntentConflict
from wallet.wechat_recharge_closure import REFUND_PERMISSION
from wallet.wechat_recharge_gateway import MerchantUnavailable
from wallet.wechat_recharge_models import WeChatRechargeReceipt
from wallet.wechat_recharge_refund_requests import (process_refund, refund_progress,
    reserve_refund, verify_external_refund)

from .context import store_context
from .dynamic_database import store_connection_ready
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication, account_for_token
from .platform_permissions import platform_stores_for
from .platform_views import admin_origin, fail


class PlatformWeChatRechargeRefundView(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]

    def _handle(self, request, slug, pk, *, action):
        if not admin_origin(request):
            raise PermissionDenied('平台财务请从管理后台入口访问')
        store = platform_stores_for(request.platform_account, REFUND_PERMISSION).filter(slug=slug).first()
        if not store:
            return fail('门店不存在或无权核对退款', 404, 'WECHAT_RECHARGE_STORE_NOT_AUTHORIZED')
        if not store_connection_ready(store):
            return fail('门店数据暂不可用', 503, 'WECHAT_RECHARGE_REFUND_UNAVAILABLE')

        def authorize(permission):
            try:
                actor = account_for_token(request.auth)
            except TokenError as exc:
                raise AuthenticationFailed('平台登录已失效，请重新登录') from exc
            if not platform_stores_for(actor, permission).filter(pk=store.pk, slug=store.slug,
                    database_alias=store.database_alias, initialized_at=store.initialized_at).exists():
                raise PermissionDenied('原门店退款的财务授权已变化')
            return actor

        try:
            with store_context(store):
                receipt = get_object_or_404(WeChatRechargeReceipt, pk=pk)
                authorize(REFUND_PERMISSION)
                if action == 'SUBMIT':
                    key = serializers.RegexField(regex=r'\A[A-Za-z0-9_.:-]{1,64}\Z').run_validation(
                        request.data.get('client_request_id'))
                    reason = serializers.CharField(min_length=1, max_length=80).run_validation(request.data.get('reason'))
                    instruction = reserve_refund(receipt.pk, key=key, reason=reason, authorize=authorize)
                    data = process_refund(instruction, submit=True, authorize=authorize)
                elif action == 'RECONCILE':
                    instruction = receipt.refund_requests.order_by('-pk').first()
                    data = (process_refund(instruction, submit=False, authorize=authorize)
                            if instruction else refund_progress(receipt))
                elif action == 'VERIFY_EXTERNAL':
                    number = serializers.RegexField(regex=r'\A[A-Za-z0-9_*@|\-]{1,64}\Z').run_validation(
                        request.data.get('merchant_refund_no'))
                    data = verify_external_refund(receipt, number, authorize=authorize)
                else:
                    data = refund_progress(receipt)
        except RechargeIntentConflict as exc:
            return fail(str(exc), 409, 'WECHAT_RECHARGE_REFUND_NEEDS_REVIEW')
        except IntegrityError:
            return fail('退款申请编号冲突，请按原号核对', 409, 'WECHAT_RECHARGE_REFUND_CONFLICT')
        except (DatabaseError, MerchantUnavailable):
            return fail('渠道结果暂不可核对，请保留原请求号', 503, 'WECHAT_RECHARGE_REFUND_UNAVAILABLE')
        return Response({'code': 0, 'data': data}, status=202 if action and data['status'] == 'PENDING' else 200,
                        headers={'Cache-Control': 'no-store'})

    def get(self, request, slug, pk):
        return self._handle(request, slug, pk, action=None)

    def post(self, request, slug, pk):
        action = serializers.ChoiceField(choices=('SUBMIT', 'RECONCILE', 'VERIFY_EXTERNAL')).run_validation(
            request.data.get('action'))
        return self._handle(request, slug, pk, action=action)
