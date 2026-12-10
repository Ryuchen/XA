"""Recover existing staff-start messages from the committed start event."""
from django.conf import settings
from stores.db import transaction

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, require_atomic


def enabled():
    return (getattr(settings, 'STAFF_START_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))


def record_all(order, status_log):
    from .models import StaffStartNotice
    require_atomic('客服开工通知必须与开始服务同事务保存')
    rows = list(order.providers.filter(released_at__isnull=True).order_by('pk'))
    for row in rows:
        if not row.provider_id:
            continue
        intent, created = StaffStartNotice.objects.get_or_create(status_log=status_log, assignment=row,
            defaults={'account_id': row.provider_account_id, 'business_cycle': row.provider_business_cycle,
                      'legacy_user_id': row.provider_id,
                      'preview': f'「{order.service_name_snapshot}」已进入服务中'[:255]})
        if not created and (intent.account_id != row.provider_account_id
                or intent.business_cycle != row.provider_business_cycle or intent.legacy_user_id != row.provider_id):
            raise ValueError('客服开工通知来源不一致')
        transaction.on_commit(lambda pk=intent.pk: deliver(pk), robust=True)


def deliver(intent_id):
    from club_accounts.models import ClubAccount, LegacyAccountMap
    from orders.models import Order, OrderProvider, OrderStatusLog
    from .models import StaffStartNotice

    def lock_targets(initial):
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        order_id = OrderStatusLog.objects.filter(pk=initial['status_log_id']).values_list('order_id', flat=True).first()
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        log = OrderStatusLog.objects.filter(pk=initial['status_log_id'], order=order).first() if order else None
        intent = StaffStartNotice.objects.select_for_update().filter(
            pk=intent_id, status_log_id=initial['status_log_id'], account_id=initial['account_id']).first()
        return intent, (account, order, log)

    def evaluate(intent, ctx):
        account, order, log = ctx
        cycle = intent.business_cycle
        if not intent.account_id or type(cycle) is not int or cycle <= 0:
            return DeliveryDecision.review('原陪玩账号或业务周期缺失，待核对')
        assignment = OrderProvider.objects.filter(pk=intent.assignment_id, order=order).first() if order else None
        mapping = (intent.legacy_user_id is None or LegacyAccountMap.objects.filter(
            account_id=intent.account_id, legacy_user_id=intent.legacy_user_id).exists())
        proof = bool(
            order and log and log.action == 'START' and log.from_status == 'GRABBED'
            and log.to_status == 'IN_SERVICE' and log.operator_account_id
            and log.operator_account.account_type == 'STAFF' and assignment
            and assignment.provider_account_id == intent.account_id
            and assignment.provider_business_cycle == cycle and assignment.provider_id == intent.legacy_user_id
        )
        if not proof:
            return DeliveryDecision.review('开工事件或席位来源待核对')
        if (order.status != 'IN_SERVICE' or assignment.released_at or not mapping
                or not account_matches_cycle(account, cycle, account_type='PROVIDER')):
            return DeliveryDecision.skip('订单、席位或原账号周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='ORDER',
            recipient_id=intent.legacy_user_id,
            title='订单已开始服务',
            preview=intent.preview,
            related_order_id=order.pk,
            action_url=f'/pages/orderList/index?orderId={order.pk}',
        )

    deliver_intent(
        intent_id,
        model=StaffStartNotice,
        initial_fields=('account_id', 'status_log_id'),
        lock_targets=lock_targets,
        evaluate=evaluate,
        status_tracked=True,
    )
