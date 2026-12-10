"""Recover provider messages from a committed, store-local add-on payment."""
from django.conf import settings
from rest_framework.exceptions import ValidationError

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, record_intent, require_atomic


def enabled():
    return bool(getattr(settings, 'ADDON_PAYMENT_NOTICE_RECOVERY_ENABLED', False))


def record(payment):
    require_atomic('加购付款通知须与付款同事务保存')
    from .models import AddonPaymentNotice
    intent = payment.intent
    record_intent(
        AddonPaymentNotice,
        lookup={'payment': payment},
        defaults={'account_id': intent.provider_id, 'segment_id': intent.segment_id,
                  'business_cycle': intent.segment.provider_business_cycle},
        mismatch_error='加购付款通知原收件人不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(notice_id):
    from club_accounts.models import ClubAccount
    from orders.models import OrderAddonPayment
    from orders.addon_payment import verify_receipt
    from orders.addon_handover import current_responsibilities
    from .models import AddonPaymentNotice

    def lock_targets(initial):
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        notice = AddonPaymentNotice.objects.select_for_update().filter(pk=notice_id).first()
        return notice, account

    def evaluate(notice, account):
        payment = OrderAddonPayment.objects.select_related(
            'intent__order', 'intent__segment__attribution', 'buyer_transaction__wallet').filter(
            pk=notice.payment_id).first()
        cycle = notice.business_cycle
        intent = payment.intent if payment else None
        segment = intent.segment if intent else None
        valid_source = bool(
            intent and segment and segment.attribution.order_id == intent.order_id
            and intent.provider_id == notice.account_id and notice.segment_id == segment.pk
            and segment.provider_account_id == notice.account_id and segment.provider_business_cycle == cycle
            and type(cycle) is int and cycle > 0
        )
        if valid_source:
            try:
                verify_receipt(payment)
                _, shares = current_responsibilities(payment)
            except ValidationError:
                valid_source = False
        if not valid_source:
            return DeliveryDecision.review('加购付款或原收件周期待核对')
        if not account_matches_cycle(account, cycle, account_type='PROVIDER'):
            return DeliveryDecision.skip('原账号业务周期已变化')
        if not any(row['is_current'] and row['segment_id'] == notice.segment_id
                   and row['provider_id'] == notice.account_id and row['basis'] > 0 for row in shares):
            return DeliveryDecision.skip('加购责任已转移或退款结清')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='ORDER',
            title='收到新加购',
            preview=f'老板已支付「{intent.addon_name}」，请查看订单详情。',
            related_order_id=intent.order_id,
            action_url=f'/pages/orderList/index?orderId={intent.order_id}',
        )

    deliver_intent(
        notice_id,
        model=AddonPaymentNotice,
        initial_fields=('account_id',),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )
