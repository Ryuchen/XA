"""Store-scoped finance access to original WeChat recharge refunds."""
from django.db import DatabaseError, IntegrityError
from django.db.models import Q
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
from wallet.wechat_recharge_refund_requests import (SUBMIT_PERMISSION, process_refund, refund_progress,
    reserve_refund, verify_external_refund)

from .context import store_context
from .dynamic_database import store_connection_ready
from .models import StoreClosureNotice
from .platform_auth import IsPlatformAuthenticated, PlatformAuthentication, account_for_token
from .platform_permissions import platform_stores_for
from .platform_views import admin_origin, fail


def _list_original_receipts(store, page, scope):
    notice = StoreClosureNotice.objects.filter(store=store).first()
    late = (Q(intent__created_at__lt=notice.started_at, paid_at__gt=notice.started_at)
            if notice else Q(pk__in=[]))
    rows = WeChatRechargeReceipt.objects.filter(recharge__isnull=True)
    if scope == 'OPERATING':
        observed = ~Q(intent__refund_observation='') | Q(intent__refund_transaction_id__isnull=False)
        rows = rows.filter((observed & ~late) | Q(external_refunds__isnull=False)).distinct()
    else:
        rows = rows.filter(late)
    rows = rows.select_related('intent__buyer', 'closure_refund').order_by('-pk')
    results = []
    for receipt in rows[(page - 1) * 30:page * 30]:
        try:
            progress = refund_progress(receipt)
            paid_at, transaction_id = receipt.paid_at, receipt.transaction_id
        except RechargeIntentConflict:
            progress = {'receipt_id': receipt.pk, 'status': 'REVIEW', 'amount_fen': None, 'merchant_refund_no': None}
            paid_at = transaction_id = None
        results.append({**progress, 'intent_id': receipt.intent_id, 'buyer_account_no': receipt.intent.buyer.account_no,
                        'paid_at': paid_at, 'wechat_transaction_id': transaction_id})
    return {'page': page, 'total': rows.count(), 'results': results}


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
                authorize(REFUND_PERMISSION)
                if pk is None:
                    page = serializers.IntegerField(min_value=1, max_value=100000).run_validation(
                        request.query_params.get('page', 1))
                    scope = serializers.ChoiceField(choices=('CLOSURE', 'OPERATING')).run_validation(
                        request.query_params.get('scope', 'CLOSURE'))
                    data = _list_original_receipts(store, page, scope)
                    authorize(REFUND_PERMISSION)
                    return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'no-store'})
                receipt = get_object_or_404(WeChatRechargeReceipt, pk=pk)
                if action == 'SUBMIT':
                    key = serializers.RegexField(regex=r'\A[A-Za-z0-9_.:-]{1,64}\Z').run_validation(
                        request.data.get('client_request_id'))
                    reason = serializers.CharField(min_length=1, max_length=80).run_validation(request.data.get('reason'))
                    terms = {}
                    if 'previous_merchant_refund_no' in request.data:
                        terms['previous_number'] = serializers.RegexField(regex=r'\A[A-Za-z0-9_*@|\-]{1,64}\Z',
                            allow_null=True).run_validation(request.data['previous_merchant_refund_no'])
                    instruction = reserve_refund(receipt.pk, key=key, reason=reason, authorize=authorize, **terms)
                    data = process_refund(instruction, submit=True, authorize=authorize)
                elif action in ('RECONCILE', 'RESUME'):
                    instruction = receipt.refund_requests.order_by('-pk').first()
                    if action == 'RESUME':
                        authorize(SUBMIT_PERMISSION)
                        number = request.data.get('merchant_refund_no')
                        if not instruction or instruction.merchant_refund_no != number:
                            raise RechargeIntentConflict('原退款号已变化，请重新核对原申请')
                    data = (process_refund(instruction, submit=action == 'RESUME', authorize=authorize)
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

    def get(self, request, slug, pk=None):
        return self._handle(request, slug, pk, action=None)

    def post(self, request, slug, pk=None):
        if pk is None:
            return self.http_method_not_allowed(request)
        action = serializers.ChoiceField(choices=('SUBMIT', 'RECONCILE', 'RESUME', 'VERIFY_EXTERNAL')).run_validation(
            request.data.get('action'))
        return self._handle(request, slug, pk, action=action)
