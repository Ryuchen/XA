"""Verify a late closure payment was returned through its original WeChat transaction."""
from datetime import timedelta, timezone as datetime_timezone

from django.core import signing
from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone

from engagement.recharge_pricing import lock_recharge_packages
from integrations.wechatpay_refund_evidence import RefundEvidenceBundle
from stores.closure import _notice_valid
from stores.context import current_store
from stores.db import transaction
from stores.models import StoreClosureNotice
from stores.platform_permissions import platform_may

from .models import RechargeRecord
from .recharge_receipts import receipt_key
from .wechat_recharge import RechargeIntentConflict
from .wechat_recharge_models import WeChatRechargeClosureRefund, WeChatRechargeExternalRefund, WeChatRechargeReceipt
from .wechat_recharge_posting import _verify_receipt


REFUND_SALT = 'wallet.wechat-recharge-closure-refund.v1'
REFUND_PERMISSION = 'wechat_recharge_refund:verify'


def is_late_payment(intent, paid_at, notice):
    return bool(notice and _notice_valid(notice) and intent.created_at < notice.started_at < paid_at)


def _late_payment_notice(receipt, notice):
    if receipt.recharge_id or not is_late_payment(receipt.intent, receipt.paid_at, notice) or receipt.external_refunds.exists():
        raise RechargeIntentConflict('原收款不符合闭店后实收且未入账的条件')
    _verify_receipt(receipt, require_created_at=True)
    key = receipt_key(receipt.transaction_id)
    if RechargeRecord.objects.filter(Q(receipt_key=key) | Q(trade_no__iexact=receipt.transaction_id)).exists():
        raise RechargeIntentConflict('原收款已有钱包记录，须按该笔凭证核对')
    return notice


def _refund_facts(receipt, notice, row):
    return {'store': current_store().slug, 'receipt': receipt.pk, 'trade': receipt.transaction_id,
            'notice': str(row.closure_notice_id), 'merchant_refund_no': row.merchant_refund_no,
            'notice_started_at': notice.started_at.astimezone(datetime_timezone.utc).isoformat(),
            'intent_created_at': receipt.intent.created_at.astimezone(datetime_timezone.utc).isoformat(),
            'channel_refund_id': row.channel_refund_id, 'finance_account_id': str(row.finance_account_id),
            'amount_fen': row.amount_fen, 'channel': 'ORIGINAL',
            'refunded_at': row.refunded_at.astimezone(datetime_timezone.utc).isoformat()}


def verified_closure_refund(receipt, notice):
    row = getattr(receipt, 'closure_refund', None)
    if not row:
        return None
    try:
        notice = _late_payment_notice(receipt, notice)
        valid = (row.closure_notice_id == notice.pk and row.amount_fen == receipt.intent.amount_fen
                 and row.refunded_at >= receipt.paid_at
                 and signing.loads(row.evidence_signature, salt=REFUND_SALT) == _refund_facts(receipt, notice, row))
    except (signing.BadSignature, ValueError):
        return None
    return row if valid else None


def register_closure_refund(receipt_id, bundle, *, actor):
    store = current_store()
    if not store or not platform_may(actor, REFUND_PERMISSION, store_slug=store.slug):
        raise RechargeIntentConflict('仅获本店授权的平台财务可核对原路退款')
    if not isinstance(bundle, RefundEvidenceBundle):
        raise RechargeIntentConflict('缺少原微信退款查单凭证')
    refund = bundle.verified_refund
    try:
        with transaction.atomic():
            lock_recharge_packages()
            receipt = WeChatRechargeReceipt.objects.select_for_update().filter(pk=receipt_id).first()
            if not receipt or not platform_may(actor, REFUND_PERMISSION, store_slug=store.slug):
                raise RechargeIntentConflict('原收款或财务授权待核对')
            notice = _late_payment_notice(receipt, StoreClosureNotice.objects.filter(store_id=store.pk).first())
            intent = receipt.intent
            from .wechat_recharge_refund_requests import require_refund_number
            require_refund_number(receipt, notice, refund.merchant_refund_no, evidence=refund)
            if WeChatRechargeExternalRefund.objects.filter(Q(merchant_refund_no=refund.merchant_refund_no)
                                                          | Q(channel_refund_id=refund.channel_refund_id)).exists():
                raise RechargeIntentConflict('该微信退款号已用于另一笔收款')
            if (refund.status != 'SUCCESS' or bundle.channel != 'ORIGINAL' or refund.currency != 'CNY'
                    or bundle.appid != intent.appid
                    or (refund.mchid, refund.merchant_order_no, refund.transaction_id)
                       != (intent.mchid, intent.merchant_order_no, receipt.transaction_id)
                    or (refund.amount_fen, refund.total_fen, bundle.payer_total_fen, bundle.payer_refund_fen)
                       != (intent.amount_fen,) * 4
                    or bundle.discount_refund_fen != 0 or not refund.success_at
                    or not receipt.paid_at <= refund.success_at <= timezone.now() + timedelta(minutes=5)):
                raise RechargeIntentConflict('须核对该笔微信实收的原路全额退款成功凭证')
            facts = {'merchant_refund_no': refund.merchant_refund_no, 'channel_refund_id': refund.channel_refund_id,
                     'amount_fen': refund.amount_fen, 'refunded_at': refund.success_at}
            if getattr(receipt, 'closure_refund', None):
                original = verified_closure_refund(receipt, notice)
                if original and all(getattr(original, field) == value for field, value in facts.items()):
                    return original
                raise RechargeIntentConflict('该收款已有退款凭证，内容不同或原证待核对')
            row = WeChatRechargeClosureRefund(receipt=receipt, closure_notice_id=notice.pk,
                                              finance_account_id=actor.pk, **facts)
            row.evidence_signature = signing.dumps(_refund_facts(receipt, notice, row), salt=REFUND_SALT)
            row.save()
            return row
    except IntegrityError as exc:
        raise RechargeIntentConflict('原微信退款号已用于另一笔收款') from exc
