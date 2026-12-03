"""Store-owned JSAPI checkout, reconciliation and payment notifications."""
from collections.abc import Mapping
from datetime import timedelta
from functools import partial
from urllib.parse import urlsplit

from django.core.exceptions import RequestDataTooBig
from django.db import DatabaseError, InterfaceError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.authentication import ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount, WechatIdentity
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.tokens import account_for_claims
from integrations.wechatpay_callback_headers import MAX_BODY_BYTES, raw_signed_headers
from integrations.wechatpay_gateway import WeChatPayGateway, WeChatPayInputError, WeChatPayOutcomeUnknown, WeChatPayResponseError
from integrations.wechatpay_payment_evidence import parse_payment_notification, payment_from_authenticated_query
from stores.closure import ClosureError, assert_new_activity_allowed, new_activity_allowed
from stores.db import transaction

from .book_write_gate import admit_wallet_write
from .money import convert_coin_units
from .wechat_recharge import RechargeIntentConflict, _validate_request, prepare_recharge
from .wechat_recharge_gateway import MerchantUnavailable, load_merchant
from .wechat_recharge_models import WeChatRechargeIntent
from .wechat_recharge_posting import (
    _posted_funding_lots, _verify_posted, _verify_receipt, record_authenticated_refund,
    register_verified_receipt, verified_refund_observation,
)
from .wechat_recharge_termination import LEASE, expired_submission, record_channel_closure, verified_channel_closure


PAYMENT_WINDOW = timedelta(minutes=15)
MIN_SUBMIT_WINDOW = timedelta(seconds=70)
DESCRIPTION = '门店余额充值'


def _reply(intent, status, *, payment=None):
    data = {'id': intent.pk, 'status': status, 'amount_fen': intent.amount_fen,
            'expires_at': intent.payment_expires_at, 'payment': payment}
    return Response({'code': 0, 'data': data}, status=202 if status == 'PENDING' else 200,
                    headers={'Cache-Control': 'no-store'})


def _buyer_reply(request, response):
    if response.data.get('data', {}).get('status') == 'POSTED':
        # The session may have been revoked while the read was verifying the receipt.
        if not isinstance(request.auth, AccessToken):
            raise AuthenticationFailed('请重新登录后查询原充值')
        try:
            account_for_claims(request.auth)
        except TokenError as exc:
            raise AuthenticationFailed(str(exc)) from exc
        except (DatabaseError, InterfaceError) as exc:
            raise ClubAccountAuthenticationUnavailable() from exc
    return response


def _receipt_reply(intent, *, verify_funding_lot=False):
    receipt = getattr(intent, 'channel_receipt', None)
    if not receipt:
        return _reply(intent, 'PENDING') if verified_refund_observation(intent) else None
    _verify_receipt(receipt)
    if receipt.recharge_id:
        record = _verify_posted(receipt.recharge, receipt)
        if verify_funding_lot:
            _verify_posted_funding_lot(intent, record)
        return _reply(intent, 'POSTED')
    if getattr(receipt, 'closure_refund', None):
        from stores.context import current_store
        from stores.models import StoreClosureNotice
        from .wechat_recharge_closure import verified_closure_refund

        notice = StoreClosureNotice.objects.filter(store=current_store()).first()
        if verified_closure_refund(receipt, notice):
            return _reply(intent, 'REFUNDED')
    if receipt.external_refunds.exists():
        from stores.context import current_store
        from stores.models import StoreClosureNotice
        from .wechat_recharge_external_refunds import external_refund_completed

        notice = StoreClosureNotice.objects.filter(store=current_store()).first()
        return _reply(intent, 'REFUNDED' if external_refund_completed(receipt, notice) else 'PENDING')
    if verified_refund_observation(intent):
        return _reply(intent, 'PENDING')
    return _reply(intent, 'AWAITING_STAFF')


def _current_buyer_intents(account):
    return WeChatRechargeIntent.objects.filter(
        buyer_id=account.pk, buyer__business_cycle=account.business_cycle,
        buyer__account_type=ClubAccount.AccountType.BOSS, buyer__is_active=True, buyer__can_login=True,
        buyer__license_membership_active=True)


def _posted_checkout_reply(request):
    account = request.account
    if not isinstance(request.data, Mapping):
        return None
    key = request.data.get('client_request_id')
    if not isinstance(key, str):
        return None
    intent = _current_buyer_intents(account).select_related('channel_receipt__recharge').filter(
        client_request_id=key, channel_receipt__recharge__isnull=False).first()
    if intent is None:
        return None
    amount = request.data.get('amount_fen')
    _validate_request(account, intent.appid, intent.mchid, amount, key)
    if (intent.buyer_cycle, intent.amount_fen, intent.client_request_id) != (account.business_cycle, amount, key):
        raise RechargeIntentConflict('充值编号已用于其他金额、收款商户或账号周期')
    return _receipt_reply(intent, verify_funding_lot=True)


def _verify_posted_funding_lot(intent, record):
    lot = _posted_funding_lots(intent, record).values_list(
        'coin_units_per_coin', 'remaining', 'gift_remaining').first()
    if lot is None:
        raise RechargeIntentConflict('原微信充值本金批次待核对')
    units, remaining, gift_remaining = lot
    # Approved deferred gifts have their own funding lot.
    credited_gift = 0 if getattr(record, 'gift_approval', None) else record.gift_amount
    try:
        limit = convert_coin_units(record.amount + credited_gift, record.coin_units_per_coin, units)
        gift_limit = convert_coin_units(credited_gift, record.coin_units_per_coin, units)
    except ValueError as exc:
        raise RechargeIntentConflict('原微信充值本金批次金额待核对') from exc
    if remaining > limit or (gift_remaining is not None and gift_remaining > gift_limit):
        raise RechargeIntentConflict('原微信充值本金批次金额待核对')


def _require_original_merchant(intent, protocol):
    if (intent.appid, intent.mchid) != (protocol.app_id, protocol.merchant_id):
        raise MerchantUnavailable('原充值商户配置待核对')


def _query_original(intent, gateway):
    try:
        payload = gateway.query_order(intent.merchant_order_no)
    except WeChatPayResponseError as error:
        if (error.status, error.code) != (404, 'ORDER_NOT_EXIST'):
            raise
        return 'ABSENT'
    state = payload['trade_state']
    if state == 'SUCCESS':
        register_verified_receipt(payment_from_authenticated_query(payload))
    elif state == 'REFUND':
        record_authenticated_refund(intent.pk, payload)
    return state


def _owned_intent(account, pk, *, lock=False):
    rows = WeChatRechargeIntent.objects.filter(buyer_id=account.pk, buyer_cycle=account.business_cycle)
    return get_object_or_404(rows.select_for_update() if lock else rows, pk=pk)


def _checkout_expiry(intent):
    return intent.payment_expires_at or (intent.created_at + PAYMENT_WINDOW).replace(microsecond=0)


def _missing_send_lease(intent):
    return not intent.last_submit_at and bool(intent.prepay_id or intent.notify_url or intent.payment_expires_at)


def _closed_reply(intent):
    if intent.channel_closed_at or intent.channel_close_evidence:
        return _reply(intent, 'CLOSED' if verified_channel_closure(intent) else 'PENDING')


def _pending_for_boss(account):
    rows = WeChatRechargeIntent.objects.filter(buyer=account, buyer_cycle=account.business_cycle).exclude(
        channel_closed_at__isnull=False, channel_receipt__isnull=True, channel_close_evidence='',
        refund_observation='', refund_transaction_id__isnull=True).select_related(
            'channel_receipt__recharge', 'channel_receipt__closure_refund').order_by('-pk')
    for intent in rows.iterator(chunk_size=32):
        try:
            reply = _receipt_reply(intent) or _closed_reply(intent)
        except RechargeIntentConflict:
            reply = None
        if not reply or reply.data['data']['status'] not in ('POSTED', 'REFUNDED', 'CLOSED'):
            return {'id': intent.pk, 'amount_fen': intent.amount_fen, 'client_request_id': intent.client_request_id}
    return None


def staff_recharge_snapshot(intent):
    data = {'id': intent.pk, 'amount_fen': intent.amount_fen, 'buyer_account_no': intent.buyer.account_no,
            'wechat_transaction_id': None, 'paid_fen': None, 'status': 'PENDING'}
    try:
        if reply := _receipt_reply(intent):
            status = reply.data['data']['status']
            receipt = getattr(intent, 'channel_receipt', None)
            return {**data, 'status': 'REVIEW' if status == 'PENDING' else status,
                    'paid_fen': intent.amount_fen if receipt else None,
                    'wechat_transaction_id': receipt.transaction_id if receipt else intent.refund_transaction_id}
    except RechargeIntentConflict:
        return {**data, 'status': 'REVIEW'}
    if verified_channel_closure(intent):
        data['status'] = 'CLOSED'
    elif not intent.last_submit_at and not _missing_send_lease(intent) and not intent.channel_close_evidence:
        data['status'] = 'UNSUBMITTED'
    return data


def _require_current_payer(intent):
    buyer = ClubAccount.objects.select_for_update().filter(
        pk=intent.buyer_id, account_type='BOSS', business_cycle=intent.buyer_cycle,
        is_active=True, can_login=True, license_membership_active=True).first()
    if not buyer or not WechatIdentity.objects.filter(account=buyer, channel='OFFICIAL_H5',
            appid=intent.appid, openid=intent.openid).exists():
        raise RechargeIntentConflict('原付款人的在店周期或微信绑定已变化')


def _checkout_previous_reply(intent):
    return _receipt_reply(intent, verify_funding_lot=True) or _closed_reply(intent)


def _admit_checkout(request, pk, notify_url, enabled):
    intent = _owned_intent(request.account, pk)
    if receipt := _checkout_previous_reply(intent):
        return intent, receipt, False
    if not enabled:
        raise MerchantUnavailable('本店暂不受理新的微信支付')
    with transaction.atomic():
        admit_wallet_write()
        intent = _owned_intent(request.account, pk, lock=True)
        if receipt := _checkout_previous_reply(intent):
            return intent, receipt, False
        if _missing_send_lease(intent):
            return intent, _reply(intent, 'PENDING'), False
        _require_current_payer(intent)
        assert_new_activity_allowed(request.store)
        now = timezone.now()
        expiry = _checkout_expiry(intent)
        if expiry <= now or (not intent.prepay_id and expiry <= now + MIN_SUBMIT_WINDOW):
            return intent, _reply(intent, 'PENDING'), False
        if intent.prepay_id:
            return intent, None, False
        if intent.last_submit_at and intent.last_submit_at + LEASE > now:
            return intent, _reply(intent, 'PENDING'), False
        recovery = intent.last_submit_at is not None
        intent.last_submit_at = now
        intent.notify_url = intent.notify_url or notify_url
        intent.payment_expires_at = expiry
        intent.save(update_fields=['last_submit_at', 'notify_url', 'payment_expires_at'])
        return intent, None, recovery


def _present_checkout(request, intent, protocol):
    intent = _owned_intent(request.account, intent.pk)
    if receipt := _checkout_previous_reply(intent):
        return receipt
    if not intent.prepay_id:
        return _reply(intent, 'PENDING')
    with transaction.atomic():
        admit_wallet_write()
        intent = _owned_intent(request.account, intent.pk, lock=True)
        if receipt := _checkout_previous_reply(intent):
            return receipt
        _require_current_payer(intent)
        assert_new_activity_allowed(request.store)
        if intent.payment_expires_at <= timezone.now():
            return _reply(intent, 'PENDING')
        return _reply(intent, 'PAYABLE', payment=protocol.jsapi_parameters(intent.prepay_id))


class WeChatRechargeCheckoutView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        account = request.account
        if account.account_type != ClubAccount.AccountType.BOSS:
            raise PermissionDenied('仅老板可查询本店充值入口')
        available = linked = False
        try:
            protocol, enabled, _ = load_merchant(request.store)
            available = enabled and account.license_membership_active and new_activity_allowed(request.store)
            linked = WechatIdentity.objects.filter(account=account, channel='OFFICIAL_H5',
                                                   appid=protocol.app_id).exclude(openid='').exists()
        except MerchantUnavailable:
            pass
        return Response({'code': 0, 'data': {'available': available, 'linked': linked, 'account_id': str(account.pk),
            'business_cycle': account.business_cycle, 'pending': _pending_for_boss(account)}},
            headers={'Cache-Control': 'no-store'})

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            raise PermissionDenied('仅老板可发起本店充值')
        try:
            if receipt := _posted_checkout_reply(request):
                return _buyer_reply(request, receipt)
            protocol, enabled, notify_url = load_merchant(request.store)
            if not enabled and not WeChatRechargeIntent.objects.filter(buyer=request.account,
                    client_request_id=request.data.get('client_request_id')).exists():
                raise MerchantUnavailable('本店暂不受理新的微信支付')
            intent = prepare_recharge(request.account, appid=protocol.app_id, mchid=protocol.merchant_id,
                amount_fen=request.data.get('amount_fen'), client_request_id=request.data.get('client_request_id'))
            intent, response, recovery = _admit_checkout(request, intent.pk, notify_url, enabled)
            if response:
                return _buyer_reply(request, response)
            if intent.prepay_id:
                return _buyer_reply(request, _present_checkout(request, intent, protocol))
            gateway = WeChatPayGateway(protocol)
            if recovery and _query_original(intent, gateway) not in ('ABSENT', 'NOTPAY'):
                return _buyer_reply(request, _present_checkout(request, intent, protocol))
            prepay_id = gateway.create_jsapi(intent.merchant_order_no, DESCRIPTION, intent.amount_fen,
                intent.openid, intent.notify_url, time_expire=intent.payment_expires_at)['prepay_id']
            WeChatRechargeIntent.objects.filter(pk=intent.pk, last_submit_at=intent.last_submit_at,
                channel_closed_at__isnull=True, channel_close_evidence='', prepay_id='').update(prepay_id=prepay_id)
            return _buyer_reply(request, _present_checkout(request, intent, protocol))
        except (WeChatPayOutcomeUnknown, WeChatPayResponseError, WeChatPayInputError):
            return _reply(intent, 'PENDING')
        except ClosureError as error:
            return Response({'code': error.status, 'msg': str(error)}, status=error.status)
        except MerchantUnavailable as error:
            return Response({'code': 503, 'msg': str(error)}, status=503)
        except RechargeIntentConflict as error:
            return Response({'code': 409, 'msg': str(error)}, status=409)


def reconcile_wechat_recharge(intent, store, *, authorize_close=None, refresh_unposted=False, verify_funding_lot=False):
    receipt_reply = partial(_receipt_reply, verify_funding_lot=verify_funding_lot)
    try:
        prior = receipt_reply(intent)
        if prior and (not refresh_unposted or prior.data['data']['status'] not in ('AWAITING_STAFF', 'PENDING')):
            return prior
        if not prior and (closed := _closed_reply(intent)):
            if not refresh_unposted or verified_channel_closure(intent):
                return closed
            prior = closed
        if not prior and not intent.last_submit_at:
            if _missing_send_lease(intent):
                return _reply(intent, 'PENDING')
            now = timezone.now()
            if _checkout_expiry(intent) > now:
                return _reply(intent, 'UNSUBMITTED')
            # A local expiry is conclusive only when this original never reserved a send.
            with transaction.atomic():
                intent = WeChatRechargeIntent.objects.select_for_update().get(pk=intent.pk)
                if receipt := receipt_reply(intent) or _closed_reply(intent):
                    return receipt
                if _missing_send_lease(intent):
                    return _reply(intent, 'PENDING')
                if not intent.last_submit_at and not intent.channel_closed_at:
                    if authorize_close is not None:
                        authorize_close()
                    intent.channel_closed_at = now
                    intent.save(update_fields=['channel_closed_at'])
                if intent.channel_closed_at:
                    return _reply(intent, 'CLOSED')
        protocol, _, _ = load_merchant(store)
        _require_original_merchant(intent, protocol)
        gateway = WeChatPayGateway(protocol)
        checked_at = timezone.now()
        state = _query_original(intent, gateway)
        if state in ('SUCCESS', 'REFUND'):
            updated = WeChatRechargeIntent.objects.get(pk=intent.pk)
            return receipt_reply(updated) or _reply(updated, 'PENDING')
        if prior:
            return _reply(intent, 'PENDING')
        now = timezone.now()
        if state == 'NOTPAY' and expired_submission(intent, checked_at):
            if authorize_close is not None:
                authorize_close()
            gateway.close_order(intent.merchant_order_no)
            state = 'CLOSED'
        if (state in ('CLOSED', 'REVOKED')
                or (state == 'ABSENT' and not intent.prepay_id and expired_submission(intent, checked_at))):
            updated = record_channel_closure(intent, state=state, checked_at=checked_at, authorize_close=authorize_close)
            return receipt_reply(updated) or _closed_reply(updated) or _reply(updated, 'PENDING')
        if state in ('NOTPAY', 'ABSENT'):
            updated = WeChatRechargeIntent.objects.get(pk=intent.pk)
            if receipt := receipt_reply(updated) or _closed_reply(updated):
                return receipt
            if (updated.last_submit_at and updated.last_submit_at == intent.last_submit_at
                    and updated.payment_expires_at and updated.payment_expires_at > now):
                if state == 'NOTPAY' and updated.prepay_id:
                    return _reply(updated, 'UNPAID')
                if (not updated.prepay_id and updated.last_submit_at + LEASE <= now
                        and updated.payment_expires_at > now + MIN_SUBMIT_WINDOW):
                    return _reply(updated, 'RETRYABLE')
        return _reply(intent, 'PENDING')
    except (MerchantUnavailable, WeChatPayOutcomeUnknown, WeChatPayResponseError, WeChatPayInputError):
        return _reply(intent, 'PENDING')
    except RechargeIntentConflict as error:
        return Response({'code': 409, 'msg': str(error)}, status=409)


class WeChatRechargeStatusView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request, pk):
        account = request.account
        if account.account_type != ClubAccount.AccountType.BOSS:
            raise PermissionDenied('仅充值老板可查询')
        intent = get_object_or_404(_current_buyer_intents(account), pk=pk, buyer_cycle=account.business_cycle)
        return _buyer_reply(request, reconcile_wechat_recharge(intent, request.store, verify_funding_lot=True))


@csrf_exempt
@require_POST
def wechat_recharge_notification(request):
    try:
        protocol, _, _ = load_merchant(getattr(request, 'store', None))
        if request.GET or 'X-Store-Slug' in request.headers:
            raise ValueError('unexpected callback routing')
        headers, declared_length = raw_signed_headers(request)
        body = request.body
        if not body or len(body) > MAX_BODY_BYTES or (declared_length is not None and declared_length != len(body)):
            raise ValueError('invalid callback body size')
        bundle = parse_payment_notification(protocol.decrypt_notification(headers, body))
        intent = WeChatRechargeIntent.objects.filter(
            merchant_order_no=bundle.verified_payment.merchant_order_no, last_submit_at__isnull=False).first()
        if not intent or urlsplit(intent.notify_url).netloc != request.get_host().lower():
            raise RechargeIntentConflict('本店原充值通知地址待核对')
        _require_original_merchant(intent, protocol)
        register_verified_receipt(bundle)
    except (MerchantUnavailable, DatabaseError):
        return JsonResponse({'code': 'FAIL', 'message': '暂无法登记'}, status=503)
    except (ValueError, RequestDataTooBig, WeChatPayOutcomeUnknown):
        return JsonResponse({'code': 'FAIL', 'message': '微信充值凭证待核对'}, status=400)
    return HttpResponse(status=204)
