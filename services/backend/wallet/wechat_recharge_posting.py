"""Register authenticated WeChat receipts and post them after store verification."""
from datetime import timedelta, timezone as datetime_timezone

from django.conf import settings
from django.core import signing
from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from club_accounts.models import ClubAccount
from common.logging_utils import log_money_event, new_trace_id
from console.permissions import get_account_permissions
from engagement.models import PointFundingLot
from engagement.recharge_pricing import lock_recharge_packages
from integrations.wechatpay_gateway import WeChatPayOutcomeUnknown
from integrations.wechatpay_payment_evidence import PaymentEvidenceBundle, payment_from_authenticated_query
from stores.closure import ClosureError, assert_new_activity_allowed
from stores.context import current_database, current_store
from stores.db import transaction

from .book_write_gate import admit_wallet_write
from .models import RechargeGiftApproval, RechargeRecord, Transaction
from .money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .recharge_posting import post_recharge_assets
from .recharge_receipts import RechargeReplayError, _verify_record, receipt_key
from .services import get_wallet
from .wechat_recharge import RechargeIntentConflict
from .wechat_recharge_models import WeChatRechargeIntent, WeChatRechargeReceipt


RECEIPT_SALT = 'wallet.wechat-recharge-receipt.v1'
REFUND_OBSERVATION_SALT = 'wallet.wechat-recharge-trade-refund.v1'


def _receipt_facts(intent, transaction_id, paid_at):
    return {
        'store': current_store().slug, 'intent': intent.pk, 'buyer': intent.buyer_id, 'cycle': intent.buyer_cycle,
        'merchant_order_no': intent.merchant_order_no, 'client_request_id': intent.client_request_id,
        'mchid': intent.mchid, 'appid': intent.appid,
        'openid': intent.openid, 'amount_fen': intent.amount_fen, 'currency': 'CNY', 'transaction_id': transaction_id,
        'paid_at': paid_at.astimezone(datetime_timezone.utc).isoformat(),
        'intent_created_at': intent.created_at.astimezone(datetime_timezone.utc).isoformat(),
        'recharge_quote': intent.recharge_quote, 'points_rate': intent.points_rate,
    }


def _verify_receipt(receipt, *, require_created_at=False):
    expected = _receipt_facts(receipt.intent, receipt.transaction_id, receipt.paid_at)
    try:
        actual = signing.loads(receipt.evidence_signature, salt=RECEIPT_SALT)
    except signing.BadSignature as exc:
        raise RechargeIntentConflict('微信实际收款凭证待核对') from exc
    if actual == expected:
        return
    if not require_created_at:
        del expected['intent_created_at']
        if actual == expected:
            return
    raise RechargeIntentConflict('微信实际收款凭证与原充值不一致')


def _refund_observation_facts(intent, checked_at, trade_checked_at):
    return {'store': current_store().slug, 'intent': intent.pk, 'buyer': intent.buyer_id, 'cycle': intent.buyer_cycle,
            'merchant_order_no': intent.merchant_order_no, 'mchid': intent.mchid, 'appid': intent.appid,
            'openid': intent.openid, 'amount_fen': intent.amount_fen, 'transaction_id': intent.refund_transaction_id,
            'trade_state': 'REFUND', 'checked_at': checked_at, 'trade_checked_at': trade_checked_at}


def verified_refund_observation(intent):
    if not intent.refund_observation and not intent.refund_transaction_id:
        return None
    try:
        facts = signing.loads(intent.refund_observation, salt=REFUND_OBSERVATION_SALT)
        checked_at, trade_checked_at = facts['checked_at'], facts['trade_checked_at']
        times = (checked_at, trade_checked_at) if intent.refund_transaction_id else (checked_at,)
        if (bool(trade_checked_at) == bool(intent.refund_transaction_id)
                and all((instant := parse_datetime(value)) and timezone.is_aware(instant) for value in times)
                and facts == _refund_observation_facts(intent, checked_at, trade_checked_at)):
            return facts
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        pass
    raise RechargeIntentConflict('微信交易退款状态凭证待核对')


def _matches_payment(intent, paid):
    return ((paid.mchid, paid.appid, paid.openid, paid.amount_fen, paid.payer_total_fen)
            == (intent.mchid, intent.appid, intent.openid, intent.amount_fen, intent.amount_fen)
            and paid.payer_currency == 'CNY' and paid.currency == 'CNY' and not paid.promotion_detail
            and intent.created_at.replace(microsecond=0) <= paid.paid_at <= timezone.now() + timedelta(minutes=5))


def _register_locked(intent, bundle):
    paid = bundle.verified_payment
    if not intent or not _matches_payment(intent, paid):
        raise RechargeIntentConflict('微信实收与本店原充值不一致')
    if ((intent.refund_transaction_id and intent.refund_transaction_id != paid.transaction_id)
            or WeChatRechargeIntent.objects.filter(refund_transaction_id=paid.transaction_id).exclude(pk=intent.pk).exists()):
        raise RechargeIntentConflict('该微信交易与原退款状态凭证不一致')
    receipt = WeChatRechargeReceipt.objects.filter(intent=intent).first()
    if not receipt:
        return WeChatRechargeReceipt.objects.create(
            intent=intent, transaction_id=paid.transaction_id, paid_at=paid.paid_at, notification_id=bundle.notification_id,
            evidence_signature=signing.dumps(_receipt_facts(intent, paid.transaction_id, paid.paid_at), salt=RECEIPT_SALT))
    _verify_receipt(receipt)
    if (receipt.transaction_id, receipt.paid_at) != (paid.transaction_id, paid.paid_at):
        raise RechargeIntentConflict('该充值已关联另一笔微信交易')
    if bundle.notification_id:
        if receipt.notification_id and receipt.notification_id != bundle.notification_id:
            raise RechargeIntentConflict('该充值已关联另一笔支付通知')
        if not receipt.notification_id:
            receipt.notification_id = bundle.notification_id
            receipt.save(update_fields=['notification_id'])
    return receipt


def register_verified_receipt(bundle):
    if not current_store() or not isinstance(bundle, PaymentEvidenceBundle):
        raise RechargeIntentConflict('缺少本店微信收款凭证')
    paid = bundle.verified_payment
    try:
        with transaction.atomic():
            lock_recharge_packages()
            intent = WeChatRechargeIntent.objects.select_for_update().filter(
                merchant_order_no=paid.merchant_order_no).first()
            return _register_locked(intent, bundle)
    except IntegrityError as exc:
        raise RechargeIntentConflict('该微信交易或通知已关联另一笔充值') from exc


def record_authenticated_refund(intent_id, payload):
    """Retain a signed query's state even when its optional payment fields are absent."""
    if not current_store() or payload.get('trade_state') != 'REFUND':
        raise RechargeIntentConflict('缺少本店微信退款状态查单')
    try:
        bundle = payment_from_authenticated_query(payload, allow_refund_state=True)
    except WeChatPayOutcomeUnknown:
        bundle = None
    trade = payload.get('transaction_id')
    payer, amount = payload.get('payer', {}), payload.get('amount', {})
    try:
        with transaction.atomic():
            lock_recharge_packages()
            intent = WeChatRechargeIntent.objects.select_for_update().filter(pk=intent_id).first()
            if (not intent or (payload.get('out_trade_no'), payload.get('mchid'), payload.get('appid'))
                    != (intent.merchant_order_no, intent.mchid, intent.appid)
                    or not isinstance(payer, dict) or payer.get('openid', intent.openid) != intent.openid
                    or not isinstance(amount, dict) or amount.get('total', intent.amount_fen) != intent.amount_fen
                    or amount.get('currency', 'CNY') != 'CNY'
                    or (trade is not None and (not isinstance(trade, str) or not 0 < len(trade) <= 32
                                             or trade != trade.strip() or any(ord(char) < 32 for char in trade)))):
                raise RechargeIntentConflict('微信退款状态与本店原充值不一致')
            receipt = WeChatRechargeReceipt.objects.filter(intent=intent).first()
            if receipt:
                _verify_receipt(receipt)
                if trade and receipt.transaction_id != trade:
                    raise RechargeIntentConflict('该充值已关联另一笔微信交易')
                trade = receipt.transaction_id
            if trade and (intent.refund_transaction_id not in (None, trade)
                    or WeChatRechargeReceipt.objects.filter(transaction_id=trade).exclude(intent=intent).exists()):
                raise RechargeIntentConflict('该微信交易已关联另一笔充值或退款状态')
            observation = verified_refund_observation(intent)
            if not observation or (trade and not intent.refund_transaction_id):
                intent.refund_transaction_id = trade
                now = timezone.now().astimezone(datetime_timezone.utc).isoformat()
                checked_at = observation['checked_at'] if observation else now
                facts = _refund_observation_facts(intent, checked_at, now if trade else None)
                intent.refund_observation = signing.dumps(facts, salt=REFUND_OBSERVATION_SALT)
                intent.save(update_fields=['refund_transaction_id', 'refund_observation'])
            if not receipt and bundle and _matches_payment(intent, bundle.verified_payment):
                _register_locked(intent, bundle)
    except IntegrityError as exc:
        raise RechargeIntentConflict('该微信交易已关联另一笔充值或退款状态') from exc

def _posted_funding_lots(intent, record):
    return PointFundingLot.objects.filter(
        source_key=f'recharge:{record.pk}', account_id=intent.buyer_id, points_rate=intent.points_rate,
        kind__in=(PointFundingLot.Kind.PREPAID, PointFundingLot.Kind.RECHARGE),
    )


def _verify_posted(record, receipt):
    intent = receipt.intent
    try:
        _verify_record(record)
        gift = convert_coin_units(record.gift_amount, record.coin_units_per_coin, LEGACY_COIN_UNITS)
    except (RechargeReplayError, ValueError) as exc:
        raise RechargeIntentConflict('原微信收款已登记，充值流水待核对') from exc
    if (record.receipt_key != receipt_key(receipt.transaction_id) or record.receipt_key != receipt_key(record.trade_no)
            or record.account_id != intent.buyer_id or record.account_business_cycle != intent.buyer_cycle
            or record.paid_fen != intent.amount_fen or gift != intent.recharge_quote['gift_amount']
            or RechargeGiftApproval.objects.filter(recharge=record, status=RechargeGiftApproval.Status.PENDING).exists()
            or not _posted_funding_lots(intent, record).exists()):
        raise RechargeIntentConflict('原微信收款已登记，归属、实收或赠送待核对')
    return record


def _project_quote(quote, units):
    if units == LEGACY_COIN_UNITS:
        return quote
    def project_amounts(row, fields):
        return {**row, **{field: convert_coin_units(row[field], LEGACY_COIN_UNITS, units) for field in fields}}
    return {**project_amounts(quote, ('amount', 'gift_amount', 'remaining')), 'coin_units_per_coin': units,
            'matches': [project_amounts(row, ('amount', 'gift_amount', 'gift_total')) for row in quote['matches']]}


def _require_recharge_actor(actor):
    current = (ClubAccount.objects.filter(pk=actor.pk, account_type='STAFF',
        business_cycle=actor.business_cycle).first()
        if current_store() and actor and actor._state.db == current_database() else None)
    if not current or 'wallet:recharge' not in get_account_permissions(current):
        raise RechargeIntentConflict('仅本店有充值权限的客服可核验入账')
    return current


def post_verified_recharge(intent_id, *, actor):
    _require_recharge_actor(actor)
    receipts = WeChatRechargeReceipt.objects.filter(intent_id=intent_id)
    receipt = receipts.first()
    if not receipt:
        raise RechargeIntentConflict('微信实际收款尚待查证')
    if receipt.recharge_id:
        _verify_receipt(receipt)
        return _verify_posted(receipt.recharge, receipt)
    try:
        with transaction.atomic():
            admit_wallet_write()
            if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                from console.payroll_event_barrier import lock_payment_refund_events
                lock_payment_refund_events()
            lock_recharge_packages()
            receipt = receipts.select_for_update().get()
            _verify_receipt(receipt)
            if receipt.recharge_id:
                _require_recharge_actor(actor)
                return _verify_posted(receipt.recharge, receipt)
            intent = receipt.intent
            wallet = get_wallet(account_id=intent.buyer_id, for_update=True)
            if not (wallet.is_active and ClubAccount.objects.select_for_update().filter(
                    pk=intent.buyer_id, is_active=True, license_membership_active=True,
                    business_cycle=intent.buyer_cycle, account_type='BOSS').exists()):
                raise RechargeIntentConflict('充值钱包或老板原周期待核对')
            key = receipt_key(receipt.transaction_id)
            records = list(RechargeRecord.objects.select_for_update().filter(
                Q(receipt_key=key) | Q(trade_no__iexact=receipt.transaction_id))[:2])
            verified_actor = _require_recharge_actor(actor)
            if len(records) > 1:
                raise RechargeIntentConflict('该微信收款有多条充值记录待核对')
            if records:
                record = _verify_posted(records[0], receipt)
            else:
                if intent.refund_observation or intent.refund_transaction_id or receipt.external_refunds.exists():
                    raise RechargeIntentConflict('该微信交易已转入退款，须核对渠道结果后处理')
                try:
                    assert_new_activity_allowed(current_store())
                except ClosureError as exc:
                    raise RechargeIntentConflict('店铺闭店后收到的原充值须由财务核对结清') from exc
                record = _post_assets(receipt, wallet, verified_actor, key)
            receipt.recharge = record
            receipt.save(update_fields=['recharge'])
            return record
    except IntegrityError as exc:
        raise RechargeIntentConflict('该收款已由其他请求入账，请按原号核对') from exc


def _post_assets(receipt, wallet, actor, key):
    from engagement.services import record_recharge
    from site_messages.recharge_receipt_notice import record as record_notice
    from .notifier import notify_wallet_update

    intent = receipt.intent
    quote = _project_quote(intent.recharge_quote, wallet.coin_units_per_coin)
    amount, gift = quote['amount'], quote['gift_amount']
    if max(wallet.balance + amount + gift, wallet.total_recharge + amount,
            wallet.total_gift + gift) > coin_amount_limit(wallet.coin_units_per_coin):
        raise RechargeIntentConflict('充值后余额或累计金额超过系统范围')
    from .store_card_receipts import claim_store_receipt
    try:
        if not claim_store_receipt(receipt.transaction_id, purpose='WALLET'):
            raise ValueError('该收款流水已登记，请先核对原充值回执')
    except ValueError as exc:
        # The authenticated channel receipt was saved separately; do not erase
        # it when stopping this attempt to post ordinary wallet funds.
        raise RechargeIntentConflict(str(exc)) from exc

    record = RechargeRecord.objects.create(
        account_id=intent.buyer_id, user_id=wallet.user_id, account_business_cycle=intent.buyer_cycle,
        amount=amount, gift_amount=gift, trade_no=receipt.transaction_id, receipt_key=key, bonus_snapshot=quote,
        operator_account_id=actor.pk, operator_id=getattr(getattr(actor, 'legacy_mapping', None), 'legacy_user_id', None))
    post_recharge_assets(record, wallet, default_topup_remark='微信支付充值', default_gift_remark='微信支付预存赠送')
    record_recharge(record, points_rate=intent.points_rate)
    record_notice(record, gift_pending=False)
    transaction.on_commit(lambda: notify_wallet_update(wallet), robust=True)
    log_values = dict(
        account_id=intent.buyer_id,
        user_id=wallet.user_id,
        tx_type=Transaction.TxType.TOPUP,
        amount=record.amount,
        coin_units_per_coin=wallet.coin_units_per_coin,
        balance_before=record.recharge_tx.balance_before,
        balance_after=record.recharge_tx.balance_after,
        trace_id=new_trace_id(),
        request_id=receipt.transaction_id,
        operator_id=actor.pk,
        reason='微信支付充值',
    )
    transaction.on_commit(lambda: log_money_event('wallet.recharge', **log_values), robust=True)
    return record
