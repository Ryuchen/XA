"""Finance instructions and original-number recovery for late WeChat recharge refunds."""
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from django.core import signing
from django.utils import timezone

from engagement.recharge_pricing import lock_recharge_packages
from integrations.wechatpay_gateway import (WeChatPayGateway, WeChatPayInputError, WeChatPayOutcomeUnknown,
    WeChatPayResponseError, validate_refund_reason)
from integrations.wechatpay_payment_evidence import payment_from_authenticated_query
from integrations.wechatpay_refund_evidence import query_refund_evidence, submit_refund_evidence
from stores.context import current_store
from stores.db import transaction
from stores.models import StoreClosureNotice

from . import wechat_recharge_gateway
from .services import DERIVED_KEY_PREFIX
from .wechat_recharge import RechargeIntentConflict
from .wechat_recharge_closure import (
    REFUND_PERMISSION, _late_payment_notice, is_late_payment, register_closure_refund, verified_closure_refund,
)
from .wechat_recharge_models import WeChatRechargeReceipt, WeChatRechargeRefundRequest
from .wechat_recharge_posting import register_verified_receipt


SUBMIT_PERMISSION = 'wechat_recharge_refund:submit'
TERMS_SALT = 'wallet.closure-refund-request.v1'
OBSERVATION_SALT = 'wallet.closure-refund-observation.v1'
SUBMISSION_LEASE = timedelta(seconds=30)
_PREDECESSOR_UNSPECIFIED = object()


def _notice():
    return StoreClosureNotice.objects.filter(store=current_store()).first()


def _terms(request):
    receipt = request.receipt
    return {'store': current_store().slug, 'receipt': receipt.pk, 'trade': receipt.transaction_id,
            'mchid': receipt.intent.mchid, 'appid': receipt.intent.appid, 'amount_fen': receipt.intent.amount_fen,
            'notice': str(request.closure_notice_id), 'reviewer': str(request.finance_account_id),
            'key': request.client_request_id, 'reason': request.reason, 'number': request.merchant_refund_no}


def _verify_terms(request, notice):
    if request.closure_notice_id != notice.pk:
        raise RechargeIntentConflict('退款申请的原公示待核对')
    try:
        valid = signing.loads(request.terms_signature, salt=TERMS_SALT) == _terms(request)
    except signing.BadSignature:
        valid = False
    if not valid:
        raise RechargeIntentConflict('退款申请的原指令待核对')


def _observation(request):
    if not request.channel_observation:
        return {}
    try:
        observed = signing.loads(request.channel_observation, salt=OBSERVATION_SALT)
    except signing.BadSignature as exc:
        raise RechargeIntentConflict('退款渠道状态待核对') from exc
    if observed.get('terms') != request.terms_signature:
        raise RechargeIntentConflict('退款渠道状态不属于原申请')
    return observed


def _latest(receipt):
    return receipt.refund_requests.order_by('-pk').first()


def _check_observation(request, evidence):
    observed = _observation(request)
    if observed and (observed['refund_id'] != evidence.channel_refund_id
            or (observed['status'] == 'CLOSED' and evidence.status != 'CLOSED')):
        raise RechargeIntentConflict('渠道退款凭证出现冲突，须核对')
    return observed


def require_refund_number(receipt, notice, number, *, evidence=None):
    latest = _latest(receipt)
    if latest:
        _verify_terms(latest, notice)
        observed = _observation(latest)
        if (latest.merchant_refund_no != number and (latest.last_send_at or observed)
                and observed.get('status') != 'CLOSED'):
            raise RechargeIntentConflict('退款凭证不属于当前原路退款申请')
    if evidence:
        matching = receipt.refund_requests.filter(merchant_refund_no=number).first()
        if matching:
            _verify_terms(matching, notice)
            _check_observation(matching, evidence)


def _locked_receipt(receipt_id):
    lock_recharge_packages()
    return WeChatRechargeReceipt.objects.select_for_update().get(pk=receipt_id)


def _preceding_request(request):
    return request.receipt.refund_requests.filter(pk__lt=request.pk).order_by('-pk').first()


def _check_predecessor(expected, previous):
    if expected is not _PREDECESSOR_UNSPECIFIED and expected != (previous.merchant_refund_no if previous else None):
        raise RechargeIntentConflict('原退款申请已变化，请重新核对')


def _uses_operating_refunds(receipt, notice):
    intent = receipt.intent
    return (receipt.external_refunds.exists()
            or ((intent.refund_observation or intent.refund_transaction_id)
                and not is_late_payment(intent, receipt.paid_at, notice)))


def refund_progress(receipt, request=None):
    notice = _notice()
    if request is None and _uses_operating_refunds(receipt, notice):
        from .wechat_recharge_external_refunds import external_refund_progress

        return external_refund_progress(receipt, notice)
    notice = _late_payment_notice(receipt, notice)
    completed = verified_closure_refund(receipt, notice)
    if getattr(receipt, 'closure_refund', None) and not completed:
        raise RechargeIntentConflict('原路退款的结清凭证待核对')
    exact_request = request is not None
    request = request or _latest(receipt)
    data = {'receipt_id': receipt.pk, 'amount_fen': receipt.intent.amount_fen,
            'merchant_refund_no': None, 'status': 'READY'}
    if request:
        _verify_terms(request, notice)
        data.update(merchant_refund_no=request.merchant_refund_no,
                    status=_observation(request).get('status', 'PENDING'))
    if completed:
        if exact_request and request.merchant_refund_no != completed.merchant_refund_no:
            if data['status'] != 'CLOSED':
                data['status'] = 'SUPERSEDED'
        else:
            data.update(merchant_refund_no=completed.merchant_refund_no, status='SUCCESS',
                        refunded_at=completed.refunded_at)
    return data


def reserve_refund(receipt_id, *, key, reason, authorize, previous_number=_PREDECESSOR_UNSPECIFIED):
    if key.startswith(DERIVED_KEY_PREFIX):
        raise RechargeIntentConflict('退款请求编号无效')
    try:
        validate_refund_reason(reason)
    except WeChatPayInputError as exc:
        raise RechargeIntentConflict('退款原因须为不超过 80 字节的有效文字') from exc
    with transaction.atomic():
        receipt = _locked_receipt(receipt_id)
        actor = authorize(SUBMIT_PERMISSION)
        notice = _late_payment_notice(receipt, _notice())
        existing = receipt.refund_requests.filter(client_request_id=key).first()
        if existing:
            _verify_terms(existing, notice)
            if existing.reason != reason:
                raise RechargeIntentConflict('同一退款请求编号的确认原因不同')
            if previous_number is not _PREDECESSOR_UNSPECIFIED:
                _check_predecessor(previous_number, _preceding_request(existing))
            return existing
        if getattr(receipt, 'closure_refund', None):
            raise RechargeIntentConflict('该笔收款已有退款凭证，请查看原结果')
        latest = _latest(receipt)
        _check_predecessor(previous_number, latest)
        if latest:
            _verify_terms(latest, notice)
            if _observation(latest).get('status') != 'CLOSED':
                raise RechargeIntentConflict('已有原退款申请，请按原退款号查询')
        request = WeChatRechargeRefundRequest(receipt=receipt, closure_notice_id=notice.pk, finance_account_id=actor.pk,
            client_request_id=key, reason=reason, merchant_refund_no='RCF' + uuid4().hex)
        request.terms_signature = signing.dumps(_terms(request), salt=TERMS_SALT)
        request.save()
        return request


def _replaces_closed(request, notice):
    previous = _preceding_request(request)
    if not previous:
        return False
    _verify_terms(previous, notice)
    return _observation(previous).get('status') == 'CLOSED'


def _claim_send(request, authorize, *, trade_refunding):
    with transaction.atomic():
        receipt = _locked_receipt(request.receipt_id)
        authorize(SUBMIT_PERMISSION)
        notice = _late_payment_notice(receipt, _notice())
        current = _latest(receipt)
        if not current or current.pk != request.pk or getattr(receipt, 'closure_refund', None):
            return False
        _verify_terms(current, notice)
        now = timezone.now()
        if ((trade_refunding and not _replaces_closed(current, notice))
                or _observation(current)
                or current.last_send_at != request.last_send_at
                or (current.last_send_at and current.last_send_at + SUBMISSION_LEASE > now)):
            return False
        current.last_send_at = now
        current.save(update_fields=['last_send_at'])
        return True


def _match_evidence(receipt, number, bundle, *, require_full=True):
    intent = receipt.intent
    evidence = bundle.verified_refund
    if ((evidence.mchid, bundle.appid, evidence.merchant_order_no, evidence.transaction_id, evidence.merchant_refund_no)
            != (intent.mchid, intent.appid, intent.merchant_order_no, receipt.transaction_id, number)
            or evidence.currency != 'CNY' or bundle.channel != 'ORIGINAL'
            or (evidence.total_fen, bundle.payer_total_fen) != (intent.amount_fen,) * 2
            or (require_full and evidence.amount_fen != intent.amount_fen)):
        raise RechargeIntentConflict('渠道查询结果与原退款申请不一致')


def _save_nonterminal_observation(request, evidence):
    previous = _check_observation(request, evidence)
    if previous.get('status') == 'ABNORMAL' and evidence.status == 'PROCESSING':
        return
    request.channel_observation = signing.dumps({'terms': request.terms_signature,
        'refund_id': evidence.channel_refund_id, 'status': evidence.status}, salt=OBSERVATION_SALT)
    request.save(update_fields=['channel_observation'])


def _apply_query(request, bundle, authorize):
    evidence = bundle.verified_refund
    with transaction.atomic():
        receipt = _locked_receipt(request.receipt_id)
        actor = authorize(REFUND_PERMISSION)
        notice = _late_payment_notice(receipt, _notice())
        current = _latest(receipt)
        if not current or current.pk != request.pk:
            raise RechargeIntentConflict('原退款申请已经变更')
        _verify_terms(current, notice)
        _match_evidence(receipt, current.merchant_refund_no, bundle)
        if evidence.status == 'SUCCESS':
            register_closure_refund(receipt.pk, bundle, actor=actor)
        elif not getattr(receipt, 'closure_refund', None):
            _save_nonterminal_observation(current, evidence)


def process_refund(request, *, submit, authorize):
    receipt = request.receipt
    progress = refund_progress(receipt, request)
    has_channel_record = request.last_send_at or _observation(request)
    if progress['status'] in ('SUCCESS', 'CLOSED', 'SUPERSEDED') or (not submit and not has_channel_record):
        return progress
    try:
        intent = receipt.intent
        protocol, _, _ = wechat_recharge_gateway.load_merchant(current_store())
        gateway = WeChatPayGateway(protocol)
        options = {'intent_mchid': intent.mchid, 'intent_appid': intent.appid, 'out_refund_no': request.merchant_refund_no}
        if has_channel_record:
            try:
                evidence = query_refund_evidence(gateway, **options)
            except WeChatPayResponseError as error:
                if (error.status, error.code) != (404, 'RESOURCE_NOT_EXISTS'):
                    raise
            else:
                _apply_query(request, evidence, authorize)
                latest = WeChatRechargeReceipt.objects.get(pk=receipt.pk)
                return refund_progress(latest, WeChatRechargeRefundRequest.objects.get(pk=request.pk))
        may_send = submit and not _observation(request) and (
            not request.last_send_at or request.last_send_at + SUBMISSION_LEASE <= timezone.now())
        if may_send:
            payload = gateway.query_order(intent.merchant_order_no)
            trade_refunding = payload['trade_state'] == 'REFUND'
            # Only an authenticated closed predecessor permits resubmission of an original trade in REFUND.
            if trade_refunding and not _replaces_closed(request, _notice()):
                return refund_progress(WeChatRechargeReceipt.objects.get(pk=receipt.pk), request)
            original = payment_from_authenticated_query(payload, allow_refund_state=trade_refunding)
            if register_verified_receipt(original).pk != receipt.pk:
                raise RechargeIntentConflict('渠道查单与原收款不一致')
            if _claim_send(request, authorize, trade_refunding=trade_refunding):
                authorize(SUBMIT_PERMISSION)
                submit_refund_evidence(gateway, **options, amount_fen=intent.amount_fen,
                    total_fen=intent.amount_fen, transaction_id=receipt.transaction_id, reason=request.reason)
        # Even a successful submission acknowledgement must be reconciled by an authenticated refund query.
    except (WeChatPayInputError, WeChatPayOutcomeUnknown, WeChatPayResponseError):
        pass
    latest = WeChatRechargeReceipt.objects.get(pk=receipt.pk)
    return refund_progress(latest, WeChatRechargeRefundRequest.objects.get(pk=request.pk))


def verify_external_refund(receipt, number, *, authorize):
    notice = _notice()
    if _uses_operating_refunds(receipt, notice):
        from .wechat_recharge_external_refunds import verify_operating_refund

        return verify_operating_refund(receipt, number, authorize=authorize)
    notice = _late_payment_notice(receipt, notice)
    require_refund_number(receipt, notice, number)
    if completed := verified_closure_refund(receipt, notice):
        if completed.merchant_refund_no != number:
            raise RechargeIntentConflict('该笔收款已按其他原退款号结清')
        return refund_progress(receipt)
    intent = receipt.intent
    protocol, _, _ = wechat_recharge_gateway.load_merchant(current_store())
    try:
        bundle = query_refund_evidence(WeChatPayGateway(protocol), intent_mchid=intent.mchid,
                                      intent_appid=intent.appid, out_refund_no=number)
    except (WeChatPayInputError, WeChatPayOutcomeUnknown, WeChatPayResponseError):
        bundle = None
    if not bundle:
        data = refund_progress(receipt)
        data.update(status='PENDING', merchant_refund_no=number)
        return data
    _match_evidence(receipt, number, bundle)
    if bundle.verified_refund.status == 'SUCCESS':
        register_closure_refund(receipt.pk, bundle, actor=authorize(REFUND_PERMISSION))
    else:
        with transaction.atomic():
            receipt = _locked_receipt(receipt.pk)
            actor = authorize(REFUND_PERMISSION)
            notice = _late_payment_notice(receipt, _notice())
            require_refund_number(receipt, notice, number, evidence=bundle.verified_refund)
            if not getattr(receipt, 'closure_refund', None):
                _match_evidence(receipt, number, bundle)
                request = receipt.refund_requests.filter(merchant_refund_no=number).first()
                if not request:
                    key = DERIVED_KEY_PREFIX + 'refund:' + sha256(number.encode()).hexdigest()[:40]
                    request = WeChatRechargeRefundRequest(receipt=receipt, closure_notice_id=notice.pk,
                        finance_account_id=actor.pk, client_request_id=key, reason='核对既有微信退款',
                        merchant_refund_no=number)
                    request.terms_signature = signing.dumps(_terms(request), salt=TERMS_SALT)
                    request.save()
                _save_nonterminal_observation(request, bundle.verified_refund)
                return refund_progress(receipt, request)
    return refund_progress(WeChatRechargeReceipt.objects.get(pk=receipt.pk))
