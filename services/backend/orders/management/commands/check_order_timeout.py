"""兜底命令：扫描超时 PENDING 订单并取消。

用法：
    python manage.py check_order_timeout

可加入 cron：
    * * * * * cd /path/to/backend && python manage.py check_order_timeout
"""
from django.core.management.base import BaseCommand
import logging

from orders.notifier import notify_order_update
from wallet.book_write_gate import WalletBookWritePaused

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = '扫描超时未接单的 PENDING 订单并自动取消退款'

    def handle(self, *args, **options):
        from orders.timeout import cancel_expired_wallet_order, expired_order_candidates
        expired = expired_order_candidates()
        total = expired.count()
        cancelled = 0
        paused = 0

        for order in expired:
            # Respect committed grab/cancel receipts before considering the
            # legacy timeout refund, just like the Celery timeout worker.
            from orders.grab_single_flow import applies as single_applies, resolve as resolve_single
            from orders.grab_team_flow import applies as team_applies, resolve as resolve_team
            single = single_applies(order.pk)
            if single or team_applies(order.pk):
                outcome = (resolve_single if single else resolve_team)(order.pk)
                cancelled += int(outcome == 'CANCELLED')
                paused += int(outcome == 'WALLET_BOOK_WRITE_PAUSED')
                continue
            from orders.direct_payment_models import DirectPaymentIntent
            if DirectPaymentIntent.objects.filter(order_id=order.pk).exists():
                from orders.points_service_payment import needs_integrated_processing
                if needs_integrated_processing(order):
                    logger.error('超时订单同时存在直付与积分支付证据，需人工核对 order_id=%s', order.pk)
                    continue
                from orders.timeout import reserve_expired_direct_refund
                try:
                    updated = reserve_expired_direct_refund(order.pk)
                except Exception:
                    logger.exception('超时直付订单退款预留失败，需核对 order_id=%s', order.pk)
                    continue
                if updated is not None:
                    cancelled += 1
                    try:
                        notify_order_update(updated)
                    except Exception:
                        logger.exception('超时直付订单通知失败 order_id=%s', order.pk)
                continue
            try:
                cancelled += int(cancel_expired_wallet_order(order.pk) is not None)
            except WalletBookWritePaused:
                paused += 1

        summary = f'扫描超时订单完成：共 {total} 笔，已取消 {cancelled} 笔'
        if paused:
            summary += f'，暂停待处理 {paused} 笔'
        self.stdout.write(self.style.SUCCESS(summary))
