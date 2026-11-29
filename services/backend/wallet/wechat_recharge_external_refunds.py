"""Read and verify original-channel cash returns for unposted recharges."""
from datetime import UTC, timedelta

from django.core import signing
from django.db.models import Q
from django.utils import timezone

from engagement.recharge_pricing import lock_recharge_packages
from integrations.wechatpay_gateway import (
    WeChatPayGateway, WeChatPayInputError, WeChatPayOutcomeUnknown, WeChatPayResponseError,
)
from integrations.wechatpay_refund_evidence import query_refund_evidence
from stores.closure import _notice_valid
from stores.context import current_store
from stores.db import transaction
from stores.models import StoreClosureNotice

from . import wechat_recharge_gateway
from .models import RechargeRecord
from .recharge_receipts import receipt_key
from .wechat_recharge import RechargeIntentConflict
from .wechat_recharge_closure import REFUND_PERMISSION
from .wechat_recharge_models import (
    WeChatRechargeClosureRefund, WeChatRechargeExternalRefund, WeChatRechargeReceipt, WeChatRechargeRefundRequest,
)
from .wechat_recharge_posting import _verify_receipt, verified_refund_observation


SALT = 'wallet.wechat-recharge-external-refund.v1'


def _original_observation(receipt, notice):
    intent = receipt.intent
    if notice and (not _notice_valid(notice) or receipt.paid_at >= notice.started_at):
        raise RechargeIntentConflict('原收款与闭店时点待核对，请按适用流程处理')
    observation = verified_refund_observation(intent)
    if not observation or intent.refund_transaction_id not in (None, receipt.transaction_id):
        raise RechargeIntentConflict('原充值尚缺本店微信转入退款凭证')
    _verify_receipt(receipt)
    if (receipt.recharge_id or receipt.refund_requests.exists() or hasattr(receipt, 'closure_refund')
            or RechargeRecord.objects.filter(Q(receipt_key=receipt_key(receipt.transaction_id))
                                              | Q(trade_no__iexact=receipt.transaction_id)).exists()):
        raise RechargeIntentConflict('原收款已有入账或闭店退款记录，请核对原凭证')
    return observation


def _facts(row, receipt, observation):
    return {'store': current_store().slug, 'receipt': receipt.pk, 'payment_evidence': receipt.evidence_signature,
            'observed_at': observation['checked_at'], 'merchant_refund_no': row.merchant_refund_no,
            'channel_refund_id': row.channel_refund_id, 'amount_fen': row.amount_fen,
            'refunded_at': row.refunded_at.astimezone(UTC).isoformat(), 'finance_account_id': str(row.finance_account_id)}


def _verified_rows(receipt, notice):
    observation = _original_observation(receipt, notice)
    rows = list(receipt.external_refunds.order_by('pk'))
    try:
        if any(row.amount_fen <= 0 or not receipt.paid_at <= row.refunded_at <= row.created_at + timedelta(minutes=5)
               or signing.loads(row.evidence_signature, salt=SALT) != _facts(row, receipt, observation)
               for row in rows) or sum(row.amount_fen for row in rows) > receipt.intent.amount_fen:
            raise RechargeIntentConflict('原外部退款累计金额或凭证待核对')
    except signing.BadSignature as exc:
        raise RechargeIntentConflict('原外部退款凭证待核对') from exc
    return observation, rows


def external_refund_completed(receipt, notice):
    if not receipt.external_refunds.exists():
        return False
    _, rows = _verified_rows(receipt, notice)
    return sum(row.amount_fen for row in rows) == receipt.intent.amount_fen


def _progress(receipt, rows, number):
    amount = receipt.intent.amount_fen
    returned = sum(row.amount_fen for row in rows)
    matched = next((row for row in reversed(rows) if number is None or row.merchant_refund_no == number), None)
    return {'receipt_id': receipt.pk, 'amount_fen': amount, 'refunded_fen': returned, 'remaining_fen': amount - returned,
            'status': 'SUCCESS' if returned == amount else 'PENDING', 'can_submit': False,
            'merchant_refund_no': number or (matched.merchant_refund_no if matched else None),
            'refund_fen': matched.amount_fen if matched else None, 'refunded_at': matched.refunded_at if matched else None}


def external_refund_progress(receipt, notice):
    _, rows = _verified_rows(receipt, notice)
    return _progress(receipt, rows, None)


def verify_operating_refund(receipt, number, *, authorize):
    from .wechat_recharge_refund_requests import _match_evidence

    store = current_store()
    notice = StoreClosureNotice.objects.filter(store=store).first()
    _, rows = _verified_rows(receipt, notice)
    if any(row.merchant_refund_no == number for row in rows):
        authorize(REFUND_PERMISSION)
        return _progress(receipt, rows, number)
    intent = receipt.intent
    if sum(row.amount_fen for row in rows) == intent.amount_fen:
        raise RechargeIntentConflict('原收款已全额结清，请按已登记的退款号核对')
    protocol, _, _ = wechat_recharge_gateway.load_merchant(store)
    try:
        bundle = query_refund_evidence(WeChatPayGateway(protocol), intent_mchid=intent.mchid,
                                      intent_appid=intent.appid, out_refund_no=number)
    except (WeChatPayInputError, WeChatPayOutcomeUnknown, WeChatPayResponseError):
        bundle = None

    with transaction.atomic():
        lock_recharge_packages()
        receipt = WeChatRechargeReceipt.objects.select_for_update().get(pk=receipt.pk)
        actor = authorize(REFUND_PERMISSION)
        notice = StoreClosureNotice.objects.filter(store=store).first()
        observation, rows = _verified_rows(receipt, notice)
        existing = next((row for row in rows if row.merchant_refund_no == number), None)
        if not existing and sum(row.amount_fen for row in rows) == receipt.intent.amount_fen:
            raise RechargeIntentConflict('原收款已全额结清，请按已登记的退款号核对')
        if not bundle:
            return _progress(receipt, rows, number)
        _match_evidence(receipt, number, bundle, require_full=False)
        refund = bundle.verified_refund
        if existing and existing.channel_refund_id != refund.channel_refund_id:
            raise RechargeIntentConflict('该退款号的原凭证与新查询不一致')
        if refund.status != 'SUCCESS':
            return _progress(receipt, rows, number)
        if (refund.amount_fen != bundle.payer_refund_fen or bundle.discount_refund_fen or not refund.success_at
                or not receipt.paid_at <= refund.success_at <= timezone.now() + timedelta(minutes=5)):
            raise RechargeIntentConflict('须核对该笔微信实收的原路人民币实退')
        if existing:
            if (existing.amount_fen, existing.refunded_at) != (refund.amount_fen, refund.success_at):
                raise RechargeIntentConflict('该退款号的原凭证与新查询不一致')
            return _progress(receipt, rows, number)
        if (sum(row.amount_fen for row in rows) + refund.amount_fen > receipt.intent.amount_fen
                or WeChatRechargeClosureRefund.objects.filter(Q(merchant_refund_no=number)
                                                              | Q(channel_refund_id=refund.channel_refund_id)).exists()
                or WeChatRechargeRefundRequest.objects.filter(merchant_refund_no=number).exists()):
            raise RechargeIntentConflict('累计实退超过原收款或该退款号已有其他归属')
        row = WeChatRechargeExternalRefund(receipt=receipt, merchant_refund_no=number,
            channel_refund_id=refund.channel_refund_id, amount_fen=refund.amount_fen, refunded_at=refund.success_at,
            finance_account_id=actor.pk)
        row.evidence_signature = signing.dumps(_facts(row, receipt, observation), salt=SALT)
        row.save()
        return _progress(receipt, [*rows, row], number)
