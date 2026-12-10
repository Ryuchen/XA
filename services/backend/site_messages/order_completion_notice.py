"""Project a customer completion notice from a committed order status transition."""
from django.conf import settings
from stores.db import transaction

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent


def prepare(order, status_log):
    from .models import OrderCompletionNotice
    guarded = getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
    recovery = guarded and getattr(settings, 'ORDER_COMPLETION_NOTICE_RECOVERY_ENABLED', False)
    title = '订单已完成'
    preview = f'你的「{order.service_name_snapshot}」已完成，可在订单中评价'
    account_id, cycle, user_id, order_id = order.customer_account_id, order.business_cycle, order.customer_id, order.pk
    if recovery:
        intent = OrderCompletionNotice.objects.create(status_log=status_log, account_id=account_id,
            business_cycle=cycle, legacy_user_id=user_id, title=title, preview=preview[:255])
        transaction.on_commit(lambda: deliver(intent.pk), robust=True)
    elif guarded:
        from .utils import create_cycle_message
        transaction.on_commit(lambda: create_cycle_message(recipient_id=user_id, recipient_account_id=account_id,
            recipient_business_cycle=cycle, title=title, preview=preview, msg_type='ORDER', related_order_id=order_id),
            robust=True)
    else:
        from orders.services import push_message_safe
        transaction.on_commit(lambda: push_message_safe(recipient_id=user_id, recipient_account_id=account_id,
            title=title, preview=preview, msg_type='ORDER', related_order_id=order_id), robust=True)


def deliver(intent_id):
    from club_accounts.models import ClubAccount
    from orders.models import Order, OrderStatusLog
    from .models import OrderCompletionNotice

    def lock_targets(initial):
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        order_id = OrderStatusLog.objects.filter(pk=initial['status_log_id']).values_list('order_id', flat=True).first()
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        log = (OrderStatusLog.objects.select_for_update().filter(pk=initial['status_log_id'], order=order).first()
               if order else None)
        intent = OrderCompletionNotice.objects.select_for_update().filter(
            pk=intent_id, account_id=initial['account_id'], status_log_id=initial['status_log_id']).first()
        return intent, (account, order, log)

    def evaluate(intent, ctx):
        account, order, log = ctx
        cycle = intent.business_cycle
        valid = bool(
            order and log and log.action == 'COMPLETE' and log.from_status == 'IN_SERVICE'
            and log.to_status == 'COMPLETED' and order.status == Order.Status.COMPLETED
            and order.room_required_snapshot is not True and order.customer_account_id == intent.account_id
            and order.customer_id == intent.legacy_user_id and order.business_cycle == cycle
            and account_matches_cycle(account, cycle, account_type='BOSS')
        )
        if not valid:
            return DeliveryDecision.skip('完成来源不可核验、订单状态或账号周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='ORDER',
            recipient_id=intent.legacy_user_id,
            title=intent.title,
            preview=intent.preview,
            related_order_id=order.pk,
        )

    deliver_intent(
        intent_id,
        model=OrderCompletionNotice,
        initial_fields=('account_id', 'status_log_id'),
        lock_targets=lock_targets,
        evaluate=evaluate,
    )
