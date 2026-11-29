"""Register authenticated WeChat receipts and post them after store verification."""
from datetime import timedelta, timezone as datetime_timezone

from django.conf import settings
from django.core import signing
from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions
from engagement.models import PointFundingLot
from integrations.wechatpay_payment_evidence import PaymentEvidenceBundle
from stores.closure import ClosureError, assert_new_activity_allowed
from stores.context import current_database, current_store
from stores.db import transaction

from .book_write_gate import admit_wallet_write
from .models import RechargeGiftApproval, RechargeRecord
from .money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .recharge_posting import post_recharge_assets
from .recharge_receipts import RechargeReplayError, _verify_record, receipt_key
from .services import get_wallet
from .wechat_recharge import RechargeIntentConflict
from .wechat_recharge_models import WeChatRechargeIntent, WeChatRechargeReceipt


RECEIPT_SALT = 'wallet.wechat-recharge-receipt.v1'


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


def register_verified_receipt(bundle, *, late_refund_only=False):
    if not current_store() or not isinstance(bundle, PaymentEvidenceBundle):
        raise RechargeIntentConflict('缺少本店微信收款凭证')
    paid = bundle.verified_payment
    try:
        with transaction.atomic():
            intent = WeChatRechargeIntent.objects.select_for_update().filter(
                merchant_order_no=paid.merchant_order_no).first()
            if (not intent or (paid.mchid, paid.appid, paid.openid, paid.amount_fen, paid.payer_total_fen)
                    != (intent.mchid, intent.appid, intent.openid, intent.amount_fen, intent.amount_fen)
                    or paid.payer_currency != 'CNY' or paid.currency != 'CNY' or paid.promotion_detail
                    or paid.paid_at < intent.created_at.replace(microsecond=0)
                    or paid.paid_at > timezone.now() + timedelta(minutes=5)):
                raise RechargeIntentConflict('微信实收与本店原充值不一致')
            if late_refund_only:
                from stores.models import StoreClosureNotice
                from .wechat_recharge_closure import is_late_payment

                notice = StoreClosureNotice.objects.filter(store_id=current_store().pk).first()
                if not is_late_payment(intent, paid.paid_at, notice):
                    return None
            receipt = WeChatRechargeReceipt.objects.filter(intent=intent).first()
            if not receipt:
                return WeChatRechargeReceipt.objects.create(
                    intent=intent, transaction_id=paid.transaction_id, paid_at=paid.paid_at,
                    notification_id=bundle.notification_id,
                    evidence_signature=signing.dumps(
                        _receipt_facts(intent, paid.transaction_id, paid.paid_at), salt=RECEIPT_SALT))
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
    except IntegrityError as exc:
        raise RechargeIntentConflict('该微信交易或通知已关联另一笔充值') from exc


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
            or not PointFundingLot.objects.filter(source_key=f'recharge:{record.pk}', account_id=intent.buyer_id,
                                                  points_rate=intent.points_rate).exists()):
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
    record = RechargeRecord.objects.create(
        account_id=intent.buyer_id, user_id=wallet.user_id, account_business_cycle=intent.buyer_cycle,
        amount=amount, gift_amount=gift, trade_no=receipt.transaction_id, receipt_key=key, bonus_snapshot=quote,
        operator_account_id=actor.pk, operator_id=getattr(getattr(actor, 'legacy_mapping', None), 'legacy_user_id', None))
    post_recharge_assets(record, wallet, default_topup_remark='微信支付充值', default_gift_remark='微信支付预存赠送')
    record_recharge(record, points_rate=intent.points_rate)
    record_notice(record, gift_pending=False)
    transaction.on_commit(lambda: notify_wallet_update(wallet), robust=True)
    return record
