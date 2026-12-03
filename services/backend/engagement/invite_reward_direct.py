"""Read accepted callback evidence for invitation ordering before confirmation."""
from hashlib import sha256

from django.db.models import Exists, OuterRef

from integrations.wechatpay_gateway import WeChatPayOutcomeUnknown
from integrations.wechatpay_payment_evidence import parse_payment_notification
from integrations.wechatpay_v3 import VerifiedNotification
from orders.direct_callback_models import DirectCallbackEnvelopeBody
from orders.direct_payment import _channel_amount_evidence
from orders.direct_payment_delivery_models import DirectPaymentInbox
from orders.direct_payment_evidence_compare import contradicts_saved_payment
from orders.direct_payment_inbox import _canonical
from orders.direct_payment_models import DirectPaymentIntent


def pending_direct_payment_times(orders):
    """Return original success times, with None when a bound receipt needs review."""
    intents = {}
    for order in orders:
        intent = getattr(order, 'direct_payment', None)
        if not intent or intent.evidence_risk_at or intent.account_id != order.customer_account_id:
            continue
        if intent.status == DirectPaymentIntent.Status.PAID or (
                intent.status == DirectPaymentIntent.Status.AWAITING and order.payment_status == order.PaymentStatus.UNPAID):
            intents[intent.merchant_order_no] = (order, intent)
    if not intents:
        return {}

    accepted_body = DirectCallbackEnvelopeBody.objects.filter(
        envelope__merchant_id=OuterRef('merchant_id'), envelope__notification_id=OuterRef('notification_id'),
        envelope__has_conflict=False, body_hash=OuterRef('signed_body_hash'), accepted=True, event_kind='PAYMENT',
    )
    receipts = DirectPaymentInbox.objects.filter(
        status=DirectPaymentInbox.Status.PENDING, intent__isnull=True, has_conflict=False,
        event_type='TRANSACTION.SUCCESS', resource_type='encrypt-resource', original_type='transaction',
        merchant_id__in={intent.mchid for _, intent in intents.values()},
        controlled_payload__out_trade_no__in=list(intents),
    ).filter(Exists(accepted_body))
    # Confirmation acquires the inbox lock before the order lock. The award already holds the order.
    facts = {}
    for receipt in receipts:
        payload = receipt.controlled_payload
        try:
            if not isinstance(payload, dict) or sha256(_canonical(payload)).hexdigest() != receipt.controlled_hash:
                continue
        except (TypeError, ValueError):
            continue
        payer = payload.get('payer')
        if not isinstance(payer, dict):
            continue
        identity = (payload.get('out_trade_no'), payload.get('appid'), payload.get('mchid'), payer.get('openid'))
        if not all(isinstance(value, str) and value and value == value.strip() for value in identity):
            continue
        merchant_order_no, appid, mchid, openid = identity
        if merchant_order_no not in intents:
            continue
        order, intent = intents[merchant_order_no]
        if (receipt.merchant_id, appid, mchid, openid) != (intent.mchid, intent.appid, intent.mchid, intent.openid):
            continue

        # The inbox binds the original intent before it checks the payment evidence.
        try:
            payment = parse_payment_notification(VerifiedNotification(
                receipt.notification_id, receipt.event_type, receipt.resource_type, receipt.original_type,
                payload, receipt.signed_body_hash,
            )).verified_payment
        except WeChatPayOutcomeUnknown:
            facts[order.pk] = None
            continue
        if intent.status == DirectPaymentIntent.Status.PAID:
            if contradicts_saved_payment(intent, payment):
                facts[order.pk] = None
            continue
        _, _, _, amount_issue = _channel_amount_evidence(intent, payment)
        if ((payment.amount_fen, payment.currency) != (intent.amount_fen, intent.currency)
                or amount_issue or not max(order.created_at, intent.created_at) <= payment.paid_at <= receipt.created_at):
            facts[order.pk] = None
            continue
        fact = (payment.transaction_id, payment.paid_at)
        if facts.setdefault(order.pk, fact) != fact:
            facts[order.pk] = None
    return {order_id: fact[1] if fact is not None else None for order_id, fact in facts.items()}
