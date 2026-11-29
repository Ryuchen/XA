"""Finish reconciliation against the same generation of the original order."""
from datetime import UTC, timedelta

from django.core import signing
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from engagement.recharge_pricing import lock_recharge_packages
from stores.context import current_store
from stores.db import transaction

from .wechat_recharge_models import WeChatRechargeIntent


LEASE = timedelta(seconds=30)
SALT = 'wallet.wechat-recharge-unexposed-absence.v1'


def expired_submission(intent, checked_at):
    return bool(intent.last_submit_at and intent.payment_expires_at and intent.notify_url
                and intent.payment_expires_at <= checked_at and intent.last_submit_at + LEASE <= checked_at)


def _original_terms(intent):
    return {'intent': intent.pk, 'request': intent.client_request_id, 'buyer': intent.buyer_id,
            'cycle': intent.buyer_cycle, 'appid': intent.appid, 'mchid': intent.mchid, 'openid': intent.openid,
            'order': intent.merchant_order_no, 'amount_fen': intent.amount_fen, 'notify_url': intent.notify_url,
            'last_submit_at': intent.last_submit_at.isoformat() if intent.last_submit_at else None,
            'payment_expires_at': intent.payment_expires_at.isoformat() if intent.payment_expires_at else None}


def _facts(intent, checked_at):
    return {**_original_terms(intent), 'store': current_store().slug,
            'checked_at': checked_at.astimezone(UTC).isoformat(), 'outcome': 'UNEXPOSED_ABSENT'}


def verified_channel_closure(intent):
    if intent.refund_observation or intent.refund_transaction_id:
        return False
    if not intent.channel_close_evidence:
        return bool(intent.channel_closed_at)
    if intent.prepay_id or intent.channel_closed_at:
        return False
    try:
        facts = signing.loads(intent.channel_close_evidence, salt=SALT)
        checked_at = parse_datetime(facts['checked_at'])
        return bool(checked_at and timezone.is_aware(checked_at) and expired_submission(intent, checked_at)
                    and facts == _facts(intent, checked_at))
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return False


def record_channel_closure(original, *, state, checked_at, authorize_close):
    with transaction.atomic():
        lock_recharge_packages()
        intent = WeChatRechargeIntent.objects.select_for_update().get(pk=original.pk)
        if (intent.channel_closed_at or intent.channel_close_evidence or intent.refund_observation
                or intent.refund_transaction_id or hasattr(intent, 'channel_receipt')
                or _original_terms(intent) != _original_terms(original)):
            return intent
        if state == 'ABSENT' and (intent.prepay_id or not expired_submission(intent, checked_at)):
            return intent
        if authorize_close is not None:
            authorize_close()
        if state == 'ABSENT':
            intent.channel_close_evidence = signing.dumps(_facts(intent, checked_at), salt=SALT)
            intent.save(update_fields=['channel_close_evidence'])
        else:
            intent.channel_closed_at = timezone.now()
            intent.save(update_fields=['channel_closed_at'])
        return intent
