"""Recover store-local pending-order timeout notices from the cancellation fact."""
from django.conf import settings

from .delivery import DeliveryDecision, account_matches_cycle, deliver_intent, record_intent


def enabled():
    return (getattr(settings, 'ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))


def record(order, *, refund, refunded_to_wallet, refunded_points, preview):
    from .models import OrderTimeoutNotice
    record_intent(
        OrderTimeoutNotice,
        lookup={'order': order},
        defaults={'refund_id': refund.pk if refund else None, 'account_id': order.customer_account_id,
                  'business_cycle': order.business_cycle, 'legacy_user_id': order.customer_id,
                  'refunded_to_wallet': bool(refunded_to_wallet), 'refunded_points': bool(refunded_points),
                  'preview': preview[:255]},
        mismatch_error='订单超时通知来源不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(intent_id):
    from club_accounts.models import ClubAccount
    from orders.models import Order, OrderRefund
    from orders.points_payment_models import OrderPointsRefund
    from rest_framework.exceptions import ValidationError
    from .models import OrderTimeoutNotice

    def lock_targets(initial):
        order = Order.objects.select_for_update().filter(pk=initial['order_id']).first()
        intent = OrderTimeoutNotice.objects.select_for_update().filter(
            pk=intent_id, account_id=initial['account_id'], order_id=initial['order_id']).first()
        return intent, (order, initial['account_id'])

    def evaluate(intent, ctx):
        order, account_id = ctx
        cycle = intent.business_cycle
        refund = OrderRefund.objects.filter(pk=intent.refund_id, order=order).first() if intent.refund_id else None
        points = OrderPointsRefund.objects.filter(refund=refund).first() if refund else None
        actual_wallet = bool(points.coin_units) if points else bool(refund and refund.amount)
        actual_points = bool(points and points.points_hundredths and points.points_ledger_id)
        refund_valid = bool(
            (not intent.refund_id and not intent.refunded_to_wallet and not intent.refunded_points)
            or (refund and actual_wallet == intent.refunded_to_wallet and actual_points == intent.refunded_points
                and order.payment_status == Order.PaymentStatus.REFUNDED
                and (not points or (points.is_final and ((not points.coin_units or points.coin_transaction_id)
                                    and (not points.points_hundredths or points.points_ledger_id)))))
        )
        if points and refund_valid:
            from orders.points_service_refund import points_cutover_refund_ids, verify_refund_history_locked
            if refund.pk in points_cutover_refund_ids([refund]):
                try:
                    refund_valid = verify_refund_history_locked(refund.pk).pk == points.pk
                except ValidationError:
                    refund_valid = False
        if refund and refund_valid:
            from orders.staff_grab_funding import REFUND_KEY, marked, verify_posted_refund
            if marked(order) or (isinstance(refund.benefit_effects, dict) and REFUND_KEY in refund.benefit_effects):
                try:
                    verify_posted_refund(order, refund)
                except (ValidationError, ValueError):
                    refund_valid = False
        account = ClubAccount.objects.select_for_update().filter(pk=account_id).first()
        valid = bool(
            order and order.status == Order.Status.CANCELLED and order.status_logs.filter(
                from_status='PENDING', to_status='CANCELLED', action='AUTO_CANCEL').exists() and refund_valid
            and intent.account_id == order.customer_account_id and intent.legacy_user_id == order.customer_id
            and cycle == order.business_cycle
            and account_matches_cycle(account, cycle, account_type='BOSS')
        )
        if not valid:
            return DeliveryDecision.skip('超时退款来源不可核验或收件账号周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='ORDER',
            recipient_id=intent.legacy_user_id,
            title='订单超时已取消',
            preview=intent.preview,
            action_url=f'/pages/orderList/index?orderId={order.pk}',
            related_order_id=order.pk,
        )

    deliver_intent(
        intent_id,
        model=OrderTimeoutNotice,
        initial_fields=('account_id', 'order_id'),
        lock_targets=lock_targets,
        evaluate=evaluate,
    )
