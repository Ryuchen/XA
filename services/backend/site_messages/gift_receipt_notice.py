"""Store-local gift receipt notices from committed payment facts."""
from django.conf import settings

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, record_intent, require_atomic


def enabled():
    return (getattr(settings, 'GIFT_RECEIPT_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))


def record(order, payment, income, *, preview):
    from .models import GiftReceiptNotice
    require_atomic('赠礼通知必须与付款同事务保存')
    record_intent(
        GiftReceiptNotice,
        lookup={'order': order},
        defaults={'account_id': order.provider_account_id, 'business_cycle': order.gift_provider_business_cycle,
                  'legacy_user_id': order.provider_id, 'payment_id': payment.pk, 'income_id': income.pk,
                  'preview': preview[:255]},
        mismatch_error='赠礼通知来源不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(intent_id):
    from club_accounts.models import ClubAccount, LegacyAccountMap
    from orders.models import Order
    from orders.gift_wallet_evidence import gift_wallet_units, precise_gift_history
    from wallet.models import Transaction
    from wallet.money import LEGACY_COIN_UNITS
    from .models import GiftReceiptNotice

    def lock_targets(initial):
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        order = Order.objects.select_for_update().filter(pk=initial['order_id']).first()
        intent = GiftReceiptNotice.objects.select_for_update().filter(
            pk=intent_id, account_id=initial['account_id'], order_id=initial['order_id']).first()
        return intent, (account, order)

    def evaluate(intent, ctx):
        account, order = ctx
        cycle = intent.business_cycle
        if type(cycle) is not int or cycle <= 0:
            return DeliveryDecision.review('赠礼原收件周期缺失，待核对')
        payment = Transaction.objects.select_related('wallet').filter(pk=intent.payment_id, order=order).first()
        income = Transaction.objects.select_related('wallet').filter(pk=intent.income_id, order=order).first()
        mapping = (intent.legacy_user_id is None or LegacyAccountMap.objects.filter(
            account_id=intent.account_id, legacy_user_id=intent.legacy_user_id).exists())
        proof = bool(
            order and order.is_gift_snapshot and order.status == 'COMPLETED'
            and order.payment_status == 'PAID' and order.provider_account_id == intent.account_id
            and order.provider_id == intent.legacy_user_id and order.gift_provider_business_cycle == cycle
            and order.amount > 0 and payment and payment.tx_type == 'GIFT' and payment.status == 'SUCCESS'
            and payment.wallet.account_id == order.customer_account_id and payment.amount == -order.amount
            and payment.balance_after == payment.balance_before + payment.amount and not payment.reversal_of_id
            and not payment.reversals.filter(status='SUCCESS').exists() and income and income.tx_type == 'GIFT'
            and income.status == 'SUCCESS' and income.wallet.account_id == intent.account_id
            and income.amount == order.provider_income and income.balance_after == income.balance_before + income.amount
            and not income.reversal_of_id and not income.reversals.filter(status='SUCCESS').exists()
        )
        if order and gift_wallet_units(order) != LEGACY_COIN_UNITS:
            exact = precise_gift_history(order)
            proof = bool(
                exact and exact.payment.pk == intent.payment_id and exact.income.pk == intent.income_id
                and order.provider_account_id == intent.account_id and order.provider_id == intent.legacy_user_id
                and order.gift_provider_business_cycle == cycle
            )
        if order and order.payment_status == 'REFUNDED' and gift_wallet_units(order) != LEGACY_COIN_UNITS and proof:
            return DeliveryDecision.skip('原礼物已全额退款')
        if not proof:
            return DeliveryDecision.review('赠礼付款或收益来源待核对')
        if not (mapping and account_matches_cycle(account, cycle, account_type='PROVIDER')):
            return DeliveryDecision.skip('原收件账号或业务周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='PROMOTION',
            recipient_id=intent.legacy_user_id,
            title='收到老板礼物',
            preview=intent.preview,
            related_order_id=order.pk,
            action_url=f'/pages/orderList/index?orderId={order.pk}',
        )

    deliver_intent(
        intent_id,
        model=GiftReceiptNotice,
        initial_fields=('account_id', 'order_id'),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )
