from collections.abc import Mapping
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.conf import settings
from django.db import IntegrityError
from stores.db import transaction
from stores.context import current_currency_name
from common.params import parse_flag, truthy
from django.db.models import Case, CharField, Count, Exists, F, OuterRef, Q, Sum, Value, When
from django.db.models.functions import TruncDate
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework import serializers as rest_serializers
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from announcements.models import Announcement
from audition.models import AuditionLink, AuditionSignup
from banners.models import Banner
from chat.models import ChatMessage, ChatSession
from chat.notifier import schedule_chat_message, schedule_chat_session_update
from club_accounts.models import ClubAccount, LegacyAccountMap
from console.models import AdminAuditLog, AdminMembership, AdminRole
from coupons.models import Coupon, UserCoupon
from orders.models import (
    AfterSale,
    Evaluation,
    GameCategory,
    Order,
    OrderProvider,
    Reservation,
    ServiceCategory,
    ServiceItem,
)
from orders.ratings import refresh_escort_rating
from orders.settlement import (
    SettlementError,
)
# 结算 / 派单副作用统一走 orders.services（领域服务层）。
# 后台曾经直接 import orders.views 的私有函数：一个 app 的视图层反向依赖
# 另一个 app 的视图层，既绕不开循环导入的风险，也让「顾客端改个视图把后台改挂」
# 成为常态。
from orders.services import (
    ACTIVE_ORDER_STATUSES,
    active_orders_for,
    count_capacity_orders,
    ensure_provider_dispatch_locks,
    lock_provider_dispatch,
    push_message_safe as _push_message_safe,
    approve_order_report,
)
from orders.notifier import notify_order_update, notify_report_update, notify_evaluation_update
from promotions.models import Promotion
from site_messages.models import Message
from site_messages.utils import create_message
from support.models import SupportContactCard
from users.models import (
    Achievement, BossType, CheckinGift, CheckinMonthProgress, CheckinRuleConfig,
    EscortLevel, EscortProfile, ProviderRegistration,
)
from wallet.book_snapshot import wallet_book_read
from wallet.config_amounts import config_coin_units
from wallet.models import (
    COMMISSION_RATE_KEY,
    DisposeRecord,
    ProviderReport,
    RechargeRecord,
    SystemConfig,
    Transaction,
    Wallet,
    WithdrawRequest,
    get_platform_wallet,
)
from wallet.services import WalletAddressingError, claim_fund_write, get_wallet, peek_fund_write
from wallet.receipts import fund_success, recover_fund_result
from common.media import build_media_url

from common.api_envelope import error_response
from .ban_utils import active_ban_for, apply_ban, lift_ban
from .dashboard import DashboardRangeSerializer, player_order_metrics
from .mixins import EnvelopeViewSetMixin, WalletBookReadViewSetMixin
from .models import AccountBan
from .permissions import (
    PERMISSION_GROUPS,
    IsConsoleUser,
    get_account_permissions,
    get_user_permissions,
)
from .views_orders import OrderViewSet  # noqa: F401  兼容旧 import 路径
from .serializers import (
    AdminAchievementSerializer,
    AdminAnnouncementSerializer,
    AdminAuditLogSerializer,
    AdminAuditionLinkSerializer,
    AdminAuditionSignupSerializer,
    AdminBannerSerializer,
    AdminBossTypeSerializer,
    AdminChatMessageSerializer,
    AdminChatReadSerializer,
    AdminChatReplySerializer,
    AdminChatSessionSerializer,
    AdminCheckinGiftSerializer,
    AdminCheckinProgressSerializer,
    AdminCheckinRuleSerializer,
    AdminCouponSerializer,
    AdminCreateEscortSerializer,
    AdminCreateMembershipSerializer,
    AdminUpdateMembershipSerializer,
    AdminDisposeRecordSerializer,
    AdminEscortLevelSerializer,
    AdminEscortSerializer,
    AdminEvaluationSerializer,
    AdminGameCategorySerializer,
    AdminMembershipSerializer,
    AdminMessageSerializer,
    AdminOrderSerializer,
    AdminOrderWithIdentitySerializer,
    AdminProviderReportSerializer,
    AdminPromotionSerializer,
    AdminRechargeRecordSerializer,
    AdminRoleSerializer,
    AdminServiceItemSerializer,
    AdminServiceCategorySerializer,
    AdminSupportCardSerializer,
    AdminTransactionSerializer,
    AdminUserCouponSerializer,
    AdminUserSerializer,
    AdminWalletSerializer,
    AdminWithdrawSerializer,
    BanActionSerializer,
    BanRecordSerializer,
)

User = get_user_model()


def _legacy_user_id_from_account_id(account_id):
    """Resolve an explicitly linked legacy identity without guessing from IDs."""
    raw = str(account_id or '')
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19 or not 0 < int(raw) <= 9223372036854775807:
        return None
    account_id = int(raw)
    mapped = LegacyAccountMap.objects.filter(account_id=account_id).values_list('legacy_user_id', flat=True).first()
    wallet_user = Wallet.objects.filter(account_id=account_id).values_list('user_id', flat=True).first()
    if wallet_user:
        return wallet_user
    if mapped and Wallet.objects.filter(user_id=mapped, account__isnull=False).exclude(account_id=account_id).exists():
        return None
    return mapped


# ---------------- 仪表盘 ----------------
class DashboardView(APIView):
    permission_classes = [IsConsoleUser]

    def get(self, request):
        permissions = get_account_permissions(request.account)
        if 'dashboard:view' not in permissions:
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        if 'order:view' in permissions:
            from orders.reservation_expiration import expire_due_reservations
            expire_due_reservations()
        # The direct-payment domain is currently simulation-only and cannot
        # represent real customer payment. Keep its test orders out of the
        # operational snapshot until a distinct live payment source exists.
        orders = Order.objects.filter(direct_payment__isnull=True)
        from orders.amount_contract import order_amount_units
        from orders.refunds import with_net_amount,PAID_STATES
        from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
        order_units = order_amount_units()
        snapshot_at = timezone.now()
        from .serializers import pending_report_order_block_q
        operational_reports = ProviderReport.objects.filter(Q(order__isnull=True) | Q(order__direct_payment__isnull=True))
        paid = with_net_amount(orders.filter(payment_status__in=PAID_STATES)).aggregate(
            amount=Sum('_net_paid_amount'), count=Count('id'),
            gift_amount=Sum('_net_paid_amount', filter=Q(is_gift_snapshot=True)),
        )
        pending_paid = orders.filter(status=Order.Status.PENDING, payment_status=Order.PaymentStatus.PAID).aggregate(
            total=Count('id'),
            staff=Count('id', filter=Q(dispatch_route=Order.DispatchRoute.STAFF)),
            public=Count('id', filter=Q(dispatch_route=Order.DispatchRoute.PUBLIC)),
            overdue=Count('id', filter=Q(auto_cancel_at__lte=snapshot_at)),
        )
        pending_withdrawals = None
        pending_subsidies = None
        subsidy_units = None
        if 'wallet:view' in permissions and getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
            from orders.subsidies import pending_subsidy_shares, with_subsidy_obligation
            subsidy_units = (Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME)
                             .values_list('coin_units_per_coin', flat=True).first() or LEGACY_COIN_UNITS)
            pending_subsidies = with_subsidy_obligation(pending_subsidy_shares()).aggregate(
                total=Count('subsidy__order_id', distinct=True), amount=Sum('obligation_hundredths'),
                unknown=Count('id', filter=Q(obligation_hundredths__isnull=True)))
            try:
                pending_subsidies['amount'] = (None if pending_subsidies['unknown'] else
                    convert_coin_units(pending_subsidies['amount'] or 0, COIN_HUNDREDTHS, subsidy_units))
            except ValueError:
                pending_subsidies['amount'] = None
        if 'withdraw:view' in permissions:
            pending_withdrawals = WithdrawRequest.objects.filter(status=WithdrawRequest.Status.PENDING, workflow_version=2).aggregate(
                total=Count('id'), unclaimed=Count('id', filter=Q(claimed_by_account__isnull=True)),
                mine=Count('id', filter=Q(claimed_by_account=request.account)),
            )
        pending_claims = None
        pending_tag_reviews = None
        ready_tag_reviews = None
        if 'engagement:fulfill' in permissions:
            from engagement.models import RewardClaim
            from engagement.serializers import with_claim_return_status
            from engagement.queries import tags_ready_for_review
            ready_tag_reviews = tags_ready_for_review(RewardClaim.objects.all()).count()
            pending_claims = RewardClaim.objects.aggregate(
                pending=Count('id', filter=Q(status=RewardClaim.Status.PENDING)),
                fulfilling=Count('id', filter=Q(status=RewardClaim.Status.FULFILLING)),
            )
            pending_tag_reviews = with_claim_return_status(RewardClaim.objects.filter(
                kind_snapshot='TAG', status=RewardClaim.Status.COMPLETED)).filter(tag_needs_review=True).count()
        today = timezone.localdate(snapshot_at)
        zone = timezone.get_current_timezone()
        today_start = timezone.make_aware(datetime.combine(today, time.min), zone)
        today_subsidy = None
        if 'wallet:view' in permissions and getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
            from wallet.models import Transaction
            subsidy_rows = list(Transaction.objects.filter(
                Q(order__isnull=True) | Q(order__direct_payment__isnull=True),
                wallet__user__username=settings.PLATFORM_SYSTEM_USERNAME,
                tx_type=Transaction.TxType.SUBSIDY_EXPENSE, status=Transaction.Status.SUCCESS,
                created_at__gte=today_start, created_at__lte=snapshot_at,
            ).order_by().values('coin_units_per_coin').annotate(
                paid=Sum('amount', filter=Q(amount__lt=0)), recovered=Sum('amount', filter=Q(amount__gt=0)),
            ))
            units = max(subsidy_units, *(row['coin_units_per_coin'] for row in subsidy_rows)) if subsidy_rows else subsidy_units
            today_subsidy = {
                'coin_units_per_coin': units,
                **{field: sum(convert_coin_units(row[field] or 0, row['coin_units_per_coin'], units)
                             for row in subsidy_rows) for field in ('paid', 'recovered')},
            }
        from orders.models import OrderRefund
        today_refunds = OrderRefund.objects.filter(
            order__direct_payment__isnull=True, created_at__gte=today_start,
            created_at__lte=snapshot_at, amount__gt=0,
        ).aggregate(amount=Sum('amount'), operations=Count('id'), orders=Count('order_id', distinct=True))
        today_orders = orders.filter(created_at__date=today)
        today_counts = today_orders.aggregate(total=Count('id'), gifts=Count('id', filter=Q(is_gift_snapshot=True)))

        status_rows = orders.values('status').annotate(count=Count('id'))
        status_map = {row['status']: row['count'] for row in status_rows}
        first_day = today - timedelta(days=6)
        start = timezone.make_aware(datetime.combine(first_day, time.min), zone)
        end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min), zone)
        daily = orders.filter(created_at__gte=start, created_at__lt=end).annotate(
            day=TruncDate('created_at', tzinfo=zone),
        ).values('day').annotate(count=Count('id'))
        daily_counts = {row['day']: row['count'] for row in daily}
        # Cohort net value follows the order's creation day, with refunds
        # reflected in the current snapshot rather than the refund day.
        daily_net = with_net_amount(orders.filter(
            created_at__gte=start, created_at__lt=end, payment_status__in=PAID_STATES,
        )).annotate(day=TruncDate('created_at', tzinfo=zone)).values('day').annotate(
            amount=Sum('_net_paid_amount'),
        )
        daily_net_amounts = {row['day']: convert_coin_units(row['amount'] or 0, LEGACY_COIN_UNITS, order_units)
                             for row in daily_net}
        paid_amount = convert_coin_units(paid['amount'] or 0, LEGACY_COIN_UNITS, order_units)

        return Response({
            'code': 0,
            'data': {
                'user_total': ClubAccount.objects.count(),
                'customer_total': ClubAccount.objects.filter(
                    account_type=ClubAccount.AccountType.BOSS,
                ).count(),
                'provider_total': ClubAccount.objects.filter(
                    account_type=ClubAccount.AccountType.PROVIDER,
                ).count(),
                'order_total': orders.count(),
                'today_order_total': today_counts['total'],
                'today_service_order_total': today_counts['total'] - today_counts['gifts'],
                'today_gift_order_total': today_counts['gifts'],
                'today_refund_amount': convert_coin_units(today_refunds['amount'] or 0, LEGACY_COIN_UNITS, order_units),
                'today_refund_operations': today_refunds['operations'],
                'today_refund_orders': today_refunds['orders'],
                'today_subsidy_paid': -(today_subsidy['paid'] or 0) if today_subsidy is not None else None,
                'today_subsidy_recovered': (today_subsidy['recovered'] or 0) if today_subsidy is not None else None,
                'today_subsidy_coin_units_per_coin': today_subsidy['coin_units_per_coin'] if today_subsidy else None,
                'snapshot_at': snapshot_at.isoformat(),
                'timezone': str(zone),
                'pending_paid_total': pending_paid['total'],
                'pending_paid_overdue': pending_paid['overdue'],
                'pending_paid_routes': {'staff': pending_paid['staff'], 'public': pending_paid['public']},
                'pending_unpaid_total': orders.filter(status=Order.Status.PENDING, payment_status=Order.PaymentStatus.UNPAID).count(),
                'pending_report_total': operational_reports.filter(status=ProviderReport.Status.PENDING).count() if 'report:view' in permissions else None,
                'pending_subsidy_total': pending_subsidies['total'] if pending_subsidies is not None else None,
                'pending_subsidy_amount': pending_subsidies['amount'] if pending_subsidies is not None else None,
                'pending_subsidy_coin_units_per_coin': subsidy_units,
                'pending_report_order_blocked_total': operational_reports.filter(pending_report_order_block_q(operational_reports)).count() if 'report:view' in permissions else None,
                'unreplied_evaluation_total': Evaluation.objects.filter(reply_content='', voided_at__isnull=True, order__direct_payment__isnull=True).count() if 'evaluation:view' in permissions else None,
                'pending_withdraw_total': pending_withdrawals['total'] if pending_withdrawals is not None else None,
                'pending_withdraw_unclaimed': pending_withdrawals['unclaimed'] if pending_withdrawals is not None else None,
                'pending_withdraw_mine': pending_withdrawals['mine'] if pending_withdrawals is not None else None,
                'pending_claim_total': pending_claims['pending'] if pending_claims is not None else None,
                'fulfilling_claim_total': pending_claims['fulfilling'] if pending_claims is not None else None,
                'pending_tag_review_total': pending_tag_reviews,
                'ready_tag_review_total': ready_tag_reviews,
                'open_aftersale_order_total': orders.filter(Exists(AfterSale.objects.filter(order_id=OuterRef('pk'), status='OPEN'))).count() if 'order:view' in permissions else None,
                'legacy_team_inflight_total': orders.filter(escort_mode=Order.EscortMode.DOUBLE, requires_boss_selection=False,
                    status__in=[Order.Status.GRABBED, Order.Status.IN_SERVICE]).count() if 'order:view' in permissions else None,
                'pending_reservation_total': Reservation.objects.filter(status=Reservation.Status.PENDING).count() if 'order:view' in permissions else None,
                'confirmed_reservation_total': Reservation.objects.filter(status=Reservation.Status.CONFIRMED).count() if 'order:view' in permissions else None,
                'unread_chat_session_total': ChatSession.objects.filter(unread_support__gt=0).count() if 'chat:view' in permissions else None,
                'daily_new_orders': [
                    {'date': (first_day + timedelta(days=i)).isoformat(),
                     'count': daily_counts.get(first_day + timedelta(days=i), 0),
                     'net_amount': daily_net_amounts.get(first_day + timedelta(days=i), 0)}
                    for i in range(7)
                ],
                'order_coin_units_per_coin': order_units,
                'order_amount_total': paid_amount,
                'gift_order_net_amount': convert_coin_units(paid['gift_amount'] or 0, LEGACY_COIN_UNITS, order_units),
                'paid_amount_total': paid_amount,
                'paid_order_total': paid['count'],
                'order_status': status_map,
                'recent_orders': (AdminOrderWithIdentitySerializer if 'order:view' in permissions else AdminOrderSerializer)(
                    orders.select_related('customer', 'customer_account', 'provider__escort_profile', 'provider_account__escort_profile', 'source_order').prefetch_related('providers__provider_account__escort_profile', 'providers__provider__escort_profile').order_by('-created_at')[:10],
                    many=True, context={'_order_amount_units': order_units},
                ).data,
            },
        })


# ---------------- 陪玩数据看板 ----------------
class PlayerDashboardView(APIView):
    """陪玩维度经营聚合看板。

    - KPI/排行榜：按「已支付」订单口径(payment_status=PAID)，支持日期区间筛选。
    - 二次 KPI（押金/罚款/奖励/钱包/冻结/已结算工资）：取全量当前快照，不受日期筛选影响。
    - 男陪/女陪：按陪玩档案 gender(MALE/FEMALE)拆分，UNKNOWN 计入总额但不进男女拆分。
    """

    permission_classes = [IsConsoleUser]

    def get(self, request):
        if 'player_dashboard:view' not in get_user_permissions(request.account):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)

        snapshot_at = timezone.now()
        from orders.refunds import PAID_STATES
        order_qs = Order.objects.filter(payment_status__in=PAID_STATES, direct_payment__isnull=True)
        date_range = DashboardRangeSerializer(data=request.query_params)
        date_range.is_valid(raise_exception=True)
        start_date = date_range.validated_data.get('start_date')
        end_date = date_range.validated_data.get('end_date')
        if start_date:
            order_qs = order_qs.filter(created_at__date__gte=start_date)
        if end_date:
            order_qs = order_qs.filter(created_at__date__lte=end_date)

        kpi, rank, income_review, income_units = player_order_metrics(order_qs)
        return Response({
            'code': 0,
            'data': {
                'snapshot_at': snapshot_at.isoformat(),
                'timezone': str(timezone.get_current_timezone()),
                'kpi': kpi,
                'secondary': self._build_secondary(),
                'rank': rank,
                'income_review': income_review,
                'income_coin_units_per_coin': income_units,
            },
        })

    @staticmethod
    def _build_secondary():
        from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

        escort_agg = EscortProfile.objects.aggregate(
            total_deposit=Sum('deposit_paid'),
            total_penalty=Sum('total_penalty'),
            total_reward=Sum('total_reward'),
            deposit_tail=Sum('deposit_paid_tail_hundredths'),
            penalty_tail=Sum('total_penalty_tail_hundredths'),
            reward_tail=Sum('total_reward_tail_hundredths'),
        )
        wallets = list(Wallet.objects.filter(
            Q(account__account_type=ClubAccount.AccountType.PROVIDER)
            | Q(account__isnull=True, user__role=User.Role.PROVIDER),
        ).order_by().values('coin_units_per_coin').annotate(balance=Sum('balance'), frozen=Sum('frozen_amount')))
        withdrawals = list(WithdrawRequest.objects.filter(
            Q(workflow_version=1, status=WithdrawRequest.Status.APPROVED)
            | Q(workflow_version=2, status__in=(WithdrawRequest.Status.PLATFORM_APPROVED,
                WithdrawRequest.Status.PAYMENT_UNKNOWN, WithdrawRequest.Status.PAID)),
        ).order_by().values('coin_units_per_coin').annotate(amount=Sum('amount')))
        fields = ('deposit', 'penalty', 'reward')
        precise = (any(escort_agg[f'{key}_tail'] for key in fields)
                   or any(row['coin_units_per_coin'] == COIN_HUNDREDTHS for row in wallets + withdrawals))
        units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
        totals = {f'total_{key}': convert_coin_units(escort_agg[f'total_{key}'] or 0, LEGACY_COIN_UNITS, units)
                  + (escort_agg[f'{key}_tail'] or 0) for key in fields}
        balance = sum(convert_coin_units(row['balance'], row['coin_units_per_coin'], units) for row in wallets)
        frozen = sum(convert_coin_units(row['frozen'], row['coin_units_per_coin'], units) for row in wallets)
        settled = sum(convert_coin_units(row['amount'], row['coin_units_per_coin'], units) for row in withdrawals)
        return {
            **totals,
            **({'coin_units_per_coin': units} if precise else {}),
            'total_wallet': balance + frozen,
            'frozen_amount': frozen,
            'settled_salary': settled,
        }

# ---------------- 封禁 / 解封（老板与陪玩共用） ----------------
# 在途订单数超过这个上限就不再逐条列号，避免把几百个单号糊到前端提示框里。
_BAN_BLOCKING_ORDER_SAMPLE = 20


def _actor_has_perm(request, code):
    """判断当前请求者是否持有某权限点。

    与 ``HasConsolePerm`` 同源：超管在 legacy 兼容开关下直接放行，
    其余走 ``get_account_permissions``。用于 action 内部的**二次**细粒度判定
    （例如 force 强制封禁需要比进入 action 更高的权限）。
    """
    if (
        getattr(settings, 'LEGACY_FORCE_AUTH_COMPAT', False)
        and getattr(request.user, 'is_superuser', False)
    ):
        return True
    account = getattr(request, 'account', None)
    if account is None:
        return False
    return code in get_account_permissions(account)


def _summarize_orders(queryset):
    """把在途订单查询集汇总成「真实总数 + 采样列表」。

    总数与采样必须分开算：拿 ``len(采样)`` 当总数，在超过 20 笔时会给运营
    一个错的数字（真有 25 笔却提示「还有 20 笔」）。

    Returns:
        tuple[int, list[tuple[int, str]]]: ``(真实总数, 采样的 (id, order_no) 列表)``，
            采样最多 ``_BAN_BLOCKING_ORDER_SAMPLE`` 条。
    """
    total = queryset.count()
    if not total:
        return 0, []
    sample = list(
        queryset.order_by('-created_at')
        .values_list('id', 'order_no')[:_BAN_BLOCKING_ORDER_SAMPLE]
    )
    return total, sample


def _provider_active_orders(account):
    """账户作为**陪玩**的在途订单。

    口径完全复用 ``orders.services.active_orders_for``，双陪订单的
    ``OrderProvider`` 次陪维度也在内，不在这里重写 Q 条件。
    """
    return _summarize_orders(active_orders_for(account))


def _customer_active_orders(account):
    """账户作为**顾客（老板）**的在途订单。

    仅用于封禁成功后回传 ``orphaned_order_*`` 提示，**不参与阻断**。
    """
    return _summarize_orders(
        Order.objects.filter(
            customer_account=account, status__in=ACTIVE_ORDER_STATUSES,
        )
    )


def _capacity_reject_reason(account_id, *, display_name='', exclude_order_ids=()):
    """产能闸门：把一笔订单交给该陪玩前问一句「他还接得下吗」。

    陪玩端自助抢单（``orders.views.GrabOrderView``）和 C 端派单
    (``orders.views``) 都查 :attr:`Order.MAX_CONCURRENT_ORDERS`，唯独后台的
    三条派单入口（指派 / 转单 / 快捷派单）从来不查——客服可以把第 4、第 5 单
    压给同一个人，绕过全站唯一的产能保护。这个 helper 就是给那三条补上的，
    口径与 ``orders.services.count_active_orders`` 同源，不另写 Q 条件。

    Args:
        account_id: 目标陪玩的 ``ClubAccount`` 主键。
        display_name: 用于拼报错文案的展示名；留空回落「该陪玩」。
        exclude_order_ids: 计数时排除的订单。**调用方几乎总要传当前这笔单**，
            原因见下。

    为什么必须能排除当前订单：``active_orders_for`` 的条件是
    ``provider_account`` 外键 **或** ``OrderProvider`` 中间表命中，转单场景下
    转入方很可能**已经在本单里**（双陪把 A 转给同单的 B；或同一批次把多名旧
    打手转给同一个新人——``transfer`` 的 ``seen_new`` 只 add 不查重）。不排除
    本单就会把「他已经在跑的这一单」当成「他又要多背一单」，误判超限。排除后
    语义收敛成一句话：**他在别的单上是不是已经占满了**。

    为什么判定是 ``>=`` 而不是 ``>``：``others`` 是排除本单后的数量，接下这单
    之后总数是 ``others + 1``；要求 ``others + 1 <= MAX`` 即 ``others < MAX``，
    取反就是 ``others >= MAX``。

    事务中的最终校验必须先取得 ``lock_provider_dispatch`` 名额锁。
    ``active_orders_for`` 会排除已转出或已结算的成员明细。

    Returns:
        str | None: 还接得下返回 ``None``；超限返回给客服看的拒绝理由。
    """
    others = count_capacity_orders(
        account_id=account_id, exclude_order_ids=exclude_order_ids,
    )
    from orders.capacity import current_capacity_limit
    capacity_limit = current_capacity_limit()
    if others < capacity_limit:
        return None
    who = display_name or '该陪玩'
    return (
        f'{who}已达同时进行 {capacity_limit} 单上限'
        f'（当前在途 {others} 单）'
    )


def _do_ban(request, account, *, role):
    """执行封禁的公共流程，返回 DRF ``Response``。

    Args:
        request: DRF 请求。
        account: 被封禁的 ``ClubAccount``。
        role: ``'provider'`` 或 ``'boss'``，决定在途订单查哪个维度、是否阻断。

    两侧行为**有意不同**：

    - ``provider``：查陪玩维度（含双陪次席），有在途就**硬阻断 409**；
    - ``boss``：查顾客维度，**不阻断**，照常封禁，只在成功响应里回传
      ``orphaned_order_*``，让客服当场看见自己刚让哪几单失去了顾客侧。

    老板侧不阻断是刻意的，不是漏了，理由记在这里免得后人「补全」回去：

    1. 用户拍板的硬阻断只针对「有在途订单的**陪玩**」，扩到老板是自行加需求；
    2. 封老板的典型场景是欺诈/盗刷/拒付，客服要的是立刻生效。老板侧频繁弹 409
       会把客服训练成无脑勾 force，**连带陪玩侧那道真正重要的闸门一起失效**。
       一道所有人都习惯性绕过的闸门比没有闸门更糟；
    3. 老板只要挂一笔单不结就能让自己封不掉，等于给作恶者护身符。

    信息给到人，决策权留给人，不制造习惯化。

    其余规则：
      - 原因必填，空则 400；
      - 带 ``force=true`` 可跳过在途拦截，但需额外持有 ``user:ban_force``，
        否则 403。注意「有没有 force 权限」必须在「有没有在途订单」之前判，
        否则无权限者能靠观察 409 与 403 的响应差异探出目标是否在接单；
      - 重复封禁不报错：apply_ban 会收口旧记录并继承封禁前快照。

    真实 HTTP 状态码而非仅 envelope code：AdminAuditLog 中间件只对
    ``status_code < 400`` 落审计，被拦截的封禁本就没发生，不该留下成功流水。
    """
    payload = BanActionSerializer(data=request.data)
    payload.is_valid(raise_exception=True)

    reason = (payload.validated_data.get('reason') or '').strip()
    if not reason:
        return Response({'code': 400, 'msg': '封禁原因必填'}, status=400)
    expires_at = payload.validated_data.get('expires_at')
    if expires_at is not None and expires_at <= timezone.now():
        return Response({'code': 400, 'msg': '自动解封时间必须晚于当前时间'}, status=400)

    force = truthy(request.data.get('force', False))
    if force and not _actor_has_perm(request, 'user:ban_force'):
        return Response(
            {'code': 403, 'msg': '无强制封禁权限（user:ban_force）'}, status=403,
        )

    if role == 'provider':
        ensure_provider_dispatch_locks([account.pk])
    try:
        with transaction.atomic():
            # All dispatch paths acquire this same per-provider lock before
            # checking eligibility and claiming capacity. Hold it through the
            # active-order check and account update so a non-forced ban cannot
            # use a count made stale by a concurrently committed assignment.
            # The ban must not lock an order row after taking this lock: the
            # assignment lock order is order -> provider capacity lock.
            if role == 'provider':
                lock_provider_dispatch([account.pk])
                active_count, active_sample = _provider_active_orders(account)
            else:
                # Boss bans intentionally do not block on active orders.
                active_count, active_sample = _customer_active_orders(account)

            if role == 'provider' and not force and active_count:
                return Response({
                    'code': 409,
                    'msg': f'该账户还有 {active_count} 笔在途订单，请先处理完再封禁',
                    'data': {
                        'active_order_count': active_count,
                        'active_order_ids': [row[0] for row in active_sample],
                        'active_order_nos': [row[1] for row in active_sample],
                        'truncated': active_count > len(active_sample),
                    },
                }, status=409)

            ban = apply_ban(
                account,
                reason=reason,
                operator=getattr(request, 'legacy_user', None),
                operator_account=getattr(request, 'account', None),
                expires_at=expires_at,
            )
    except ValueError as exc:
        return Response({'code': 400, 'msg': str(exc)}, status=400)

    data = BanRecordSerializer(ban).data
    if active_count:
        # 封禁已生效，但这几单的一侧当事人刚被锁掉，交给人去善后。
        data['orphaned_order_count'] = active_count
        data['orphaned_order_ids'] = [row[0] for row in active_sample]
        data['orphaned_order_nos'] = [row[1] for row in active_sample]
        data['orphaned_truncated'] = active_count > len(active_sample)
    return Response({'code': 0, 'data': data})


def _do_unban(request, account):
    """执行解封的公共流程，返回 DRF ``Response``。

    幂等：账户当前没有生效封禁时返回成功（code 0），不报错——运营重复点两次
    「解封」不该看到红色报错，且并发下第二次请求本就无事可做。
    """
    payload = BanActionSerializer(data=request.data)
    payload.is_valid(raise_exception=True)
    reason = (payload.validated_data.get('reason') or '').strip()

    ban = active_ban_for(account)
    if ban is None:
        return Response({'code': 0, 'data': None, 'msg': '该账户当前没有生效的封禁'})

    ban = lift_ban(
        ban,
        lifted_by=getattr(request, 'legacy_user', None),
        lifted_by_account=getattr(request, 'account', None),
        reason=reason,
    )
    return Response({'code': 0, 'data': BanRecordSerializer(ban).data})


def _ban_history(view, account):
    records = AccountBan.objects.filter(account=account).select_related(
        'account', 'operator_account', 'lifted_by_account',
    ).order_by('-banned_at', '-id')
    page = view.paginate_queryset(records)
    response = view.get_paginated_response(BanRecordSerializer(page, many=True).data)
    active = records.filter(status=AccountBan.Status.ACTIVE).first()
    response.data['data']['active'] = BanRecordSerializer(active).data if active else None
    response.data['data']['account_active'] = account.is_active
    response.data['data']['can_login'] = account.can_login
    return response


class BanViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """封禁审计列表：只读，供后台追溯谁在何时因何封了谁。

    写入一律走 users/escorts 的 ban/unban action，这里不开任何写口子，
    否则「审计表」自己就能被改，审计也就没了意义。
    """

    serializer_class = BanRecordSerializer
    default_perm = 'user:view'

    def get_queryset(self):
        qs = AccountBan.objects.select_related(
            'account', 'operator', 'operator_account',
            'lifted_by', 'lifted_by_account',
        ).order_by('-banned_at')
        account_id = self.request.query_params.get('account_id')
        if account_id:
            qs = qs.filter(account_id=account_id)
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        return qs


# ---------------- 用户 ----------------
class UserViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminUserSerializer
    # post 仅为 ban/unban 两个 action 开放；本 ViewSet 不提供 create。
    http_method_names = ['get', 'patch', 'put', 'post', 'head', 'options']
    default_perm = 'user:view'
    required_perms = {
        'update': 'user:edit',
        'partial_update': 'user:edit',
        'ban': 'user:ban',
        'unban': 'user:ban',
        'retire': 'user:retire',
        'retire_preview': 'user:retire',
    }

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Serialize profile edits with VIP recalculation so an older form
        # cannot write the previous grade back after a concurrent change.
        from engagement.models import ClubOperationConfig
        from engagement.services import config
        from engagement.vip_transition import transition_guard_enabled
        has_invite = ('invite_code' in request.query_params
                      or isinstance(request.data, Mapping) and 'invite_code' in request.data)
        if transition_guard_enabled():
            config()
            ClubOperationConfig.objects.select_for_update().get(pk=1)
            if not has_invite:
                list(ClubAccount.objects.select_for_update().filter(pk=kwargs.get('pk'),
                    account_type=ClubAccount.AccountType.BOSS).values_list('pk', flat=True))
        if has_invite:
            from .invite_referral_binding import bind_invite
            return bind_invite(request, self.get_object().pk)
        return super().update(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def retire(self, request, pk=None):
        from engagement.retirement import retire
        if request.data.get('confirm') is not True:
            raise rest_serializers.ValidationError('请确认退店清空内容')
        account = retire(self.get_object(), request.account, request.data.get('reason'),
                         request.data.get('confirmation_token'))
        return Response({'code': 0, 'msg': '业务权益已重置，历史订单和财务记录已保留',
            'data': {'business_cycle':account.business_cycle}})

    @action(detail=True, methods=['get'], url_path='retire-preview')
    def retire_preview(self, request, pk=None):
        from engagement.retirement import preview_retirement
        return Response({'code': 0, 'data': preview_retirement(self.get_object(), request.account)})

    def create(self, request, *args, **kwargs):
        """显式关闭建号入口：老板账户由老板端注册产生，后台不许凭空造。"""
        return Response({'code': 405, 'msg': '不支持在后台创建老板账户'}, status=405)

    def get_queryset(self):
        # 老板信息管理：仅业务账户中的老板，不含陪玩和后台人员。
        qs = (
            ClubAccount.objects.filter(account_type=ClubAccount.AccountType.BOSS)
            .select_related('wallet', 'boss_type', 'inviter')
            .order_by('-created_at')
        )
        # 编号 / 昵称 / 手机号 三个独立条件，相互 AND 叠加（支持输入即查提示）
        boss_no = self.request.query_params.get('boss_no')
        if boss_no:
            qs = qs.filter(account_no__icontains=boss_no)
        nickname = self.request.query_params.get('nickname')
        if nickname:
            qs = qs.filter(nickname__icontains=nickname)
        keyword = self.request.query_params.get('keyword', '').strip()
        if keyword:
            qs = qs.filter(Q(nickname__icontains=keyword) | Q(username__icontains=keyword)
                           | Q(account_no__icontains=keyword))
        phone = self.request.query_params.get('phone')
        if phone:
            qs = qs.filter(phone__icontains=phone)
        is_active = self.request.query_params.get('is_active')
        if is_active is not None and is_active != '':
            qs = qs.filter(is_active=truthy(is_active))
        return qs

    @action(detail=True, methods=['post'])
    def ban(self, request, pk=None):
        """封禁老板账户：必须给原因，落 AccountBan 审计记录。

        老板侧**不做在途订单阻断**（理由见 ``_do_ban`` docstring），
        但会在成功响应里回传 orphaned_order_* 供客服善后。
        """
        return _do_ban(request, self.get_object(), role='boss')

    @action(detail=True, methods=['post'])
    def unban(self, request, pk=None):
        """解封老板账户：幂等，按封禁前快照回滚开关。"""
        return _do_unban(request, self.get_object())

    @action(detail=True, methods=['get'], url_path='ban-history')
    def ban_history(self, request, pk=None):
        return _ban_history(self, self.get_object())


# ---------------- 陪玩 ----------------
class EscortViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminEscortSerializer
    http_method_names = ['get', 'patch', 'put', 'post', 'head', 'options']
    default_perm = 'escort:view'
    required_perms = {
        'create': 'escort:edit',
        'update': 'escort:edit',
        'partial_update': 'escort:edit',
        'verify': 'escort:verify',
        'dispose': 'escort:dispose',
        # 押金退还是出账动作，与奖惩分开授权：能改档案的人未必能动押金池。
        'deposit_refund': 'escort:deposit_refund',
        'deposit_topups': 'escort:deposit_topup',
        # 封禁权限点跨老板/陪玩共用一套，运营心智里「封人」就是一件事。
        'ban': 'user:ban',
        'unban': 'user:ban',
    }

    def get_paginated_response(self, data):
        from wallet.config_amounts import config_coin_units

        response = super().get_paginated_response(data)
        response.data['data']['coin_units_per_coin'] = config_coin_units()
        return response

    def _require_current_editor(self, request, *, message):
        from rest_framework.exceptions import PermissionDenied

        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            actor = ClubAccount.objects.filter(pk=request.account.pk, account_type=ClubAccount.AccountType.STAFF,
                business_cycle=request.account.business_cycle).first()
            if 'escort:edit' not in get_account_permissions(actor):
                raise PermissionDenied(message)

    def update(self, request, *args, **kwargs):
        if not isinstance(request.data, Mapping) or not {'price_per_hour', 'qualifications'}.intersection(request.data):
            return super().update(request, *args, **kwargs)
        if 'avatar' in request.data:
            # First-use inserts reference the account and must precede the wallet book gate.
            self.avatar_account_id = self.get_object().account_id
            ensure_provider_dispatch_locks([self.avatar_account_id], include_capacity=False)
        with transaction.atomic():
            from wallet.book_write_gate import admit_wallet_write

            admit_wallet_write()
            self._require_current_editor(request, message='本店陪玩档案编辑权限已变化，请重新登录核对')
            response = super().update(request, *args, **kwargs)
            self._record_price_config(request, response.data['data'], response.status_code)
            return response

    @staticmethod
    def _record_price_config(request, profile, status_code):
        from .middleware import masked_audit_body
        from wallet.money import LEGACY_COIN_UNITS

        json_request = request.content_type.split(';', 1)[0] == 'application/json'
        values = masked_audit_body(request.data) if json_request else {}
        values.pop('qualification_prices', None)
        values.pop('price_per_hour', None)
        values['coin_units_per_coin'] = profile.get('coin_units_per_coin', LEGACY_COIN_UNITS)
        if request.method != 'POST' and 'price_per_hour' in request.data:
            values['price_per_hour'] = profile['price_per_hour']
        if 'qualifications' in request.data:
            values['qualification_prices'] = [{'id': item['id'], 'price_per_hour': item['price_per_hour']}
                                              for item in profile['qualifications']]
        AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=request.account,
            operator_name=(request.account.nickname or request.account.username)[:150], method=request.method,
            path=request.path[:255], resource='escorts', object_id=str(profile['id']), request_body=values,
            status_code=status_code, ip=request.META.get('REMOTE_ADDR') or None)
        request._request._business_audit_recorded = True

    @action(detail=True, methods=['get'], url_path='ban-history')
    def ban_history(self, request, pk=None):
        profile = self.get_object()
        if not profile.account_id:
            return Response({'code': 400, 'msg': '该陪玩尚未绑定业务账户'}, status=400)
        return _ban_history(self, profile.account)

    @action(detail=True, methods=['get', 'post'], url_path='deposit-refund')
    def deposit_refund(self, request, pk=None):
        """押金退还：把陪玩已缴押金按金额退回其钱包（DP-1）。

        账务编排全部收敛在 ``console.deposit_refund.refund_deposit``，
        这里只做路由层的前置分支与 ``{code,data,msg}`` 信封包装。
        """
        try:
            profile = self.get_object()
        except Http404:
            return Response({'code': 404, 'msg': '陪玩不存在'})
        if profile.account_id is None:
            return Response({'code': 403, 'msg': '该陪玩未绑定业务账户'})

        if request.method == 'GET':
            from .deposit_refund import preview_deposit_refund
            return Response({'code': 0, 'data': preview_deposit_refund(profile)})
        return self._deposit_refund_with_receipt(request, profile)

    def _deposit_refund_with_receipt(self, request, profile):
        from django.db import DatabaseError
        from wallet.money import COIN_HUNDREDTHS
        from .deposit_refund import verify_return_receipt

        if request.data.get('coin_units_per_coin') in (COIN_HUNDREDTHS, str(COIN_HUNDREDTHS)):
            response = self._recover_precise_deposit_refund(request, profile)
        else:
            response = self._recover_legacy_deposit_refund(request, profile)
        if response.data.get('errorCode') == 'FUND_ALREADY_PROCESSED':
            original = response.data['fundResult']
            data = original.get('data') if isinstance(original, dict) else None
            try:
                verify_return_receipt(profile, request, data)
            except ValueError as exc:
                return error_response(409, 'DEPOSIT_REFUND_RECEIPT_REVIEW', str(exc))
            except DatabaseError:
                return error_response(503, 'WALLET_BOOK_READ_UNAVAILABLE', '原押金退还暂不可核对，可按原号重试')
        return response

    @recover_fund_result('deposit_refund')
    def _recover_legacy_deposit_refund(self, request, profile):
        return self._post_deposit_refund(request, profile)

    @recover_fund_result('deposit_refund.precise')
    def _recover_precise_deposit_refund(self, request, profile):
        return self._post_deposit_refund(request, profile)

    def _post_deposit_refund(self, request, profile):
        from .deposit_refund import refund_deposit
        from wallet.money import LEGACY_COIN_UNITS
        from wallet.receipts import fund_success

        def record_receipt(scope, data):
            fund_success(request, scope, data=data, msg='押金退还成功')

        code, msg, data = refund_deposit(
            request,
            profile_id=profile.pk,
            amount=request.data.get('amount', 0),
            reason=request.data.get('reason', ''),
            client_request_id=request.data.get('client_request_id'),
            coin_units_per_coin=request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS),
            record_receipt=record_receipt,
        )
        response = {'code': code, 'msg': msg, 'data': data}
        if code in (400, 403, 404, 409):
            response['errorCode'] = 'DEPOSIT_REFUND_REFUSED'
        return Response(response)

    @action(detail=True, methods=['get', 'post'], url_path='deposit-topups')
    def deposit_topups(self, request, pk=None):
        from .cash_deposit import list_topups, register_topup
        profile = self.get_object()
        return list_topups(request, profile) if request.method == 'GET' else register_topup(request, profile.pk)

    @action(detail=True, methods=['post'])
    def ban(self, request, pk=None):
        """封禁陪玩：作用于其绑定的业务账户。"""
        profile = self.get_object()
        if profile.account_id is None:
            return Response(
                {'code': 400, 'msg': '该陪玩尚未绑定业务账户，无法封禁'}, status=400,
            )
        return _do_ban(request, profile.account, role='provider')

    @action(detail=True, methods=['post'])
    def unban(self, request, pk=None):
        """解封陪玩：幂等，按封禁前快照回滚开关。"""
        profile = self.get_object()
        if profile.account_id is None:
            return Response(
                {'code': 400, 'msg': '该陪玩尚未绑定业务账户，无法解封'}, status=400,
            )
        return _do_unban(request, profile.account)

    def get_queryset(self):
        qs = EscortProfile.objects.select_related(
            'account__wallet', 'user__wallet',
        ).prefetch_related('game_categories', 'service_items','qualifications__game_category').order_by('-created_at')
        from users.qualifications import filtered_qualifications
        qualification_filter=filtered_qualifications(self.request.query_params,minimum=False)
        if qualification_filter is not None:qs=qs.filter(qualification_filter).distinct()
        gender=self.request.query_params.get('gender')
        if gender:qs=qs.filter(gender=gender)
        pass_tier=self.request.query_params.get('pass_tier')
        if pass_tier=='NONE':qs=qs.filter(Q(pass_tier='')|Q(pass_expires_at__lte=timezone.now())|Q(pass_expires_at__isnull=True))
        elif pass_tier:qs=qs.filter(pass_tier=pass_tier,pass_expires_at__gt=timezone.now())
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        verified = self.request.query_params.get('is_verified')
        if verified is not None and verified != '':
            qs = qs.filter(is_verified=truthy(verified))
        account_username = self.request.query_params.get('account_username')
        if account_username is not None:
            account_username = account_username.strip()
            if not account_username or len(account_username) > 150:
                raise rest_serializers.ValidationError('登录账号参数无效')
            qs = qs.filter(account__username=account_username)
        game_id = self.request.query_params.get('game_category')
        if game_id:
            if not game_id.isascii() or not game_id.isdigit() or len(game_id) > 18:
                raise rest_serializers.ValidationError('游戏类目参数无效')
            qs = qs.filter(game_categories__id=int(game_id)).distinct()
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(display_name__icontains=keyword)
                | Q(account__username__icontains=keyword)
                | Q(account__phone__icontains=keyword)
            )
        return qs

    def create(self, request, *args, **kwargs):
        """客服后台为陪玩开户：建 PROVIDER 账号 + 陪玩档案（钱包由信号自动创建）。"""
        from .closure_recharge_accounts import account_create_closure_refusal
        from wallet.book_write_gate import admit_wallet_write
        denied = account_create_closure_refusal()
        if denied is not None:
            return denied
        with transaction.atomic():
            admit_wallet_write()
            self._require_current_editor(request, message='本店开户权限已变化，请重新登录核对')
            denied = account_create_closure_refusal()
            if denied is not None:
                return denied
            serializer = AdminCreateEscortSerializer(data=request.data, context={'request': request})
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            account = ClubAccount.objects.create_account(
                username=data['username'],
                password=data['password'],
                nickname=data.get('nickname', ''),
                phone=data.get('phone') or None,
                account_type=ClubAccount.AccountType.PROVIDER,
                is_openid_bound=False,
            )
            user = User.objects.create_user(
                username=data['username'],
                password=data['password'],
                nickname=data.get('nickname', ''),
                phone=data.get('phone') or None,
                role=User.Role.PROVIDER,
                is_openid_bound=False,
            )
            LegacyAccountMap.objects.create(
                legacy_user_id=user.id,
                account=account,
                legacy_role=User.Role.PROVIDER,
            )
            profile = EscortProfile.objects.create(
                user=user,
                account=account,
                display_name=data['display_name'],
                gender=data.get('gender', EscortProfile.Gender.UNKNOWN),
                city=data.get('city', ''),
                escort_no=data.get('escort_no', ''),
                level=data.get('level'),
                deposit_required=data.get('deposit_required', 0),
                deposit_mode=data.get('deposit_mode', 'CASH'),
                avatar=data.get('avatar'),
                avatar_source='STAFF_UPLOAD' if data.get('avatar') else 'UNKNOWN',
                intro_video=data.get('intro_video'),
                cheat_proof=data.get('cheat_proof'),
            )
            game_categories = data.get('game_categories')
            if game_categories:
                profile.game_categories.set(game_categories)
            service_items = data.get('service_items')
            if service_items:
                profile.service_items.set(service_items)
            from users.qualification_serializers import save_qualifications
            if 'qualifications' in data:save_qualifications(profile,data['qualifications'])
            # 头像同步回填到 CustomUser.avatar_url，供 C 端订单/评价展示
            if profile.avatar:
                avatar_url = build_media_url(request, profile.avatar)
                account.avatar_url = avatar_url
                account.save(update_fields=['avatar_url'])
                user.avatar_url = avatar_url
                user.save(update_fields=['avatar_url'])
            Wallet.objects.filter(user=user).update(account=account)
            from common.compliance import record_content_receipt
            display_name_result = getattr(serializer, '_compliance_results', {}).get('PROVIDER_DISPLAY_NAME')
            if display_name_result is not None:
                record_content_receipt(
                    'escort_profile', profile.pk, 'PROVIDER_DISPLAY_NAME',
                    display_name_result, actor_account=request.account,
                )
            result = AdminEscortSerializer(profile, context=serializer.context).data
            if 'qualifications' in data:
                self._record_price_config(request, result, 201)
            return Response({'code': 0, 'data': result}, status=201)

    @action(detail=True, methods=['post'])
    def verify(self, request, pk=None):
        profile = self.get_object()
        profile.is_verified = truthy(request.data.get('is_verified', True))
        profile.save(update_fields=['is_verified'])
        return Response({'code': 0, 'data': self.get_serializer(profile).data})

    @action(detail=True, methods=['get', 'post'])
    def dispose(self, request, pk=None):
        if request.method == 'GET':
            return self._dispose_quote(request)
        profile = self.get_object()
        result = self._post_dispose(request, profile)
        from wallet.money import COIN_HUNDREDTHS
        precise = request.data.get('coin_units_per_coin') in (COIN_HUNDREDTHS, str(COIN_HUNDREDTHS))
        if (settings.WALLET_BOOK_WRITE_GATE_ENABLED or precise) and result.data.get('errorCode') == 'FUND_ALREADY_PROCESSED':
            from django.db import DatabaseError, InterfaceError
            from .dispose_receipts import verify_dispose_receipt
            try:
                verify_dispose_receipt(request, profile, result.data.get('fundResult'))
            except ValueError as exc:
                return error_response(409, 'DISPOSE_RECEIPT_REVIEW', str(exc))
            except (DatabaseError, InterfaceError):
                return error_response(503, 'WALLET_BOOK_READ_UNAVAILABLE', '原奖罚回执暂不可核对，可按原号重试')
        return result

    @wallet_book_read
    def _dispose_quote(self, request):
        from wallet.models import new_wallet_coin_units
        from wallet.money import LEGACY_COIN_UNITS

        profile = self.get_object()
        try:
            wallet = get_wallet(user_id=profile.user_id, account_id=profile.account_id, create=False, bind_missing=False)
        except WalletAddressingError:
            return Response({'code': 409, 'msg': '陪玩钱包归属待核对'}, status=409)
        units = wallet.coin_units_per_coin if wallet else (
            new_wallet_coin_units() if settings.WALLET_BOOK_WRITE_GATE_ENABLED else LEGACY_COIN_UNITS)
        return Response({'code': 0, 'data': {'profile_id': profile.pk, 'coin_units_per_coin': units}})

    @recover_fund_result('admin.dispose')
    def _post_dispose(self, request, profile):
        from wallet.book_write_gate import admit_wallet_write
        from wallet.models import new_wallet_coin_units
        from wallet.money import (COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT, LEGACY_COIN_UNITS,
                                  coin_amount_limit, convert_coin_units, submitted_coin_units)
        from .dispose_receipts import require_dispose_operator

        dispose_type = request.data.get('dispose_type')
        dispose_type = dispose_type.strip().upper() if isinstance(dispose_type, str) else ''
        if dispose_type not in DisposeRecord.DisposeType.values:
            return Response({'code': 400, 'errorCode': 'DISPOSE_REFUSED', 'msg': '请选择奖励或罚款'})
        try:
            units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            raw = request.data.get('amount')
            if units == COIN_HUNDREDTHS and type(raw) is not int and not (
                    isinstance(raw, str) and raw.isascii() and raw.isdigit()):
                raise ValueError('百分位金额须为整数')
            amount = rest_serializers.IntegerField(min_value=1, max_value=coin_amount_limit(units)).run_validation(raw)
        except (rest_serializers.ValidationError, ValueError):
            return Response({'code': 400, 'errorCode': 'DISPOSE_REFUSED', 'msg': f'请输入合法的{current_currency_name()}金额'})
        reason = request.data.get('reason', '')
        if not isinstance(reason, str) or len(reason.strip()) > 255:
            return Response({'code': 400, 'errorCode': 'DISPOSE_REFUSED', 'msg': '原因须为255字以内的文本'})
        reason = reason.strip()

        is_reward = dispose_type == DisposeRecord.DisposeType.REWARD
        signed = amount if is_reward else -amount
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        original_cycle = profile.account.business_cycle if book_enabled and profile.account_id else None

        lifecycle_provider = None
        if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
            lifecycle_provider = ClubAccount.objects.filter(pk=profile.account_id,
                account_type=ClubAccount.AccountType.PROVIDER).first()
            if not lifecycle_provider:
                return Response({'code': 409, 'msg': '陪玩账号归属待核对'}, status=409)
            try:
                ensure_provider_lifecycle(lifecycle_provider)
            except ProviderLifecycleError:
                return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验，请联系客服'}, status=503)

        with transaction.atomic():
            admit_wallet_write()
            if lifecycle_provider is not None:
                from club_accounts.provider_lifecycle import lock_provider_operation
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验，请联系客服'}, status=503)
                if not ClubAccount.objects.filter(pk=lifecycle_provider.pk,
                        account_type=ClubAccount.AccountType.PROVIDER, license_membership_active=True,
                        business_cycle=lifecycle_provider.business_cycle).exists():
                    return Response({'code': 409, 'msg': '陪玩账号周期已变化，请重新核对'}, status=409)
            locked_profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            if (locked_profile.account_id, locked_profile.user_id) != (profile.account_id, profile.user_id):
                return Response({'code': 409, 'msg': '陪玩档案归属已变化，请重新核对'}, status=409)
            if book_enabled:
                require_dispose_operator(request)
                current_provider = ClubAccount.objects.filter(pk=locked_profile.account_id,
                    account_type=ClubAccount.AccountType.PROVIDER, business_cycle=original_cycle,
                    license_membership_active=True).exists()
                if not current_provider:
                    return error_response(409, 'DISPOSE_REFUSED', '原陪玩账号周期待核对')
            replayed, duplicate_reason = peek_fund_write(account=request.account, request_id=request.data.get('client_request_id'))
            if replayed:
                return Response({'code': 409, 'msg': duplicate_reason}, status=409)
            wallet = get_wallet(
                user_id=locked_profile.user_id,
                account_id=locked_profile.account_id,
                for_update=True, create=not book_enabled, bind_missing=not book_enabled,
            )
            if book_enabled:
                if wallet and not wallet.is_active:
                    return error_response(409, 'DISPOSE_REFUSED', '陪玩钱包归属或状态待核对')
                if wallet is None or not wallet.account_id or not wallet.user_id:
                    current_units = wallet.coin_units_per_coin if wallet else new_wallet_coin_units()
                    if current_units != units:
                        return error_response(409, 'WALLET_UNIT_CHANGED', '钱包记账单位已变化，请刷新后重新确认')
                    if not LegacyAccountMap.objects.filter(account_id=locked_profile.account_id,
                            legacy_user_id=locked_profile.user_id).exists():
                        return error_response(409, 'DISPOSE_REFUSED', '陪玩钱包归属待核对')
                    wallet = get_wallet(user_id=locked_profile.user_id, account_id=locked_profile.account_id, for_update=True)
                require_dispose_operator(request)
            if wallet.coin_units_per_coin != units:
                transaction.set_rollback(True)
                return error_response(409, 'WALLET_UNIT_CHANGED', '钱包记账单位已变化，请刷新后重新确认')
            if wallet.balance + signed < 0:
                transaction.set_rollback(True)
                return Response({'code': 400, 'errorCode': 'DISPOSE_REFUSED', 'msg': '罚款后余额不能为负'})
            if wallet.balance + signed > coin_amount_limit(units):
                transaction.set_rollback(True)
                return Response({'code': 400, 'errorCode': 'DISPOSE_REFUSED', 'msg': '奖励后余额超过系统范围'})
            total_field = 'total_reward' if is_reward else 'total_penalty'
            tail_field = f'{total_field}_tail_hundredths'
            total = convert_coin_units(getattr(locked_profile, total_field), LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            total += getattr(locked_profile, tail_field) + convert_coin_units(amount, units, COIN_HUNDREDTHS)
            if total > coin_amount_limit(COIN_HUNDREDTHS):
                transaction.set_rollback(True)
                return Response({'code': 400, 'errorCode': 'DISPOSE_REFUSED', 'msg': '奖罚累计超过系统范围'})
            allowed, duplicate_reason = claim_fund_write(
                account=request.account, request_id=request.data.get('client_request_id'),
                scope='admin.dispose', fingerprint=f'{profile.pk}:{dispose_type}:{amount}:{reason}',
            )
            if not allowed:
                transaction.set_rollback(True)
                return Response({'code': 409, 'msg': duplicate_reason}, status=409)
            balance_before = wallet.balance
            wallet.balance += signed
            wallet.save(update_fields=['balance'])

            tx = Transaction.objects.create(
                wallet=wallet,
                amount=signed,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.REWARD if is_reward else Transaction.TxType.PENALTY,
                balance_before=balance_before,
                balance_after=wallet.balance,
                remark=reason or ('奖励' if is_reward else '罚款'),
                operator=request.legacy_user,
                operator_account=request.account,
            )

            whole, tail = divmod(total, COIN_HUNDREDTHS_PER_LEGACY_UNIT)
            setattr(locked_profile, total_field, whole)
            setattr(locked_profile, tail_field, tail)
            locked_profile.save(update_fields=[total_field, tail_field])

            record = DisposeRecord.objects.create(
                user_id=profile.user_id,
                account_id=wallet.account_id,
                dispose_type=dispose_type,
                amount=amount,
                coin_units_per_coin=units,
                reason=reason,
                operator=request.legacy_user,
                operator_account=request.account,
                transaction=tx,
            )
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            return fund_success(request, 'admin.dispose', data={
                'record': AdminDisposeRecordSerializer(record).data,
                'balance_after': wallet.balance,
                **({'coin_units_per_coin': units, 'profile_id': profile.pk} if units != LEGACY_COIN_UNITS else {}),
            }, msg='奖罚已记账')


# ---------------- 订单 ----------------
class EvaluationViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """评价管理：作废时保留评价和已关联售后。"""

    serializer_class = AdminEvaluationSerializer
    default_perm = 'evaluation:view'
    required_perms = {
        'reply': 'evaluation:reply',
        'destroy': 'evaluation:delete',
    }

    def get_queryset(self):
        qs = (
            Evaluation.objects.select_related('customer', 'customer_account', 'provider', 'provider_account', 'order')
            .prefetch_related('order__providers')
            .order_by('-created_at')
        )
        def account_match(role, field, value):
            return Q(**{f'{role}_account__{field}__icontains': value}) | (
                Q(**{f'{role}_account__isnull': True}) & Q(**{f'{role}__{field}__icontains': value})
            )
        score = self.request.query_params.get('score')
        if score:
            qs = qs.filter(score=score)
        low_rating = self.request.query_params.get('low_rating')
        if low_rating is not None:
            if parse_flag(low_rating) is not True:
                raise rest_serializers.ValidationError({'low_rating': '仅支持筛选低星评价'})
            qs = qs.filter(voided_at__isnull=True).filter(
                Q(score__lte=2) | Q(skill_score__lte=2) | Q(attitude_score__lte=2)
                | Q(communication_score__lte=2))
        aftersale_state = self.request.query_params.get('low_rating_aftersale_state')
        if aftersale_state is not None:
            if aftersale_state not in ('OPENED', 'ATTACHED', 'CLOSED', 'EXPIRED', 'INELIGIBLE'):
                raise rest_serializers.ValidationError({'low_rating_aftersale_state': '低星售后状态无效'})
            qs = qs.filter(low_rating_aftersale_state=aftersale_state)
        only_unreplied = self.request.query_params.get('only_unreplied')
        if truthy(only_unreplied):
            qs = qs.filter(reply_content='', voided_at__isnull=True)
        if self.request.query_params.get('exclude_direct_test') == '1':
            qs = qs.filter(order__direct_payment__isnull=True)
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(order__order_no__icontains=keyword)
                | account_match('customer', 'username', keyword)
                | account_match('customer', 'nickname', keyword)
                | account_match('provider', 'username', keyword)
                | account_match('provider', 'nickname', keyword)
                | Q(Exists(OrderProvider.objects.filter(order_id=OuterRef('order_id'),
                    provider_id=OuterRef('provider_id'), released_at__isnull=True,
                    provider_name_snapshot__icontains=keyword)))
                | Q(order__provider_id=F('provider_id'), order__provider_name_snapshot__icontains=keyword)
            )
        order_no = self.request.query_params.get('order_no')
        if order_no:
            qs = qs.filter(order__order_no__icontains=order_no)
        customer_username = self.request.query_params.get('customer_username')
        if customer_username:
            qs = qs.filter(account_match('customer', 'username', customer_username))
        customer_nickname = self.request.query_params.get('customer_nickname')
        if customer_nickname:
            qs = qs.filter(account_match('customer', 'nickname', customer_nickname))
        provider_username = self.request.query_params.get('provider_username')
        if provider_username:
            qs = qs.filter(account_match('provider', 'username', provider_username))
        provider_nickname = self.request.query_params.get('provider_nickname')
        if provider_nickname:
            qs = qs.filter(account_match('provider', 'nickname', provider_nickname))
        return qs

    @action(detail=True, methods=['post'])
    def reply(self, request, pk=None):
        content = request.data.get('reply_content', '')
        if not isinstance(content, str) or len(content.strip()) > 1000:
            return Response({'code': 400, 'msg': '回复内容须为1000字以内的文本'})
        content = content.strip()
        if not content:
            return Response({'code': 400, 'msg': '回复内容不能为空'})
        evaluation = self.get_object()
        from orders.evaluation_replies import reply_notice_preview, valid_reply_version, write_reply_if_current
        version = request.data.get('reply_version')
        if not valid_reply_version(version):
            return Response({'code': 400, 'msg': '请刷新评价后再回复'}, status=400)
        with transaction.atomic():
            reply_order = Order.objects.select_for_update().get(pk=evaluation.order_id)
            if not write_reply_if_current(evaluation, content, version, 'STAFF'):
                return error_response(409, 'EVALUATION_REPLY_CONFLICT', '回复已变化，请读取最新内容后核对')
            from site_messages.evaluation_reply_notice import (enabled as reply_notice_enabled,
                record as record_reply_notice, schedule_immediate as schedule_reply_notice)
            reply_preview = reply_notice_preview(evaluation)
            if reply_notice_enabled():
                record_reply_notice(evaluation, reply_order, staff=True, boss_preview=reply_preview)
            else:
                schedule_reply_notice(evaluation, reply_order, staff=True, boss_preview=reply_preview)
            transaction.on_commit(lambda: notify_order_update(Order.objects.get(pk=evaluation.order_id)))
            transaction.on_commit(notify_evaluation_update)
        return Response({
            'code': 0,
            'data': self.get_serializer(evaluation).data,
            'msg': '已回复',
        })

    def destroy(self, request, *args, **kwargs):
        from orders.evaluation_replies import valid_reply_version
        version = request.data.get('reply_version')
        if not valid_reply_version(version):
            return Response({'code': 400, 'msg': '请刷新评价后再作废'}, status=400)
        reason = request.data.get('void_reason')
        if not isinstance(reason, str) or not 2 <= len(reason.strip()) <= 1000:
            return Response({'code': 400, 'msg': '请填写 2 至 1000 字作废原因'}, status=400)
        with transaction.atomic():
            evaluation = get_object_or_404(Evaluation.objects.select_for_update(), pk=kwargs['pk'])
            if evaluation.reply_version != version or evaluation.voided_at is not None:
                return error_response(409, 'EVALUATION_REPLY_CONFLICT', '回复已变化，请读取最新评价后核对')
            evaluation.voided_at = timezone.now()
            evaluation.void_reason = reason.strip()
            evaluation.voided_by = request.account
            evaluation.reply_version += 1
            evaluation.save(update_fields=['voided_at', 'void_reason', 'voided_by', 'reply_version', 'updated_at'])
            refresh_escort_rating(evaluation.provider_id, provider_account_id=evaluation.provider_account_id)
            order_id = evaluation.order_id
            transaction.on_commit(lambda: notify_order_update(Order.objects.get(pk=order_id)))
            transaction.on_commit(notify_evaluation_update)
        return Response({'code': 0, 'data': self.get_serializer(evaluation).data, 'msg': '已作废'})


# ---------------- 钱包 ----------------
class WalletViewSet(WalletBookReadViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminWalletSerializer
    default_perm = 'wallet:view'
    required_perms = {'adjust': 'wallet:adjust', 'recharge': 'wallet:recharge', 'recharge_packages': 'wallet:recharge', 'recharge_quote': 'wallet:recharge',
                      'wechat_recharge_receipts': 'wallet:recharge', 'post_wechat_recharge': 'wallet:recharge',
                      'reconcile_wechat_recharge_order': 'wallet:recharge',
                      'platform_topup': 'wallet:adjust'}

    @action(detail=False, methods=['get', 'post'], url_path=r'wechat-recharge-orders/(?P<intent_id>[0-9]{1,19})/reconcile')
    def reconcile_wechat_recharge_order(self, request, intent_id):
        from wallet.wechat_recharge_models import WeChatRechargeIntent
        from wallet.wechat_recharge_posting import _require_recharge_actor
        from wallet.wechat_recharge_views import reconcile_wechat_recharge, staff_recharge_snapshot

        if request.method in ('GET', 'HEAD'):
            intent = get_object_or_404(WeChatRechargeIntent.objects.select_related(
                'buyer', 'channel_receipt__recharge', 'channel_receipt__closure_refund'), pk=intent_id)
            return Response({'code': 0, 'data': staff_recharge_snapshot(intent)}, headers={'Cache-Control': 'no-store'})
        intent = get_object_or_404(WeChatRechargeIntent, pk=intent_id)
        return reconcile_wechat_recharge(intent, request.store,
                                         authorize_close=lambda: _require_recharge_actor(request.account),
                                         refresh_unposted=True)

    @action(detail=False, methods=['get'], url_path='wechat-recharge-receipts')
    def wechat_recharge_receipts(self, request):
        from wallet.wechat_recharge_models import WeChatRechargeIntent
        from wallet.wechat_recharge_views import staff_recharge_snapshot

        page = rest_serializers.IntegerField(min_value=1, max_value=100000).run_validation(request.query_params.get('page', 1))
        receipts = Q(channel_receipt__isnull=False, channel_receipt__recharge__isnull=True,
                     channel_receipt__closure_refund__isnull=True)
        observations = Q(channel_receipt__isnull=True) & (~Q(refund_observation='') | Q(refund_transaction_id__isnull=False))
        orders = WeChatRechargeIntent.objects.filter(receipts | observations).select_related(
            'buyer', 'channel_receipt__closure_refund').order_by('-channel_receipt__pk', '-pk')
        results = []
        for intent in orders[(page - 1) * 30:page * 30]:
            snapshot = staff_recharge_snapshot(intent)
            paid_at = intent.channel_receipt.paid_at if snapshot['paid_fen'] is not None else None
            results.append({'intent_id': intent.pk, 'buyer_account_id': intent.buyer_id,
                'buyer_account_no': intent.buyer.account_no, 'paid_fen': snapshot['paid_fen'],
                'wechat_transaction_id': snapshot['wechat_transaction_id'], 'paid_at': paid_at, 'status': snapshot['status']})
        return Response({'code': 0, 'data': {'page': page, 'total': orders.count(), 'results': results}},
                        headers={'Cache-Control': 'no-store'})

    @action(detail=False, methods=['post'], url_path=r'wechat-recharge-receipts/(?P<intent_id>\d+)/post')
    def post_wechat_recharge(self, request, intent_id):
        from wallet.wechat_recharge import RechargeIntentConflict
        from wallet.wechat_recharge_posting import post_verified_recharge

        try:
            record = post_verified_recharge(intent_id, actor=request.account)
        except RechargeIntentConflict as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        return Response({'code': 0, 'data': {'record': AdminRechargeRecordSerializer(record).data}},
                        headers={'Cache-Control': 'no-store'})

    @action(detail=False, methods=['get'], url_path='platform-funds')
    def platform_funds(self, request):
        if not getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
            return Response({'code': 0, 'data': {'enabled': False}})
        return self._platform_funds(request)

    @wallet_book_read
    def _platform_funds(self, request):
        from orders.subsidies import pending_subsidy_shares, subsidy_funds, with_subsidy_obligation
        from wallet.models import new_wallet_coin_units
        from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
        unpaid = with_subsidy_obligation(pending_subsidy_shares())
        totals = unpaid.aggregate(orders=Count('subsidy__order_id', distinct=True), amount=Sum('obligation_hundredths'),
                                  unknown=Count('id', filter=Q(obligation_hundredths__isnull=True)))
        raw_page = request.query_params.get('pending_page', '1')
        if not raw_page.isascii() or not raw_page.isdigit() or len(raw_page) > 9 or int(raw_page) < 1:
            return Response({'code': 400, 'msg': '待结算页码无效'}, status=400)
        pages = max(1, (totals['orders'] + 9) // 10)
        page = min(int(raw_page), pages)
        pending = {'order_count': totals['orders'], 'amount': None if totals['unknown'] else totals['amount'] or 0, 'orders': [],
                   'page': page, 'pages': pages}
        if 'order:view' in get_account_permissions(request.account):
            rows = (unpaid.values('subsidy__order_id', 'subsidy__order__order_no',
                                  'subsidy__order__service_name_snapshot', 'subsidy__order__status')
                    .annotate(amount=Sum('obligation_hundredths'), unknown=Count('id', filter=Q(obligation_hundredths__isnull=True)))
                    .order_by('subsidy__order_id')[(page - 1) * 10:page * 10])
            pending['orders'] = [{'id': row['subsidy__order_id'], 'order_no': row['subsidy__order__order_no'],
                'service_name': row['subsidy__order__service_name_snapshot'], 'status': row['subsidy__order__status'],
                'amount': None if row['unknown'] else row['amount']} for row in rows]
        wallet = Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME).first()
        units = wallet.coin_units_per_coin if wallet else new_wallet_coin_units()
        for row in [pending, *pending['orders']]:
            try:
                row['amount'] = (None if row['amount'] is None else
                                 convert_coin_units(row['amount'], COIN_HUNDREDTHS, units))
            except ValueError:
                row['amount'] = None
        if not wallet:
            return Response({'code': 0, 'data': {'enabled': True, 'wallet_id': None,
                'funds_status': 'NOT_INITIALIZED', 'balance': None, 'deposits': None,
                'available': None, 'pending': pending, 'coin_units_per_coin': units}})
        return Response({'code': 0, 'data': {'enabled': True, 'wallet_id': wallet.pk,
            'funds_status': 'AVAILABLE', **subsidy_funds(wallet), 'pending': pending,
            **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {})}})

    @action(detail=False, methods=['post'], url_path='platform-topup')
    def platform_topup(self, request):
        from rest_framework import serializers
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        from wallet.models import IdempotencyKey
        from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, coin_cash_parts, submitted_coin_units
        from wallet.services import normalize_request_id
        try:
            units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            limit = coin_amount_limit(units)
            amount = serializers.IntegerField(min_value=1, max_value=limit).run_validation(request.data.get('amount'))
        except (serializers.ValidationError, ValueError):
            return Response({'code': 400, 'msg': '请输入合法的补入金额'})
        _, tail = coin_cash_parts(amount, units)
        if tail:
            return Response({'code': 400, 'msg': '线下实收人民币须精确到分'}, status=400)
        reference = request.data.get('reference')
        if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 64:
            return Response({'code': 400, 'msg': '请填写1至64字线下资金凭据编号'})
        reference = reference.strip()
        request_id = request.data.get('client_request_id')
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
            return Response({'code': 400, 'msg': '缺少入账操作凭证'})
        scope = 'admin.platform_topup'
        fingerprint = f'{units}:{amount}:{reference}'

        def replay(*, lock=False):
            query = IdempotencyKey.objects.filter(account=request.account, request_id=normalize_request_id(request_id))
            prior = (query.select_for_update() if lock else query).first()
            if not prior:
                return None
            result = prior.response
            if prior.scope == scope and result is None:
                return Response({'code': 409, 'msg': '原补入未保存可核对回执，请核查线下凭据和流水'}, status=409)
            if prior.scope != scope or prior.request_fingerprint != fingerprint:
                return Response({'code': 409, 'msg': '该请求编号已使用或原补入内容不同'}, status=409)
            if (not isinstance(result, dict) or result.get('coin_units_per_coin') != units
                    or type(result.get('wallet_id')) is not int or type(result.get('transaction_id')) is not int
                    or result.get('amount') != amount or result.get('reference') != reference
                    or type(result.get('balance')) is not int or not 0 <= result['balance'] <= limit):
                return Response({'code': 409, 'msg': '原补入回执待核对'}, status=409)
            credit = Transaction.objects.filter(pk=result['transaction_id'], wallet_id=result['wallet_id'],
                wallet__user__username=settings.PLATFORM_SYSTEM_USERNAME, external_tx_id=reference,
                coin_units_per_coin=units, operator_account=request.account, amount=amount, reversal_of__isnull=True,
                order__isnull=True, remark=f'平台线下补入：{reference}',
                tx_type=Transaction.TxType.ADJUST, status=Transaction.Status.SUCCESS).first()
            if (not credit or credit.balance_after != result['balance'] or credit.reversals.exists()
                    or credit.balance_before + credit.amount != credit.balance_after):
                return Response({'code': 409, 'msg': '原补入流水待核对'}, status=409)
            return Response({'code': 0, 'data': result, 'msg': '平台资金已登记入账'})

        restored = replay()
        if restored is not None:
            return restored
        if not getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
            return Response({'code': 400, 'msg': '平台补贴功能尚未开放'})
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                restored = replay()
                if restored is not None:
                    return restored
                raise
            from orders.financial_lock import lock_order_money
            lock_order_money()
            wallet = get_platform_wallet(for_update=True)
            restored = replay(lock=True)
            if restored is not None:
                return restored
            if wallet.coin_units_per_coin != units:
                return error_response(409, 'WALLET_UNIT_CHANGED', '店币金额单位已变化，请刷新平台资金')
            if Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.ADJUST,
                                          external_tx_id=reference, status=Transaction.Status.SUCCESS).exists():
                return Response({'code': 409, 'msg': '该线下凭据已登记，请核对平台流水'}, status=409)
            if not wallet.is_active or wallet.balance + amount > limit:
                return Response({'code': 400, 'msg': '入账后平台余额超过系统范围'})
            allowed, reason = claim_fund_write(account=request.account, request_id=request_id,
                scope=scope, fingerprint=fingerprint)
            if not allowed:
                return Response({'code': 409, 'msg': reason}, status=409)
            before = wallet.balance
            wallet.balance += amount
            wallet.save(update_fields=['balance'])
            tx = Transaction.objects.create(wallet=wallet, amount=amount, coin_units_per_coin=units, tx_type=Transaction.TxType.ADJUST,
                balance_before=before, balance_after=wallet.balance, external_tx_id=reference,
                remark=f'平台线下补入：{reference}', operator=request.legacy_user, operator_account=request.account)
            result = {'wallet_id': wallet.pk, 'transaction_id': tx.pk, 'balance': wallet.balance,
                      'coin_units_per_coin': units, 'amount': amount, 'reference': reference}
            changed = IdempotencyKey.objects.filter(account=request.account, request_id=normalize_request_id(request_id),
                scope=scope, response__isnull=True).update(request_fingerprint=fingerprint, response=result)
            if changed != 1:
                raise serializers.ValidationError('补入请求和入账回执待核对')
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda: notify_wallet_update(wallet))
        return Response({'code': 0, 'data': result, 'msg': '平台资金已登记入账'})

    @action(detail=False, methods=['get'], url_path='recharge-packages')
    @wallet_book_read
    def recharge_packages(self, request):
        from engagement.models import RechargePackage
        from engagement.recharge_pricing import project_recharge_package, recharge_package_units

        units = recharge_package_units()
        packages = RechargePackage.objects.filter(active=True).values('id', 'amount', 'gift_amount')
        return Response({'code': 0, 'data': [{**project_recharge_package(row, units),
            'coin_units_per_coin': units, 'points_rule': 'VIP_AT_PAYMENT'} for row in packages]})

    @action(detail=False, methods=['get'], url_path='recharge-quote')
    def recharge_quote(self, request):
        from engagement.recharge_pricing import recharge_quote
        from rest_framework import serializers
        from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, submitted_coin_units
        try:
            units = submitted_coin_units(request.query_params.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            amount = serializers.IntegerField(min_value=1, max_value=coin_amount_limit(units)).run_validation(
                request.query_params.get('amount'))
            quote = recharge_quote(amount, units)
        except (serializers.ValidationError, ValueError):
            return Response({'code': 400, 'msg': '充值金额或门店预存档位无效，请核对'}, status=400)
        return Response({'code': 0, 'data': quote})

    def get_queryset(self):
        # 按门店业务身份区分钱包；陪玩只能调账，不能普通充值。
        from rest_framework.exceptions import ValidationError
        account_type = self.request.query_params.get('account_type', 'BOSS')
        if account_type not in ('BOSS', 'PROVIDER'):
            raise ValidationError('请选择老板或打手钱包')
        role = User.Role.CUSTOMER if account_type == 'BOSS' else User.Role.PROVIDER
        qs = (
            Wallet.objects.filter(Q(account__account_type=account_type) | Q(account__isnull=True, user__role=role))
            .select_related('user', 'user__boss_type', 'account', 'account__boss_type')
            .order_by('-updated_at')
        )
        # 统一关键词在账户标识中任一匹配，仍与独立条件和账户类型叠加。
        keyword = (self.request.query_params.get('keyword') or '').strip()
        if keyword:
            qs = qs.filter(
                Q(account__account_no__icontains=keyword)
                | Q(account__isnull=True, user__boss_no__icontains=keyword)
                | Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | Q(account__phone__icontains=keyword)
                | (Q(account__isnull=True) & (Q(user__username__icontains=keyword)
                    | Q(user__nickname__icontains=keyword) | Q(user__phone__icontains=keyword)))
            )
        # 编号 / 昵称 / 手机号 三个独立条件，相互 AND 叠加（支持输入即查提示）
        boss_no = self.request.query_params.get('boss_no')
        if boss_no:
            qs = qs.filter(Q(account__account_no__icontains=boss_no) | Q(account__isnull=True, user__boss_no__icontains=boss_no))
        nickname = self.request.query_params.get('nickname')
        if nickname:
            qs = qs.filter(Q(account__nickname__icontains=nickname) | Q(account__isnull=True, user__nickname__icontains=nickname))
        phone = self.request.query_params.get('phone')
        if phone:
            qs = qs.filter(Q(account__phone__icontains=phone) | Q(account__isnull=True, user__phone__icontains=phone))
        return qs

    @action(detail=True, methods=['post'])
    def adjust(self, request, pk=None):
        from rest_framework import serializers
        from wallet.adjustment_receipts import (AdjustmentReceiptError, SCOPE, adjustment_fingerprint,
                                                find_adjustment_receipt, save_adjustment_receipt)
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, submitted_coin_units
        try:
            units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            limit = coin_amount_limit(units)
            amount = serializers.IntegerField(min_value=-limit, max_value=limit).run_validation(request.data.get('amount'))
        except (serializers.ValidationError, ValueError):
            return Response({'code': 400, 'msg': f'请输入合法的{current_currency_name()}调账金额'})
        if amount == 0:
            return Response({'code': 400, 'msg': '调账金额不能为 0'})
        remark = (request.data.get('remark') or '').strip()[:255]
        if not remark:
            return Response({'code': 400, 'msg': '请填写调账原因'}, status=400)
        from engagement.models import PointFundingLot
        balance_kind = request.data.get('balance_kind') or PointFundingLot.Kind.PREPAID
        valid_kinds = {PointFundingLot.Kind.PREPAID, PointFundingLot.Kind.GIFT, PointFundingLot.Kind.COMPENSATION}
        if balance_kind not in valid_kinds:
            return Response({'code': 400, 'msg': '请选择有效的资金类型'}, status=400)

        key = request.data.get('client_request_id')
        fingerprint = adjustment_fingerprint(pk, amount, balance_kind, remark, units)

        def replay(*, lock=False):
            try:
                result = find_adjustment_receipt(request.account, key, fingerprint, pk, amount, remark, units, lock=lock)
            except AdjustmentReceiptError as exc:
                return Response({'code': 409, 'msg': str(exc)}, status=409)
            if result is not None:
                return Response({'code': 0, 'data': result, 'replayed': True, 'msg': '已恢复原调账回执'})
            return None

        recovered = replay()
        if recovered is not None:
            return recovered
        lifecycle_provider = None
        wallet_identity = None
        if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            wallet_identity = Wallet.objects.filter(pk=pk).values(
                'account_id', 'account__account_type', 'user__role').first()
            if wallet_identity and (wallet_identity['account__account_type'] == ClubAccount.AccountType.PROVIDER
                                    or (not wallet_identity['account_id'] and wallet_identity['user__role'] == User.Role.PROVIDER)):
                lifecycle_provider = ClubAccount.objects.filter(pk=wallet_identity['account_id'],
                    account_type=ClubAccount.AccountType.PROVIDER).first()
                if not lifecycle_provider:
                    return Response({'code': 409, 'msg': '陪玩钱包账号归属待核对'}, status=409)
                from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
                try:
                    ensure_provider_lifecycle(lifecycle_provider)
                except ProviderLifecycleError:
                    return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验，请稍后重试'}, status=503)
        try:
            with transaction.atomic():
                admit_wallet_write()
                if lifecycle_provider:
                    from club_accounts.provider_lifecycle import lock_provider_operation, provider_membership_current
                    try:
                        lock_provider_operation(lifecycle_provider)
                    except ProviderLifecycleError:
                        return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验，请稍后重试'}, status=503)
                wallet = get_object_or_404(Wallet.objects.select_for_update().filter(
                    Q(account__account_type__in=(ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER))
                    | Q(account__isnull=True, user__role__in=(User.Role.CUSTOMER, User.Role.PROVIDER))
                ), pk=pk)
                is_provider = (wallet.account.account_type == ClubAccount.AccountType.PROVIDER if wallet.account_id
                               else wallet.user.role == User.Role.PROVIDER)
                if wallet_identity is not None and (wallet.account_id != wallet_identity['account_id']
                        or is_provider != (wallet_identity['account__account_type'] == ClubAccount.AccountType.PROVIDER
                                           or (not wallet_identity['account_id'] and wallet_identity['user__role'] == User.Role.PROVIDER))):
                    return Response({'code': 409, 'msg': '钱包归属已变化，请刷新后重试'}, status=409)
                if is_provider and balance_kind != PointFundingLot.Kind.PREPAID:
                    return Response({'code': 400, 'msg': '陪玩钱包调账不支持老板资金类型'}, status=400)
                recovered = replay(lock=True)
                if recovered is not None:
                    return recovered
                if wallet.coin_units_per_coin != units:
                    return error_response(409, 'WALLET_COIN_UNITS_CHANGED', '钱包记账单位已变化，请刷新后核对调账金额')
                if lifecycle_provider and (wallet.account_id != lifecycle_provider.pk
                                           or not provider_membership_current(lifecycle_provider)):
                    return Response({'code': 409, 'msg': '陪玩账号或钱包归属已变化，请刷新后重试'}, status=409)
                if not wallet.is_active:
                    return Response({'code': 403, 'msg': '该钱包已停用，无法调账'}, status=403)
                if wallet.balance + amount < 0:
                    return Response({'code': 400, 'msg': '调账后余额不能为负'})
                if wallet.balance + amount > limit:
                    return Response({'code': 400, 'msg': '调账后余额超过系统范围'}, status=400)
                if amount > 0 and not wallet.account_id and balance_kind != PointFundingLot.Kind.PREPAID:
                    return Response({'code': 400, 'msg': '该旧账号尚未关联门店账户，暂不能登记赠送或赔款'}, status=400)
                allowed, reason = claim_fund_write(
                    account=request.account, request_id=key, scope=SCOPE,
                )
                if not allowed:
                    return Response({'code': 409, 'msg': reason}, status=409)
                balance_before = wallet.balance
                wallet.balance += amount
                wallet.save(update_fields=['balance'])
                tx = Transaction.objects.create(
                    wallet=wallet,
                    amount=amount,
                    coin_units_per_coin=units,
                    tx_type=Transaction.TxType.ADJUST,
                    balance_before=balance_before,
                    balance_after=wallet.balance,
                    remark=remark,
                    operator=request.legacy_user,
                    operator_account=request.account,
                )
                if not is_provider:
                    from engagement.services import record_wallet_adjustment
                    record_wallet_adjustment(wallet=wallet, tx=tx, kind=balance_kind)
                result = save_adjustment_receipt(request.account, key, fingerprint, wallet, tx)
                if units == LEGACY_COIN_UNITS:
                    result = {**self.get_serializer(wallet).data, **result}
                from wallet.notifier import notify_wallet_update
                transaction.on_commit(lambda: notify_wallet_update(wallet))
        except WalletBookWritePaused:
            recovered = replay()
            if recovered is not None:
                return recovered
            raise
        return Response({'code': 0, 'data': result, 'msg': '调账成功'})

    @action(detail=False, methods=['post'])
    def recharge(self, request):
        """确认企微客服收款，并按 1:10 兑换规则录入浪花。

        用户标识收口：前端 user 选择器返回 ``ClubAccount.id``，统一用 ``account_id``
        字段透传；legacy ``CustomUser.id`` 仍可由 ``user_id`` 字段兼容传入（旧后台 /
        内部工具）。两者是不同的 ID 空间，分字段传入可彻底避免"两套 ID 空间错充"。
        """
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        from wallet.recharge_receipts import (
            RechargeReplayError, find as find_recharge, fingerprints as recharge_fingerprints,
            receipt_key, restore_by_receipt, save as save_recharge_receipt,
        )
        from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, submitted_coin_units
        try:
            units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        limit = coin_amount_limit(units)
        key = request.data.get('client_request_id')
        trade_no = str(request.data.get('trade_no') or '').strip()
        proof_for_receipt = request.FILES.get('proof_image')
        signatures = recharge_fingerprints(request.data, proof_for_receipt, units=units)
        request_fingerprint, receipt_fingerprint = signatures

        def replay_response(record):
            from wallet.models import RechargeGiftApproval
            approval = getattr(record, 'gift_approval', None)
            return Response({'code': 0, 'msg': '已恢复原充值结果，本次未重复入账', 'data': {
                'wallet': self.get_serializer(record.recharge_tx.wallet).data,
                'record': AdminRechargeRecordSerializer(record).data,
                'credited_coins': record.total_amount // record.coin_units_per_coin, 'exchange_rate': 10,
                'gift_approval_pending': bool(approval and approval.status == RechargeGiftApproval.Status.PENDING),
                'replayed': True}})

        try:
            prior = find_recharge(request.account, key, signatures)
            if prior is None:
                prior = restore_by_receipt(request.account, key, trade_no, signatures)
        except RechargeReplayError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        if prior:
            return replay_response(prior)

        # 原成功回执已在上方恢复；从这里开始才属于新增充值。
        from .closure_recharge_accounts import recharge_closure_refusal
        denied = recharge_closure_refusal()
        if denied is not None:
            return denied

        account_id = request.data.get('account_id')
        user_id = request.data.get('user_id')
        target_account = None
        if account_id not in (None, ''):
            raw = str(account_id)
            if not raw.isascii() or not raw.isdigit() or len(raw) > 19 or not 0 < int(raw) <= 9223372036854775807:
                return Response({'code': 400, 'msg': '非法的用户标识'})
            target_account = ClubAccount.objects.filter(pk=int(raw)).first()
            if target_account is None:
                return Response({'code': 404, 'msg': '用户不存在'})
            if target_account.account_type != ClubAccount.AccountType.BOSS:
                return Response({'code': 403, 'msg': '仅老板可充值；陪玩钱包请按权限调账'}, status=403)
            if not target_account.is_active:
                return Response({'code': 403, 'msg': '该账号已停用，无法充值'}, status=403)
            mapping = LegacyAccountMap.objects.filter(account=target_account).first()
            linked_wallet = Wallet.objects.filter(account=target_account).first()
            if mapping and linked_wallet and linked_wallet.user_id and mapping.legacy_user_id != linked_wallet.user_id:
                return Response({'code': 409, 'msg': '账号与钱包归属不一致，请先核对'}, status=409)
            legacy_user_id = (linked_wallet.user_id if linked_wallet else None) or (mapping.legacy_user_id if mapping else None)
        elif user_id not in (None, ''):
            try:
                legacy_user_id = int(user_id)
            except (TypeError, ValueError):
                return Response({'code': 400, 'msg': '非法的用户标识'})
            target = User.objects.filter(pk=legacy_user_id).first()
            if not target:
                legacy_user_id = None
            elif target.role != User.Role.CUSTOMER:
                return Response({'code': 403, 'msg': '仅老板可充值；陪玩钱包请按权限调账'}, status=403)
            elif not target.is_active:
                return Response({'code': 403, 'msg': '该账号已停用，无法充值'}, status=403)
        else:
            return Response({'code': 400, 'msg': '请指定充值用户'})
        if legacy_user_id is None and target_account is None:
            return Response({'code': 404, 'msg': '账号尚未关联钱包，请联系客服核对'})

        from rest_framework import serializers
        try:
            amount = serializers.IntegerField(min_value=1, max_value=limit).run_validation(request.data.get('amount', 0))
            requested_gift = (serializers.IntegerField(min_value=0, max_value=limit).run_validation(request.data['gift_amount'])
                              if request.data.get('gift_amount') not in (None, '') else None)
        except serializers.ValidationError:
            return Response({'code': 400, 'msg': f'请输入合法的{current_currency_name()}金额'})
        if amount <= 0:
            return Response({'code': 400, 'msg': '实充金额必须大于 0'})
        remark = (request.data.get('remark') or '').strip()[:255]
        if len(trade_no) > 64:
            return Response({'code': 400, 'msg': '收款流水号不能超过64位'})
        proof_image = request.FILES.get('proof_image')
        if getattr(settings, 'REQUIRE_RECHARGE_PROOF', True) and (not trade_no or not proof_image):
            return Response({'code': 400, 'msg': '请填写收款流水号并上传收款凭证，核实收款后再充值'})
        if proof_image:
            from rest_framework import serializers
            try:
                serializers.ImageField(max_length=None).run_validation(proof_image)
            except (serializers.ValidationError, DjangoValidationError):
                return Response({'code': 400, 'msg': '收款凭证必须为有效图片'})

        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                try:
                    prior = find_recharge(request.account, key, signatures)
                except RechargeReplayError as exc:
                    return Response({'code': 409, 'msg': str(exc)}, status=409)
                if prior:
                    return replay_response(prior)
                raise
            if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
                from console.payroll_event_barrier import lock_payment_refund_events
                lock_payment_refund_events()
            from engagement.recharge_pricing import lock_recharge_packages, recharge_quote
            lock_recharge_packages()
            try:
                prior = find_recharge(request.account, key, signatures, lock=True)
                if prior is None:
                    prior = restore_by_receipt(request.account, key, trade_no, signatures, write_gate_held=True)
            except RechargeReplayError as exc:
                return Response({'code': 409, 'msg': str(exc)}, status=409)
            if prior:
                return replay_response(prior)
            from wallet.wechat_recharge_models import WeChatRechargeIntent
            if trade_no and WeChatRechargeIntent.objects.filter(
                Q(refund_transaction_id__iexact=trade_no)
                | (Q(channel_receipt__transaction_id__iexact=trade_no)
                   & (~Q(refund_observation='') | Q(channel_receipt__external_refunds__isnull=False)))
            ).exists():
                return error_response(409, 'WECHAT_RECHARGE_REFUND_REVIEW', '该微信交易已转入退款，须核对渠道结果后处理')
            # 等待档位/钱包锁期间可能开始闭店；持久回执之后再次守住新写。
            denied = recharge_closure_refusal()
            if denied is not None:
                return denied
            try:
                bonus = recharge_quote(amount, units)
            except ValueError as exc:
                return Response({'code': 409, 'msg': str(exc)}, status=409)
            expected_bonus_version = request.data.get('bonus_version')
            if expected_bonus_version and expected_bonus_version != bonus['version']:
                return error_response(409, 'RECHARGE_BONUS_CHANGED', '预存档位已变化，请重新核对赠送金额')
            pending_gift = requested_gift is not None and requested_gift != bonus['gift_amount']
            gift_amount = 0 if pending_gift else bonus['gift_amount']
            try:
                wallet = get_wallet(account_id=target_account.pk, user_id=legacy_user_id, for_update=True) if target_account else get_wallet(user_id=legacy_user_id, for_update=True)
            except WalletAddressingError:
                return Response({'code': 409, 'msg': '账号与钱包归属不一致，请先核对'}, status=409)
            if wallet.coin_units_per_coin != units:
                transaction.set_rollback(True)
                return error_response(409, 'RECHARGE_COIN_UNITS_CHANGED', '钱包记账单位已变化，请重新确认充值金额')
            # 旧 user_id 可能映射到陪玩的业务账户；不得借旧身份绕过限制。
            if wallet.account_id and wallet.account.account_type != ClubAccount.AccountType.BOSS:
                transaction.set_rollback(True)
                return Response({'code': 403, 'msg': '仅老板可充值；陪玩钱包请按权限调账'}, status=403)
            if not wallet.account_id and (gift_amount or pending_gift):
                transaction.set_rollback(True)
                return Response({'code': 409, 'msg': '该历史钱包尚未关联老板账号，请先核对后再登记赠送'}, status=409)
            if not wallet.is_active:
                return Response({'code': 403, 'msg': '该钱包已停用，无法充值'})
            recharge_cycle = None
            if wallet.account_id:
                # Retirement uses the same wallet -> account lock order.  A
                # successful request is replayed above before this check; a
                # new recharge must belong to the current active membership.
                recharge_account = ClubAccount.objects.select_for_update().filter(
                    pk=wallet.account_id, account_type=ClubAccount.AccountType.BOSS).first()
                if not recharge_account or not recharge_account.is_active or not recharge_account.license_membership_active:
                    transaction.set_rollback(True)
                    return Response({'code': 409, 'msg': '老板已退店或账号停用，请先恢复本店身份后充值'}, status=409)
                recharge_cycle = recharge_account.business_cycle
            if max(wallet.balance + amount + gift_amount, wallet.total_recharge + amount, wallet.total_gift + gift_amount) > limit:
                return Response({'code': 400, 'msg': '充值后余额或累计金额超过系统范围，请核对金额'})
            allowed, reason = claim_fund_write(
                account=request.account,
                request_id=key,
                scope='admin.recharge',
                fingerprint=f'{legacy_user_id if legacy_user_id is not None else "account:" + str(wallet.account_id)}:{amount}:{requested_gift}:{trade_no}',
            )
            if not allowed:
                return Response({'code': 409, 'msg': reason}, status=409)
            if trade_no:
                from wallet.store_card_receipts import claim_store_receipt
                try:
                    if not claim_store_receipt(trade_no, purpose='WALLET'):
                        raise ValueError('该收款流水已登记，请先核对原充值回执')
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return error_response(409, 'RECHARGE_RECEIPT_CLAIM_CONFLICT', str(exc))
            try:
                with transaction.atomic():
                    record = RechargeRecord.objects.create(
                        user_id=legacy_user_id, account_id=wallet.account_id,
                        account_business_cycle=recharge_cycle,
                        amount=amount, gift_amount=gift_amount, trade_no=trade_no,
                        bonus_snapshot=bonus,
                        receipt_key=receipt_key(trade_no), receipt_fingerprint=receipt_fingerprint if trade_no else None,
                        proof_image=proof_image, remark=remark,
                        operator=request.legacy_user, operator_account=request.account,
                    )
            except IntegrityError:
                transaction.set_rollback(True)
                return Response({'code': 409, 'msg': '该收款流水已入账，请勿重复充值'})
            from wallet.recharge_posting import post_recharge_assets
            post_recharge_assets(record, wallet, default_topup_remark=f'企微客服充值兑换{current_currency_name()}',
                                 default_gift_remark=f'客服赠送{current_currency_name()}')
            if pending_gift:
                from wallet.models import RechargeGiftApproval
                RechargeGiftApproval.objects.create(recharge=record, standard_amount=bonus['gift_amount'],
                                                     requested_amount=requested_gift)
            from engagement.services import record_recharge
            record_recharge(record)
            save_recharge_receipt(request.account, key, request_fingerprint, record)
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            # Bind the notice to this recharge's membership and currency.
            # A delayed callback must not deliver an old recharge to a boss
            # who has since left and rejoined the store.
            from site_messages.recharge_receipt_notice import enabled as recharge_notice_enabled
            if recharge_notice_enabled():
                from site_messages.recharge_receipt_notice import record as record_recharge_notice
                record_recharge_notice(record, gift_pending=bool(pending_gift))
            else:
                recharge_currency = current_currency_name()
                transaction.on_commit(lambda: _push_message_safe(
                    recipient_id=legacy_user_id, recipient_account_id=wallet.account_id, title='充值已到账',
                    preview=(f'客服确认收款，本金到账 {amount // units} {recharge_currency}，赠送待审批' if pending_gift
                             else f'客服确认收款，到账 {(amount + gift_amount) // units} {recharge_currency}'),
                    recipient_business_cycle=recharge_cycle, require_cycle=bool(wallet.account_id),
                ))

        return Response({
            'code': 0,
            'msg': '本金已到账，赠送待审批' if pending_gift else '已按 1:10 兑换规则入账店币',
            'data': {
                'wallet': self.get_serializer(wallet).data,
                'record': AdminRechargeRecordSerializer(record).data,
                'credited_coins': (amount + gift_amount) // units,
                'exchange_rate': 10,
                'gift_approval_pending': pending_gift,
            },
        })


class RechargeRecordViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """老板充值记录：列表 / 筛选。"""

    serializer_class = AdminRechargeRecordSerializer
    default_perm = 'recharge:view'
    required_perms = {'gift_decision': 'recharge:gift_approve'}

    @action(detail=True, methods=['post'], url_path='gift-decision')
    def gift_decision(self, request, pk=None):
        from wallet.models import RechargeGiftApproval
        from wallet.recharge_approval import RechargeApprovalError, resolve_recharge_gift
        decision = request.data.get('decision')
        reason = request.data.get('reason', '')
        if not isinstance(reason, str) or len(reason.strip()) > 255:
            return Response({'code': 400, 'msg': '审批说明不能超过 255 字'}, status=400)
        try:
            resolve_recharge_gift(pk, decision, reason.strip(), request.account, request.legacy_user)
        except RechargeGiftApproval.DoesNotExist:
            return Response({'code': 404, 'msg': '充值赠送审批不存在'}, status=404)
        except RechargeApprovalError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        record = self.get_queryset().get(pk=pk)
        message = '审批完成，赠送已按结果入账' if record.gift_amount else '审批完成，本次无赠送金额'
        return Response({'code': 0, 'msg': message, 'data': self.get_serializer(record).data})

    def get_queryset(self):
        from wallet.recharge_receipts import recharges_with_posted_principal
        qs = RechargeRecord.objects.select_related('user', 'user__boss_type', 'operator', 'operator_account',
            'account', 'account__boss_type', 'gift_approval', 'recharge_tx', 'wechat_receipt__intent').annotate(
            verified_principal=Exists(recharges_with_posted_principal().filter(pk=OuterRef('pk')))).order_by('-created_at')
        approval_status = self.request.query_params.get('gift_approval_status')
        if approval_status:
            if approval_status not in ('PENDING', 'APPROVED', 'REJECTED'):
                from rest_framework.exceptions import ValidationError
                raise ValidationError('请选择有效的赠送审批状态')
            qs = qs.filter(gift_approval__status=approval_status)
        wallet_id = self.request.query_params.get('wallet_id')
        if wallet_id:
            from rest_framework.exceptions import ValidationError
            if not wallet_id.isascii() or not wallet_id.isdigit() or len(wallet_id) > 19 or not 0 < int(wallet_id) <= 9223372036854775807:
                raise ValidationError('钱包编号无效')
            # Explicit account ownership takes precedence over legacy mapping.
            # Unlinked historical records retain the legacy wallet association.
            qs = qs.filter(Q(account__wallet__pk=int(wallet_id)) | Q(account__isnull=True, user__wallet__pk=int(wallet_id)))
        trade_no = self.request.query_params.get('trade_no', '').strip()
        if trade_no:
            qs = qs.filter(trade_no__iexact=trade_no)
        account_id = self.request.query_params.get('account_id')
        user_id = self.request.query_params.get('user_id')
        if account_id:
            if not account_id.isascii() or not account_id.isdigit() or len(account_id) > 19 or not 0 < int(account_id) <= 9223372036854775807:
                return qs.none()
            account_id = int(account_id)
            legacy_user_id = _legacy_user_id_from_account_id(account_id)
            qs = qs.filter(Q(account_id=account_id) | Q(account__isnull=True, user_id=legacy_user_id if legacy_user_id is not None else -1))
        elif user_id:
            qs = qs.filter(user_id=user_id)
        # 编号 / 昵称 / 手机号 三个独立条件，相互 AND 叠加（支持输入即查提示）
        boss_no = self.request.query_params.get('boss_no')
        if boss_no:
            qs = qs.filter(Q(account__account_no__icontains=boss_no) | Q(account__isnull=True, user__boss_no__icontains=boss_no))
        nickname = self.request.query_params.get('nickname')
        if nickname:
            qs = qs.filter(Q(account__nickname__icontains=nickname) | Q(account__isnull=True, user__nickname__icontains=nickname))
        phone = self.request.query_params.get('phone')
        if phone:
            qs = qs.filter(Q(account__phone__icontains=phone) | Q(account__isnull=True, user__phone__icontains=phone))
        return qs


class DisposeRecordViewSet(WalletBookReadViewSetMixin, ReadOnlyModelViewSet):
    """奖励罚款记录：列表 / 筛选。"""

    serializer_class = AdminDisposeRecordSerializer
    default_perm = 'dispose:view'

    def get_queryset(self):
        qs = DisposeRecord.objects.select_related('user', 'account', 'operator', 'operator_account').order_by('-created_at')
        account_id = self.request.query_params.get('account_id')
        user_id = self.request.query_params.get('user_id')
        if account_id:
            legacy_user_id = _legacy_user_id_from_account_id(account_id)
            valid_id = int(account_id) if account_id.isascii() and account_id.isdigit() and len(account_id) <= 19 and 0 < int(account_id) <= 9223372036854775807 else -1
            qs = qs.filter(Q(account_id=valid_id) | Q(account__isnull=True, user_id=legacy_user_id if legacy_user_id is not None else -1))
        elif user_id:
            qs = qs.filter(user_id=user_id)
        dispose_type = self.request.query_params.get('dispose_type')
        if dispose_type:
            qs = qs.filter(dispose_type=dispose_type.upper())
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | (Q(account__isnull=True) & (Q(user__username__icontains=keyword) | Q(user__nickname__icontains=keyword)))
            )
        return qs


class TransactionViewSet(WalletBookReadViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminTransactionSerializer
    default_perm = 'transaction:view'

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        if args:
            from .transaction_addons import addon_links_with_segments
            instances = args[0] if kwargs.get('many') else [args[0]]
            serializer.context['addon_links'] = addon_links_with_segments(instances)
        return serializer

    def get_queryset(self):
        qs = Transaction.objects.select_related('wallet', 'wallet__user', 'wallet__account', 'operator', 'operator_account', 'order').order_by('-created_at')
        order_no = self.request.query_params.get('order_no_exact', '').strip()
        if order_no:
            from identifiers.services import entity_ids_for_code
            from orders.models import (OrderAddonPayment, OrderAddonRefund, OrderAddonRefundParticipant,
                                       OrderAddonSettlement, OrderSegmentAddonSettlement)
            matches = Order.objects.filter(Q(order_no=order_no) |
                Q(pk__in=entity_ids_for_code(order_no, 'orders.order', exact=True)))
            addon_payments = OrderAddonPayment.objects.filter(intent__order__in=matches).values('buyer_transaction_id')
            addon_refunds = OrderAddonRefund.objects.filter(order__in=matches)
            addon_participants = OrderAddonRefundParticipant.objects.filter(
                proposal__refund__order__in=matches).values('provider_transaction_id')
            addon_income = OrderAddonSettlement.objects.filter(
                payment__intent__order__in=matches).values('income_transaction_id')
            segment_addon_income = OrderSegmentAddonSettlement.objects.filter(
                payment__intent__order__in=matches).values('income_transaction_id')
            from wallet.models import RefundDepositDeficit
            addon_deposits = RefundDepositDeficit.objects.filter(addon_refund__order__in=matches).values('source_store_transaction_id')
            qs = qs.filter(Q(order__in=matches) | Q(pk__in=addon_payments)
                | Q(pk__in=addon_refunds.values('buyer_transaction_id'))
                | Q(pk__in=addon_refunds.values('provider_transaction_id'))
                | Q(pk__in=addon_participants) | Q(pk__in=addon_income) | Q(pk__in=segment_addon_income)
                | Q(pk__in=addon_deposits))
        wallet_id = self.request.query_params.get('wallet_id')
        if wallet_id:
            from rest_framework.exceptions import ValidationError
            if not wallet_id.isascii() or not wallet_id.isdigit() or len(wallet_id) > 19 or not 0 < int(wallet_id) <= 9223372036854775807:
                raise ValidationError('钱包编号无效')
            qs = qs.filter(wallet_id=int(wallet_id))
        tx_type = self.request.query_params.get('tx_type')
        if tx_type:
            qs = qs.filter(tx_type=tx_type.upper())
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(tx_no__icontains=keyword)
                | Q(wallet__account__username__icontains=keyword)
                | (Q(wallet__account__isnull=True) & Q(wallet__user__username__icontains=keyword))
            )
        return qs


# ---------------- 陪玩报单 ----------------
class ProviderReportViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminProviderReportSerializer
    default_perm = 'report:view'
    required_perms = {
        'approve': 'report:audit',
        'reject': 'report:audit',
    }

    def get_queryset(self):
        qs = ProviderReport.objects.select_related(
            'provider', 'provider__escort_profile__level', 'provider_account',
            'provider_account__escort_profile', 'auditor', 'order',
        ).prefetch_related(
            'result_images', 'order__providers',
        ).exclude(status=ProviderReport.Status.DRAFT).order_by('-created_at')
        if self.request.query_params.get('exclude_direct_test') == '1':
            qs = qs.filter(Q(order__isnull=True) | Q(order__direct_payment__isnull=True))
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        def provider_match(field, value):
            return Q(**{f'provider_account__{field}__icontains': value}) | (
                Q(provider_account__isnull=True) & Q(**{f'provider__{field}__icontains': value})
            )
        def profile_name_match(value):
            return Q(provider_account__escort_profile__display_name__icontains=value) | (
                Q(provider_account__isnull=True) & Q(provider__escort_profile__display_name__icontains=value)
            )
        def profile_no_match(value):
            return Q(provider_account__escort_profile__escort_no__icontains=value) | (
                Q(provider_account__isnull=True) & Q(provider__escort_profile__escort_no__icontains=value)
            )
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(game_name__icontains=keyword)
                | provider_match('username', keyword)
                | provider_match('nickname', keyword)
                | profile_name_match(keyword)
                | profile_no_match(keyword)
            )
        game_name = self.request.query_params.get('game_name')
        if game_name:
            qs = qs.filter(game_name__icontains=game_name)
        provider_username = self.request.query_params.get('provider_username')
        if provider_username:
            qs = qs.filter(provider_match('username', provider_username))
        provider_nickname = self.request.query_params.get('provider_nickname')
        if provider_nickname:
            qs = qs.filter(provider_match('nickname', provider_nickname) | profile_name_match(provider_nickname) | profile_no_match(provider_nickname))
        if self.request.query_params.get('order_blocked') == '1':
            from .serializers import pending_report_order_block_q
            qs = qs.filter(pending_report_order_block_q(qs, verify_formal_points=self.request.method == 'GET'))
        return qs

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if request.query_params.get('exclude_direct_test') == '1' and response.data.get('code') == 0:
            response.data['data']['exclude_direct_test_applied'] = True
        return response

    def _manual_approval_result(self, report, credit, *, replayed=False):
        data = self.get_serializer(report).data
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            data['wallet_credit'] = {'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                                     'transaction_id': credit.pk}
        return Response({'code': 0, 'data': data, 'msg': '已核对原报单入账' if replayed else '已通过并入账'})

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        from wallet.settlement_clocks import ClockConflict, ClockUnavailable
        initial = self.get_object()
        if initial.order_id:
            try:
                report = approve_order_report(
                    initial.pk, operator=request.legacy_user, operator_account=request.account,
                )
            except ClockUnavailable as exc:
                return Response({'code': 503, 'msg': str(exc)}, status=503)
            except ClockConflict as exc:
                return Response({'code': 409, 'msg': str(exc)}, status=409)
            except (SettlementError, WalletAddressingError) as exc:
                return Response({'code': 400, 'msg': str(exc)})
            return Response({'code': 0, 'data': self.get_serializer(report).data, 'msg': '凭证审核通过'})
        book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
        original_approval = book_enabled and initial.status == ProviderReport.Status.APPROVED
        lifecycle_provider = None
        if not original_approval and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            lifecycle_provider = ClubAccount.objects.filter(pk=initial.provider_account_id,
                account_type=ClubAccount.AccountType.PROVIDER).first()
            if not lifecycle_provider:
                return Response({'code': 409, 'msg': '报单陪玩账号归属待核对'}, status=409)
            from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
            try:
                ensure_provider_lifecycle(lifecycle_provider)
            except ProviderLifecycleError:
                return Response({'code': 503, 'msg': '报单陪玩账号状态暂不可核验'}, status=503)
        with transaction.atomic():
            paused = None
            if not original_approval:
                try:
                    admit_wallet_write()
                except WalletBookWritePaused as exc:
                    paused = exc
            if lifecycle_provider and paused is None:
                from club_accounts.provider_lifecycle import lock_provider_operation
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    return Response({'code': 503, 'msg': '报单陪玩账号状态暂不可核验'}, status=503)
            report = ProviderReport.objects.select_for_update().get(pk=pk)
            auditor = request.account
            if book_enabled:
                if report.order_id is not None:
                    return Response({'code': 409, 'msg': '报单已关联订单，请重新核对审核入口'}, status=409)
                from rest_framework.exceptions import PermissionDenied
                auditor = ClubAccount.objects.filter(pk=auditor.pk, business_cycle=auditor.business_cycle,
                    account_type=ClubAccount.AccountType.STAFF).first()
                if 'report:audit' not in get_account_permissions(auditor):
                    raise PermissionDenied('报单审核权限已变化，请重新登录核对')
                if report.status == ProviderReport.Status.APPROVED:
                    if report.auditor_account_id != auditor.pk:
                        return Response({'code': 409, 'msg': '请使用原审核账号核对报单入账'}, status=409)
                    from wallet.settlement_display import manual_report_credit
                    credit = manual_report_credit(report, require_audit=True)
                    if not credit:
                        return error_response(409, 'REPORT_PAYMENT_REVIEW', '原报单入账待核对')
                    return self._manual_approval_result(report, credit, replayed=True)
            if paused is not None:
                raise paused
            if original_approval or report.status != ProviderReport.Status.PENDING:
                return Response({'code': 400, 'msg': '该报单已审核，无法重复操作'})
            if report.transaction_id:
                return Response({'code': 409, 'msg': '历史报单已有入账关联，请先核对'}, status=409)
            if book_enabled:
                from club_accounts.models import LegacyAccountMap
                from wallet.reporting import report_has_valid_order_share
                if (not request.legacy_user or auditor.admin_membership.user_id != request.legacy_user.pk
                        or not LegacyAccountMap.objects.filter(account_id=auditor.pk,
                            legacy_user_id=request.legacy_user.pk).exists()
                        or (report.provider_id, report.provider_account_id) != (initial.provider_id, initial.provider_account_id)
                        or not report.provider_account_id or not report_has_valid_order_share(report)):
                    return error_response(409, 'REPORT_PAYMENT_REVIEW', '报单原审核人或陪玩账号待核对')
            if lifecycle_provider and (report.order_id is not None
                    or report.provider_account_id != lifecycle_provider.pk
                    or report.provider_id != initial.provider_id
                    or not ClubAccount.objects.filter(pk=lifecycle_provider.pk,
                        account_type=ClubAccount.AccountType.PROVIDER,
                        business_cycle=lifecycle_provider.business_cycle).exists()):
                return Response({'code': 409, 'msg': '报单陪玩归属或账号周期已变化，请刷新后核对'}, status=409)

            from wallet.reporting import legacy_report_commission
            rate, source_label = legacy_report_commission(report)

            payout = report.amount * (100 - rate) // 100
            profile = EscortProfile.objects.select_for_update().filter(user_id=report.provider_id).first()

            wallet = get_wallet(
                user_id=report.provider_id,
                account_id=report.provider_account_id,
                for_update=True,
            )
            from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
            units = wallet.coin_units_per_coin
            wallet_income = convert_coin_units(payout, LEGACY_COIN_UNITS, units)
            balance_before = wallet.balance
            if balance_before + wallet_income > coin_amount_limit(units):
                return Response({'code': 409, 'msg': '报单入账超出钱包余额范围，请先核对'}, status=409)
            wallet.balance += wallet_income
            wallet.save(update_fields=['balance'])
            tx = Transaction.objects.create(
                wallet=wallet,
                amount=wallet_income,
                coin_units_per_coin=units,
                tx_type=Transaction.TxType.INCOME,
                balance_before=balance_before,
                balance_after=wallet.balance,
                operator=request.legacy_user,
                operator_account=auditor,
                remark=(
                    f'报单入账：{report.game_name}'
                    f'（金额{report.amount // LEGACY_COIN_UNITS}{current_currency_name()}，抽成{rate}%，{source_label}）'
                ),
            )

            report.status = ProviderReport.Status.APPROVED
            from wallet.club_rules import order_hold_hours
            from wallet.income import hold_provider_income
            try:
                hold_provider_income(tx, profile=profile, hold_hours=order_hold_hours())
            except ClockUnavailable as exc:
                transaction.set_rollback(True)
                return Response({'code': 503, 'msg': str(exc)}, status=503)
            except (ClockConflict, ValueError) as exc:
                transaction.set_rollback(True)
                return Response({'code': 409, 'msg': str(exc)}, status=409)
            report.commission_rate = rate
            report.payout_amount = payout
            report.auditor = request.legacy_user
            report.auditor_account = auditor
            report.transaction = tx
            report.audited_at = tx.created_at
            report.save(update_fields=[
                'status', 'commission_rate', 'payout_amount', 'auditor', 'auditor_account',
                'transaction', 'audited_at',
            ])
            recipient_cycle = wallet.account.business_cycle if wallet.account_id else None
            transaction.on_commit(lambda: notify_report_update(report))
            preview = f'{report.game_name} 报单已通过，入账 {wallet_income // units} {current_currency_name()}'
            detail = (f'报单金额 {report.amount // LEGACY_COIN_UNITS} {current_currency_name()}，'
                      f'平台抽成 {rate}%（{source_label}），实际入账 {wallet_income // units} {current_currency_name()}。')
            from site_messages.report_approval_notice import enabled as notice_enabled, record as record_notice
            recorded_notice = bool(book_enabled and notice_enabled() and report.provider_account_id and recipient_cycle)
            if recorded_notice:
                record_notice(report, None, recipient_cycle, preview, detail=detail)

        if not recorded_notice:
            create_message(recipient_id=report.provider_id, recipient_account_id=wallet.account_id,
                recipient_business_cycle=recipient_cycle, title='报单审核通过', preview=preview, detail=detail,
                action_url='/pages/report/index')
        return self._manual_approval_result(report, tx)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        audit_remark = (request.data.get('audit_remark') or '').strip()[:255]
        if not audit_remark:
            return Response({'code': 400, 'msg': '请填写驳回原因'})
        initial = self.get_object()
        lifecycle_provider = None
        if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            lifecycle_provider = ClubAccount.objects.filter(pk=initial.provider_account_id,
                account_type=ClubAccount.AccountType.PROVIDER).first()
            if lifecycle_provider is None:
                return Response({'code': 409, 'msg': '报单陪玩账号归属待核对'}, status=409)
            from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
            try:
                ensure_provider_lifecycle(lifecycle_provider)
            except ProviderLifecycleError:
                return Response({'code': 503, 'msg': '报单陪玩账号状态暂不可核验'}, status=503)
        with transaction.atomic():
            if lifecycle_provider:
                from club_accounts.provider_lifecycle import lock_provider_operation
                try:
                    lock_provider_operation(lifecycle_provider)
                except ProviderLifecycleError:
                    return Response({'code': 503, 'msg': '报单陪玩账号状态暂不可核验'}, status=503)
            if initial.order_id:
                report_order = Order.objects.select_for_update().get(pk=initial.order_id)
                if lifecycle_provider:
                    from wallet.report_lifecycle import report_order_cycle_matches
                    if not report_order_cycle_matches(report_order, lifecycle_provider):
                        return Response({'code': 409, 'msg': '订单陪玩来源周期待核对'}, status=409)
            report = ProviderReport.objects.select_for_update().get(pk=pk)
            if lifecycle_provider and (report.order_id != initial.order_id
                    or report.provider_account_id != lifecycle_provider.pk
                    or report.provider_id != initial.provider_id
                    or not ClubAccount.objects.filter(pk=lifecycle_provider.pk,
                        account_type=ClubAccount.AccountType.PROVIDER,
                        business_cycle=lifecycle_provider.business_cycle).exists()):
                return Response({'code': 409, 'msg': '报单陪玩归属或账号周期已变化，请刷新后核对'}, status=409)
            if report.status != ProviderReport.Status.PENDING:
                return Response({'code': 400, 'msg': '该报单已审核，无法重复操作'})
            clock = None
            review_subject_id = None
            if initial.order_id:
                from orders.service_settlement import (
                    legacy_report_clock_chain_enabled, legacy_report_review_subject_id,
                )
                if legacy_report_clock_chain_enabled(report_order):
                    from wallet.settlement_clocks import (
                        ClockConflict, ClockUnavailable, require_clock,
                    )
                    try:
                        clock = require_clock()
                        review_subject_id = legacy_report_review_subject_id(
                            report_order, report, clock, approved=False,
                        )
                    except ClockUnavailable as exc:
                        return Response({'code': 503, 'msg': str(exc)}, status=503)
                    except ClockConflict as exc:
                        return Response({'code': 409, 'msg': str(exc)}, status=409)
            report.status = ProviderReport.Status.REJECTED
            report.audit_remark = audit_remark
            report.auditor = request.legacy_user
            report.auditor_account = request.account
            report.audited_at = clock.at if clock is not None else timezone.now()
            report.save(update_fields=[
                'status', 'audit_remark', 'auditor', 'auditor_account', 'audited_at',
            ])
            if clock is not None:
                from wallet.settlement_clocks import record
                record(report_order, 'SUBMISSION', review_subject_id, 'REVIEW', clock)
            if report.order_id:
                from engagement.confirmation import refresh_report_clock
                refresh_report_clock(report.order)
                from site_messages.order_cycle import recipient_cycle
                report_cycle = recipient_cycle(report.order, report.provider_account_id)
                from site_messages.report_approval_notice import enabled as report_notice_enabled, record as record_report_notice
                if report_notice_enabled():
                    record_report_notice(report, report.order, report_cycle,
                        f'{report.game_name} 报单被驳回', kind='REJECTED', detail=f'驳回原因：{audit_remark}')
                else:
                    from orders.services import push_message_safe
                    transaction.on_commit(lambda: push_message_safe(
                        recipient_id=report.provider_id, recipient_account_id=report.provider_account_id,
                        recipient_business_cycle=report_cycle, require_cycle=True,
                        title='报单审核未通过', preview=f'{report.game_name} 报单被驳回',
                        detail=f'驳回原因：{audit_remark}', msg_type='ORDER',
                        related_order_id=report.order_id, action_url='/pages/report/index',
                    ))
            transaction.on_commit(lambda: notify_report_update(report))

        if not report.order_id:
            create_message(
                recipient_id=report.provider_id,
                recipient_account_id=report.provider_account_id,
                title='报单审核未通过',
                preview=f'{report.game_name} 报单被驳回',
                detail=f'驳回原因：{audit_remark}',
                msg_type='SYSTEM',
                action_url='/pages/report/index',
            )
        return Response({'code': 0, 'data': self.get_serializer(report).data, 'msg': '已驳回'})


class CommissionConfigView(APIView):
    """平台抽成率配置：GET 读取，PUT 修改（需 report:audit）。"""

    permission_classes = [IsConsoleUser]

    def put(self, request):
        if 'report:audit' not in get_user_permissions(request.account):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        from orders.commission import integer, global_config, TYPE_KEY, FIXED_KEY
        from orders.pricing import PricingError
        mode = request.data.get('commission_type','PERCENT')
        try:
            if mode not in ('PERCENT','FIXED'):
                raise PricingError('请选择百分比或整单固定金额')
            fixed = integer(request.data.get('commission_fixed'),'整单固定抽成金额') if mode == 'FIXED' else 0
            rate_value = request.data.get('rate',request.data.get('commission_rate'))
            rate = integer(rate_value,'抽成率',100) if mode == 'PERCENT' or rate_value is not None else None
        except PricingError as exc:
            return Response({'code':400,'msg':str(exc)})
        with transaction.atomic():
            from console.catalog_write_lock import lock_catalog

            lock_catalog()
            SystemConfig.objects.update_or_create(key=TYPE_KEY,defaults={'value':mode,'remark':'订单抽成方式；自动策略除外'})
            SystemConfig.objects.update_or_create(key=FIXED_KEY,defaults={'value':str(fixed),'remark':'整单固定抽成；内部账务单位'})
            # Standalone historical/manual reports still use this percentage.
            if rate is not None:
                SystemConfig.objects.update_or_create(key=COMMISSION_RATE_KEY,defaults={'value':str(rate),'remark':'默认百分比抽成(%)'})
        data = global_config();data['rate'] = data['commission_rate']
        return Response({'code':0,'data':data,'msg':'订单抽成配置已更新'})

    def get(self, request):
        if not {'report:view', 'report:audit'}.intersection(get_account_permissions(request.account)):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        from orders.commission import global_config
        data = global_config();data['rate'] = data['commission_rate']
        return Response({'code': 0, 'data': data})


# ---------------- 提现申请 ----------------
def _withdraw_claim_is_current(withdraw, expected_claimed_at):
    """Bind a review to the claim the operator actually inspected."""
    from django.utils.dateparse import parse_datetime
    if not isinstance(expected_claimed_at, str):
        return False
    try:
        expected = parse_datetime(expected_claimed_at)
    except (TypeError, ValueError):
        return False
    return bool(expected and timezone.is_aware(expected) and withdraw.claimed_at == expected)


class WithdrawRequestViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminWithdrawSerializer
    default_perm = 'withdraw:view'
    required_perms = {
        'claim': 'withdraw:audit',
        'release_claim': ['withdraw:view', 'withdraw:release'],
        'approve': 'withdraw:audit',
        'reject': 'withdraw:audit',
    }

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        claim_scope = request.query_params.get('claim_scope', '')
        if claim_scope:
            response.data['data']['claim_scope_applied'] = claim_scope
        if request.query_params.get('status', '').upper() == 'PENDING':
            response.data['data']['pending_order'] = 'oldest_first'
        return response

    def get_queryset(self):
        from orders.aftersale_withdrawal_hold import active_holds

        restricted = active_holds().filter(provider_account_id=OuterRef('account_id'),
                                           provider_business_cycle=OuterRef('account_business_cycle'))
        qs = WithdrawRequest.objects.select_related('user', 'account', 'auditor', 'auditor_account', 'claimed_by_account').annotate(
            withdrawal_restricted=Exists(restricted)).order_by('-created_at')
        # Queue filters only apply to listing; a stale list URL must never
        # hide the record during a claim or review action.
        if self.action == 'list':
            claim_scope = self.request.query_params.get('claim_scope', '')
            if claim_scope:
                qs = qs.filter(workflow_version=2)
            if claim_scope == 'unclaimed':
                qs = qs.filter(claimed_by_account__isnull=True)
            elif claim_scope == 'mine':
                qs = qs.filter(claimed_by_account=self.request.account)
            elif claim_scope == 'other':
                qs = qs.filter(claimed_by_account__isnull=False).exclude(claimed_by_account=self.request.account)
            elif claim_scope:
                raise rest_serializers.ValidationError({'claim_scope': '领取范围无效'})
        def provider_match(field, value):
            return Q(**{f'account__{field}__icontains': value}) | Q(account__isnull=True, **{f'user__{field}__icontains': value})
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
            if self.action == 'list' and status_filter.upper() == 'PENDING':
                qs = qs.order_by('created_at', 'id')
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                provider_match('username', keyword)
                | provider_match('nickname', keyword)
                | Q(payee_name__icontains=keyword)
                | Q(payee_account__icontains=keyword)
            )
        provider_username = self.request.query_params.get('provider_username')
        if provider_username:
            qs = qs.filter(provider_match('username', provider_username))
        provider_nickname = self.request.query_params.get('provider_nickname')
        if provider_nickname:
            qs = qs.filter(provider_match('nickname', provider_nickname))
        payee_name = self.request.query_params.get('payee_name')
        if payee_name:
            qs = qs.filter(payee_name__icontains=payee_name)
        payee_account = self.request.query_params.get('payee_account')
        if payee_account:
            qs = qs.filter(payee_account__icontains=payee_account)
        return qs

    @action(detail=True, methods=['post'])
    def claim(self, request, pk=None):
        # Conditional UPDATE is atomic across workers and also works in SQLite;
        # a retry by the same claimant is idempotent.
        with transaction.atomic():
            updated = WithdrawRequest.objects.filter(
                pk=pk, status=WithdrawRequest.Status.PENDING, workflow_version=2, claimed_by_account__isnull=True,
            ).update(claimed_by_account=request.account, claimed_at=timezone.now())
            # List query parameters must not hide a claim that was just
            # written and turn a successful mutation into a false 404.
            withdraw = WithdrawRequest.objects.select_related(
                'user', 'account', 'auditor', 'auditor_account', 'claimed_by_account',
            ).filter(pk=pk).first()
            if not withdraw:
                return Response({'code': 404, 'msg': '提现申请不存在'}, status=404)
            if withdraw.workflow_version != 2:
                return Response({'code': 409, 'msg': '历史提现须先人工核实付款状态'}, status=409)
            if withdraw.status != WithdrawRequest.Status.PENDING:
                return Response({'code': 409, 'msg': '该提现已审核，请刷新列表'}, status=409)
            if withdraw.claimed_by_account_id != request.account.pk:
                return Response({'code': 409, 'msg': '该申请已由其他客服领取，请刷新列表'}, status=409)
            if updated:
                from wallet.notifier import notify_withdraw_update
                transaction.on_commit(lambda: notify_withdraw_update(withdraw))
        return Response({'code': 0, 'data': self.get_serializer(withdraw).data, 'msg': '已领取'})

    @action(detail=True, methods=['post'], url_path='release-claim')
    def release_claim(self, request, pk=None):
        from django.utils.dateparse import parse_datetime

        reason = request.data.get('reason')
        expected_account = request.data.get('expected_claimed_by_account')
        expected_time = request.data.get('expected_claimed_at')
        if request.data.get('confirmed_unpaid') is not True:
            return Response({'code': 400, 'msg': '请确认已核实该申请尚未打款'}, status=400)
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 255:
            return Response({'code': 400, 'msg': '请填写 255 字以内的释放原因'}, status=400)
        if type(expected_account) is not int or expected_account < 1 or not isinstance(expected_time, str):
            return Response({'code': 400, 'msg': '领取信息已变化，请刷新后重新核实'}, status=400)
        try:
            expected_time_value = parse_datetime(expected_time)
        except (TypeError, ValueError):
            expected_time_value = None
        if not expected_time_value or timezone.is_naive(expected_time_value):
            return Response({'code': 400, 'msg': '领取时间无效，请刷新后重新核实'}, status=400)

        with transaction.atomic():
            withdraw = WithdrawRequest.objects.select_for_update().filter(pk=pk).first()
            if not withdraw:
                return Response({'code': 404, 'msg': '提现申请不存在'}, status=404)
            if withdraw.workflow_version != 2:
                return Response({'code': 409, 'msg': '历史提现须先人工核实付款状态'}, status=409)
            if (withdraw.status != WithdrawRequest.Status.PENDING or not withdraw.claimed_by_account_id
                    or withdraw.claimed_by_account_id != expected_account or withdraw.claimed_at != expected_time_value):
                return Response({'code': 409, 'msg': '申请状态或领取人已变化，请刷新后重新核实'}, status=409)

            old_claimed_at = withdraw.claimed_at.isoformat()
            withdraw.claimed_by_account = None
            withdraw.claimed_at = None
            withdraw.save(update_fields=['claimed_by_account', 'claimed_at'])
            AdminAuditLog.objects.create(
                operator=request.legacy_user,
                operator_account=request.account,
                operator_name=(request.account.nickname or request.account.username)[:150],
                method='POST', path=request.path[:255], resource='withdrawals', object_id=str(withdraw.pk),
                request_body={'reason': reason.strip(), 'confirmed_unpaid': True,
                              'previous_claimed_by_account': expected_account, 'previous_claimed_at': old_claimed_at},
                status_code=200,
                ip=request.META.get('REMOTE_ADDR') or None,
            )
            from wallet.notifier import notify_withdraw_update
            transaction.on_commit(lambda: notify_withdraw_update(withdraw))
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': self.get_serializer(withdraw).data, 'msg': '已释放，可由其他客服领取'})

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        from .withdraw_initial import store_approve
        return store_approve(self, request, pk)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        from .withdraw_initial import rejection_replay

        audit_remark = (request.data.get('audit_remark') or '').strip()[:255]
        if not audit_remark:
            return Response({'code': 400, 'msg': '请填写驳回原因'})
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused:
                replay = rejection_replay(self, request, WithdrawRequest.objects.filter(pk=pk).first(), audit_remark)
                if replay is not None:
                    return replay
                raise
            provider = None
            if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
                from club_accounts.provider_lifecycle import ProviderLifecycleError, lock_provider_operation
                provider_id = WithdrawRequest.objects.filter(pk=pk).values_list('account_id', flat=True).first()
                provider = ClubAccount.objects.filter(pk=provider_id, account_type='PROVIDER').first()
                if provider is None:
                    return Response({'code': 409, 'msg': '提现所属陪玩待核对'}, status=409)
                try:
                    lock_provider_operation(provider)
                except ProviderLifecycleError:
                    return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验，请联系平台'}, status=503)
            withdraw = WithdrawRequest.objects.select_for_update().get(pk=pk)
            if provider is not None and withdraw.account_id != provider.pk:
                return Response({'code': 409, 'msg': '提现所属陪玩已变化，请重新核对'}, status=409)
            if withdraw.workflow_version != 2:
                return Response({'code': 409, 'msg': '历史提现须先人工核实付款状态，不能直接驳回'}, status=409)
            replay = rejection_replay(self, request, withdraw, audit_remark)
            if replay is not None:
                return replay
            from wallet.withdraw_lifecycle import matches_cycle
            if not matches_cycle(withdraw):
                return Response({'code': 409, 'msg': '提现申请账号周期待核对'}, status=409)
            if withdraw.status != WithdrawRequest.Status.PENDING:
                return Response({'code': 400, 'msg': '该提现已审核，无法重复操作'})
            if withdraw.claimed_by_account_id != request.account.pk:
                return Response({'code': 409, 'msg': '请先领取该申请；已由其他客服领取的申请不能审核'}, status=409)
            if not _withdraw_claim_is_current(withdraw, request.data.get('expected_claimed_at')):
                return Response({'code': 409, 'msg': '领取状态已变化，请刷新后重新核对打款和申请信息'}, status=409)

            wallet = get_wallet(
                user_id=withdraw.user_id,
                account_id=withdraw.account_id,
                for_update=True,
                create=False,
            )
            if wallet is None:
                return Response({'code': 400, 'msg': '申请人钱包不存在，无法驳回'})
            from wallet.withdraw_release import release_locked
            try:
                release_locked(withdraw, wallet, actor_kind='STORE', actor_account=request.account,
                               reason=audit_remark)
            except ValueError:
                transaction.set_rollback(True)
                return Response({'code': 400, 'msg': '冻结金额异常，无法驳回'})

            withdraw.status = WithdrawRequest.Status.REJECTED
            withdraw.audit_remark = audit_remark
            withdraw.auditor = request.legacy_user
            withdraw.auditor_account = request.account
            withdraw.audited_at = timezone.now()
            withdraw.save(update_fields=[
                'status', 'audit_remark', 'auditor', 'auditor_account', 'audited_at',
            ])
            from wallet.withdraw_notifications import withdrawal_message
            withdrawal_message(withdraw, 'store_rejected', reason=audit_remark)
            from wallet.notifier import notify_wallet_update, notify_withdraw_update
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            transaction.on_commit(lambda: notify_withdraw_update(withdraw))

        return Response({'code': 0, 'data': self.get_serializer(withdraw).data, 'msg': '已驳回'})


class WithdrawConfigView(APIView):
    """提现规则各门店独立保存，编辑与提交共用配置锁。"""

    permission_classes = [IsConsoleUser]

    @transaction.atomic
    def put(self, request):
        if 'withdraw:config' not in get_user_permissions(request.account):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, submitted_coin_units
        from wallet.withdraw_rules import WithdrawConfigChanged, save_withdraw_rules
        def whole(value, maximum):
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError()
            raw = str(value).strip()
            if not raw.isascii() or not raw.isdigit() or len(raw) > max(10, len(str(maximum))) or int(raw) > maximum:
                raise ValueError()
            return int(raw)
        try:
            units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            maximum = coin_amount_limit(units)
            min_amount = whole(request.data.get('min_amount'), maximum)
            tax_rate = whole(request.data.get('tax_rate'), 100)
            threshold = whole(request.data['balance_threshold'], maximum) if 'balance_threshold' in request.data else None
        except (TypeError, ValueError):
            return Response({'code': 400, 'msg': '请填写有效的最低金额、余额门槛和 0–100 的整数费率'})
        version = request.data.get('expected_version')
        if version is not None and (not isinstance(version, str) or len(version) != 64):
            return Response({'code': 400, 'msg': '配置版本无效，请刷新'})
        try:
            current = save_withdraw_rules(min_amount, tax_rate, threshold, version=version, coin_units_per_coin=units)
        except WithdrawConfigChanged as exc:
            return error_response(409, 'WITHDRAW_CONFIG_CHANGED', str(exc))
        except ValueError:
            return Response({'code': 503, 'msg': '本店提现金额规则待核对'}, status=503)
        return Response({
            'code': 0,
            'data': current,
            'msg': '提现配置已更新',
        })

    def get(self, request):
        if not {'withdraw:view', 'withdraw:audit', 'withdraw:config'}.intersection(get_account_permissions(request.account)):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        from wallet.withdraw_rules import withdrawal_setup_snapshot
        try:
            rules = withdrawal_setup_snapshot()['rules']
        except ValueError:
            return Response({'code': 503, 'msg': '本店提现金额规则待核对'}, status=503)
        return Response({'code': 0, 'data': rules})


# ---------------- 在线客服 ----------------
class ChatSessionViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """客服工作台：会话列表 / 会话内消息 / 回复 / 标记已读（共享会话池）。"""

    serializer_class = AdminChatSessionSerializer
    default_perm = 'chat:view'
    required_perms = {
        'reply': 'chat:reply',
        'read': 'chat:reply',
        'message_status': 'chat:reply',
        'claim': 'chat:reply',
        'release': 'chat:view',
        'transfer': 'chat:view',
        'receivers': 'chat:view',
        'assignment_history': 'chat:view',
    }

    def get_queryset(self):
        qs = ChatSession.objects.select_related('account', 'user', 'claimed_by').order_by('-last_message_at', '-created_at')
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | Q(account__account_no__icontains=keyword)
                | Q(user__username__icontains=keyword)
                | Q(user__nickname__icontains=keyword)
            )
        only_unread = self.request.query_params.get('only_unread')
        if truthy(only_unread):
            qs = qs.filter(unread_support__gt=0)
        return qs

    @staticmethod
    def _require_content(request, session):
        from chat.authorization import can_read_session
        from rest_framework.exceptions import PermissionDenied
        if not can_read_session(request.account, session):
            raise PermissionDenied('请先领取会话，或联系主管分配')

    @action(detail=False, methods=['get'])
    def receivers(self, request):
        from console.permissions import get_account_permissions, is_console_account
        accounts = ClubAccount.objects.filter(account_type=ClubAccount.AccountType.STAFF, is_active=True,
            can_login=True, admin_membership__is_active=True).select_related('admin_membership').prefetch_related('admin_membership__roles')
        data = [{'id': item.pk, 'name': item.nickname or item.username} for item in accounts
                if is_console_account(item) and {'chat:view', 'chat:reply'} <= get_account_permissions(item)]
        return Response({'code': 0, 'data': data})

    def _change_assignment(self, request, pk, action_name):
        from chat.models import ChatAssignmentEvent
        from console.permissions import get_account_permissions, is_console_account
        from rest_framework.exceptions import PermissionDenied
        permissions = get_account_permissions(request.account)
        if 'chat:view' not in permissions:
            raise PermissionDenied('缺少查看会话权限')
        expected = request.data.get('expected_version')
        if type(expected) is not int or expected < 0:
            return Response({'code': 400, 'msg': '请刷新会话后重试'}, status=400)
        reason = request.data.get('reason', '')
        if not isinstance(reason, str) or len(reason.strip()) > 500:
            return Response({'code': 400, 'msg': '接待调整原因不能超过 500 字'}, status=400)
        reason = reason.strip()
        with transaction.atomic():
            from chat.sessions import lock_owner_snapshot
            owner_snapshot = lock_owner_snapshot(pk)
            session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
            if owner_snapshot is not None and session.account_id != owner_snapshot[0]:
                return Response({'code': 409, 'msg': '会话归属已变化，请刷新后重试'}, status=409)
            if session.claim_version != expected:
                return Response({'code': 409, 'msg': '会话接待状态已变化，请刷新后重试'}, status=409)
            supervisor = 'chat:supervise' in permissions
            previous_id = session.claimed_by_id
            # PRD 15: a supervisor changing another agent's active reception
            # records the reason together with the before/after assignees.
            if (supervisor and previous_id is not None and previous_id != request.account.pk
                    and action_name in ('release', 'transfer') and not reason):
                return Response({'code': 400, 'msg': '请填写主管调整接待的原因'}, status=400)
            if action_name == 'claim':
                if previous_id is not None:
                    return Response({'code': 409, 'msg': '会话已被领取'}, status=409)
                target = request.account
            else:
                if not supervisor and (previous_id != request.account.pk or 'chat:reply' not in permissions):
                    raise PermissionDenied('只有接待客服或主管可以调整')
                if action_name == 'release':
                    if previous_id is None:
                        return Response({'code': 409, 'msg': '会话已在共享池中'}, status=409)
                    target = None
                else:
                    target_id = request.data.get('account_id')
                    if type(target_id) is not int or target_id <= 0:
                        return Response({'code': 400, 'msg': '请选择接待客服'}, status=400)
                    target = ClubAccount.objects.filter(pk=target_id).first()
                    if not target or not is_console_account(target) or not {'chat:view', 'chat:reply'} <= get_account_permissions(target):
                        return Response({'code': 400, 'msg': '所选客服当前不可接待'}, status=400)
                    if target.pk == previous_id:
                        return Response({'code': 409, 'msg': '该客服已在接待'}, status=409)
            session.claimed_by = target
            session.claimed_at = timezone.now() if target else None
            session.claim_version += 1
            from chat.notifier import stage_chat_session_update
            intent_key = stage_chat_session_update(session, owner_snapshot=owner_snapshot)
            fields = ['claimed_by', 'claimed_at', 'claim_version', 'updated_at']
            if intent_key:
                fields.append('refresh_notification_intents')
            session.save(update_fields=fields)
            assignment_event = ChatAssignmentEvent.objects.create(session=session, actor=request.account, previous_id=previous_id,
                current=target, action=action_name.upper(), version=session.claim_version, reason=reason,
                acting_as_supervisor=supervisor and action_name != 'claim' and previous_id != request.account.pk)
            if action_name == 'transfer':
                from chat.transfer_notices import record as record_transfer_notice
                record_transfer_notice(assignment_event)
            schedule_chat_session_update(session, owner_snapshot=owner_snapshot, intent_key=intent_key)
        return Response({'code': 0, 'data': self.get_serializer(session).data})

    @action(detail=True, methods=['post'])
    def claim(self, request, pk=None):
        return self._change_assignment(request, pk, 'claim')

    @action(detail=True, methods=['post'])
    def release(self, request, pk=None):
        return self._change_assignment(request, pk, 'release')

    @action(detail=True, methods=['post'])
    def transfer(self, request, pk=None):
        return self._change_assignment(request, pk, 'transfer')

    @action(detail=True, methods=['get'], url_path='assignment-history')
    def assignment_history(self, request, pk=None):
        from chat.models import ChatAssignmentEvent
        from console.permissions import get_account_permissions
        from rest_framework.exceptions import PermissionDenied
        if 'chat:supervise' not in get_account_permissions(request.account):
            raise PermissionDenied('只有主管可以查看接待流转记录')
        session = get_object_or_404(ChatSession, pk=pk)
        before = request.query_params.get('before_version')
        events = ChatAssignmentEvent.objects.filter(session=session).select_related('actor', 'previous', 'current').order_by('-version')
        if before is not None:
            if not before.isascii() or not before.isdigit() or len(before) > 19 or int(before) < 1:
                return Response({'code': 400, 'msg': '接待记录位置无效'}, status=400)
            events = events.filter(version__lt=int(before))
        rows = list(events[:51])

        def account_data(account):
            return {'id': account.pk, 'name': account.nickname or account.username} if account else None

        return Response({'code': 0, 'data': {'list': [
            {'version': event.version, 'action': event.action, 'actor': account_data(event.actor),
             'previous': account_data(event.previous), 'current': account_data(event.current),
             'reason': event.reason, 'acting_as_supervisor': event.acting_as_supervisor, 'created_at': event.created_at}
            for event in rows[:50]], 'has_more': len(rows) > 50,
            'next_before_version': rows[49].version if len(rows) > 50 else None}})

    @action(detail=True, methods=['get'])
    @transaction.atomic
    def messages(self, request, pk=None):
        session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
        self._require_content(request, session)
        messages = session.messages.select_related('sender', 'sender_account')
        if request.query_params.get('cursor') == '1':
            from chat.views import MESSAGE_PAGE_SIZE
            total = messages.count()
            before = request.query_params.get('before_id')
            if before is not None:
                if not before.isascii() or not before.isdigit() or len(before) > 18 or int(before) < 1:
                    return Response({'code': 400, 'msg': '聊天记录位置无效'}, status=400)
                anchor = session.messages.filter(pk=int(before)).only('id', 'created_at').first()
                if anchor is None:
                    return Response({'code': 400, 'msg': '聊天记录位置已变化，请重新加载'}, status=400)
                messages = messages.filter(Q(created_at__lt=anchor.created_at) | Q(created_at=anchor.created_at, pk__lt=anchor.pk))
            rows = list(messages.order_by('-created_at', '-id')[:MESSAGE_PAGE_SIZE + 1])
            has_more = len(rows) > MESSAGE_PAGE_SIZE
            rows = list(reversed(rows[:MESSAGE_PAGE_SIZE]))
            data = AdminChatMessageSerializer(rows, many=True, context={'request': request}).data
            return Response({'code': 0, 'data': {'list': data, 'total': total, 'has_more': has_more,
                                                'next_before_id': rows[0].pk if has_more else None}})
        messages = messages.order_by('created_at', 'id')
        data = AdminChatMessageSerializer(
            messages, many=True, context={'request': request}
        ).data
        return Response({'code': 0, 'data': {'list': data, 'total': len(data)}})

    @action(detail=True, methods=['post'])
    def reply(self, request, pk=None):
        serializer = AdminChatReplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data['content']
        image = serializer.validated_data.get('image')
        read_through_id = serializer.validated_data.get('read_through_id')
        client_id = serializer.validated_data.get('client_message_id')

        content_type = (
            ChatMessage.ContentType.IMAGE if image else ChatMessage.ContentType.TEXT
        )
        fingerprint = ''
        if client_id:
            import hashlib
            digest = hashlib.sha256()
            digest.update(content_type.encode('utf-8') + b'\x00' + content.encode('utf-8') + b'\x00')
            if image:
                for chunk in image.chunks():
                    digest.update(chunk)
                image.seek(0)
            fingerprint = digest.hexdigest()
        with transaction.atomic():
            from chat.sessions import lock_owner_snapshot
            owner_snapshot = lock_owner_snapshot(pk)
            session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
            if owner_snapshot is not None and session.account_id != owner_snapshot[0]:
                return Response({'code': 409, 'msg': '会话归属已变化，请刷新后重试'}, status=409)
            self._require_content(request, session)
            if read_through_id is not None:
                from chat.read_state import validate_read_through
                validate_read_through(session, read_through_id)
            if client_id:
                existing = session.messages.filter(sender_account=request.account, client_message_id=client_id).first()
                if existing:
                    if not existing.is_from_support or existing.message_fingerprint != fingerprint:
                        return Response({'code': 409, 'msg': '消息内容已变化，请重新发送'}, status=409)
                    return Response({'code': 0, 'data': AdminChatMessageSerializer(existing, context={'request': request}).data, 'msg': '已发送'})
            message = ChatMessage.objects.create(
                session=session,
                sender=request.legacy_user,
                sender_account=request.account,
                is_from_support=True,
                content_type=content_type,
                content=content,
                image=image,
                client_message_id=client_id,
                message_fingerprint=fingerprint,
                notification_intent=getattr(settings, 'CHAT_NOTIFICATION_OUTBOX_ENABLED', False),
                notification_recipient_id=owner_snapshot[0] if owner_snapshot else None,
                notification_recipient_cycle=owner_snapshot[1] if owner_snapshot else None,
            )
            session.last_message = message.preview
            session.last_message_at = message.created_at
            session.unread_user += 1
            from chat.read_state import mark_read_through
            if read_through_id is not None:
                session.unread_support = mark_read_through(session, from_support=False, through_id=read_through_id)
            session.save(update_fields=[
                'last_message', 'last_message_at', 'unread_user', 'unread_support', 'updated_at',
            ])
            schedule_chat_message(session, message, owner_snapshot=owner_snapshot)
        return Response({
            'code': 0,
            'data': AdminChatMessageSerializer(message, context={'request': request}).data,
            'msg': '已发送',
        })

    @action(detail=True, methods=['get'], url_path='message-status')
    @transaction.atomic
    def message_status(self, request, pk=None):
        from chat.views import CLIENT_MESSAGE_ID
        client_id = request.query_params.get('client_message_id')
        if not isinstance(client_id, str) or not CLIENT_MESSAGE_ID.fullmatch(client_id):
            return Response({'code': 400, 'msg': '消息编号无效'}, status=400)
        session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
        self._require_content(request, session)
        message = session.messages.filter(sender_account=request.account, is_from_support=True, client_message_id=client_id).first()
        return Response({'code': 0, 'data': {'status': 'FOUND' if message else 'UNKNOWN',
            'message': AdminChatMessageSerializer(message, context={'request': request}).data if message else None}})

    @action(detail=True, methods=['post'])
    def read(self, request, pk=None):
        from chat.read_state import mark_read_through
        data = AdminChatReadSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        with transaction.atomic():
            from chat.sessions import lock_owner_snapshot
            owner_snapshot = lock_owner_snapshot(pk)
            session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
            if owner_snapshot is not None and session.account_id != owner_snapshot[0]:
                return Response({'code': 409, 'msg': '会话归属已变化，请刷新后重试'}, status=409)
            self._require_content(request, session)
            if 'message_ids' in data.validated_data:
                unread = session.messages.filter(is_from_support=False, is_read=False)
                unread.filter(pk__in=data.validated_data['message_ids']).update(is_read=True)
                session.unread_support = unread.count()
            else:
                session.unread_support = mark_read_through(session, from_support=False, through_id=data.validated_data.get('through_id'))
            from chat.notifier import stage_chat_session_update
            intent_key = stage_chat_session_update(session, owner_snapshot=owner_snapshot)
            fields = ['unread_support', 'updated_at']
            if intent_key:
                fields.append('refresh_notification_intents')
            session.save(update_fields=fields)
            schedule_chat_session_update(session, owner_snapshot=owner_snapshot, intent_key=intent_key)
        return Response({'code': 0, 'data': {'unread_support': session.unread_support}})


# ---------------- 优惠券 ----------------
class CouponViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminCouponSerializer
    default_perm = 'coupon:view'
    required_perms = {
        'create': 'coupon:edit',
        'update': 'coupon:edit',
        'partial_update': 'coupon:edit',
        'destroy': 'coupon:delete',
        'service_options': 'coupon:edit',
    }

    def get_serializer_context(self):
        from orders.amount_contract import order_amount_units

        context = super().get_serializer_context()
        if not hasattr(self, '_coupon_amount_units'):
            self._coupon_amount_units = order_amount_units()
        context['_order_amount_units'] = self._coupon_amount_units
        return context

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if response.data.get('code') == 0:
            response.data['data']['coin_units_per_coin'] = self._coupon_amount_units
        return response

    def get_queryset(self):
        qs = Coupon.objects.all().order_by('sort_order', '-created_at')
        if self.action in ('update', 'partial_update', 'destroy'):
            qs = qs.select_for_update()
        is_active = self.request.query_params.get('is_active')
        if is_active is not None and is_active != '':
            qs = qs.filter(is_active=truthy(is_active))
        return qs

    def _admit_coupon_write(self, request):
        from rest_framework.exceptions import PermissionDenied
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            actor = ClubAccount.objects.filter(pk=request.account.pk, account_type=ClubAccount.AccountType.STAFF,
                business_cycle=request.account.business_cycle).first()
            if self.required_perms[self.action] not in get_account_permissions(actor):
                raise PermissionDenied('本店优惠券配置权限已变化，请重新登录核对')

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        self._admit_coupon_write(request)
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        self._admit_coupon_write(request)
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        self._admit_coupon_write(request)
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        if serializer.validated_data.get('is_active', True) and serializer.validated_data.get('is_public', True):
            from stores.license_benefits import require_promotion_configuration
            require_promotion_configuration()
        from coupons.notifier import notify_coupon_catalog_changed, notify_coupon_claim_changed
        coupon = serializer.save()
        transaction.on_commit(notify_coupon_catalog_changed)
        transaction.on_commit(lambda: notify_coupon_claim_changed(coupon.pk))

    def perform_update(self, serializer):
        if (serializer.validated_data.get('is_active', serializer.instance.is_active)
                and serializer.validated_data.get('is_public', serializer.instance.is_public)):
            from stores.license_benefits import require_promotion_configuration
            require_promotion_configuration()
        from coupons.notifier import notify_coupon_catalog_changed, notify_coupon_claim_changed
        from rest_framework.exceptions import ValidationError
        protected = {'discount_type', 'threshold', 'amount', 'discount_rate', 'scope', 'scope_variant',
                     'service_ids', 'limit_units', 'valid_to', 'max_discount', 'experience_kind',
                     'platform', 'is_active', 'is_public'}
        if (any(key in serializer.validated_data and serializer.validated_data[key] != getattr(serializer.instance, key)
                for key in protected)
                and serializer.instance.user_coupons.filter(vip_terms_locked_by_downgrade=True).exists()):
            raise ValidationError('该券需保留已发条款，不能修改适用范围、折扣或有效状态')
        coupon = serializer.save()
        transaction.on_commit(notify_coupon_catalog_changed)
        transaction.on_commit(lambda: notify_coupon_claim_changed(coupon.pk))

    @action(detail=False, methods=['get'], url_path='service-options')
    def service_options(self, request):
        from orders.catalog import visible_service_q
        services = ServiceItem.objects.filter(visible_service_q(), is_addon=False, purchase_mode='DIRECT').exclude(service_category__is_gift=True).select_related('game_category')
        return Response({'code': 0, 'data': [{'id': row.pk, 'name': ' · '.join(filter(None, [
            row.game_category.name if row.game_category_id else '', row.name,
            row.get_platform_display(), row.get_security_level_display(),
        ]))} for row in services.order_by('sort_order', 'id')]})

    def perform_destroy(self, instance):
        if instance.user_coupons.exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError('该优惠券已被领取，请停用，保留领取与核销记录')
        coupon_id = instance.pk
        instance.delete()
        from coupons.notifier import notify_coupon_catalog_changed, notify_coupon_claim_changed
        transaction.on_commit(notify_coupon_catalog_changed)
        transaction.on_commit(lambda: notify_coupon_claim_changed(coupon_id))


class UserCouponViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminUserCouponSerializer
    default_perm = 'coupon:view'

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        response.data['data']['claim_status_version'] = 1
        return response

    def get_queryset(self):
        now = timezone.now()
        expired = Q(expires_at__lte=now) | Q(expires_at__isnull=True, coupon__valid_to__lte=now)
        previous_cycle = Q(account__isnull=False) & ~Q(business_cycle=F('account__business_cycle'))
        qs = UserCoupon.objects.select_related('user', 'account', 'coupon', 'order').annotate(
            admin_status=Case(
                When(status=UserCoupon.Status.USED, then=Value('USED')),
                When(status=UserCoupon.Status.EXPIRED, then=Value('EXPIRED')),
                When(Q(status=UserCoupon.Status.UNUSED) & expired, then=Value('EXPIRED')),
                When(status=UserCoupon.Status.UNUSED, coupon__is_active=False, then=Value('DISABLED')),
                When(Q(status=UserCoupon.Status.UNUSED) & previous_cycle, then=Value('PREVIOUS_CYCLE')),
                default=Value('UNUSED'), output_field=CharField(),
            )
        ).order_by('-claimed_at', '-id')
        status_filter = (self.request.query_params.get('status') or '').strip().upper()
        if status_filter:
            if status_filter not in ('UNUSED', 'USED', 'EXPIRED', 'DISABLED', 'PREVIOUS_CYCLE'):
                raise rest_serializers.ValidationError({'status': '无效的领取状态'})
            qs = qs.filter(admin_status=status_filter)
        coupon_id = self.request.query_params.get('coupon')
        if coupon_id:
            qs = qs.filter(coupon_id=coupon_id)
        return qs


# ---------------- 公告 ----------------
class AnnouncementViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminAnnouncementSerializer
    default_perm = 'announcement:view'
    required_perms = {
        'create': 'announcement:edit',
        'update': 'announcement:edit',
        'partial_update': 'announcement:edit',
        'destroy': 'announcement:delete',
    }

    def get_queryset(self):
        return Announcement.objects.all()


# ---------------- Banner ----------------
class BannerViewSet(EnvelopeViewSetMixin, ModelViewSet):
    queryset = Banner.objects.all()
    serializer_class = AdminBannerSerializer
    default_perm = 'banner:view'
    required_perms = {
        'create': 'banner:edit',
        'update': 'banner:edit',
        'partial_update': 'banner:edit',
        'destroy': 'banner:delete',
    }

    def get_queryset(self):
        return self.queryset.all()

    def _content_admission(self):
        from stores.license_benefits import check_new_benefits
        outcome, _ = check_new_benefits('CONTENT_OPERATIONS')
        if outcome == 'UNKNOWN':
            return Response({'code': 503, 'msg': '暂时无法核验门店授权，请联系平台后重试'}, status=503)
        if outcome != 'ALLOW':
            return Response({'code': 403, 'msg': '门店授权暂不支持轮播配置，请联系平台'}, status=403)
        return None

    def create(self, request, *args, **kwargs):
        denied = self._content_admission()
        if denied is not None:
            return denied
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        # Validation, including image processing, may take time; use the
        # current tenant license again at the actual write boundary.
        from stores.license_benefits import require_content_operations
        require_content_operations()
        serializer.save()

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Inspect the locked record through the serializer so an expired
        # license cannot accidentally prevent taking a banner offline.
        self.queryset = self.get_queryset().select_for_update()
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        from stores.license_benefits import content_deactivation_only, require_content_operations
        if not content_deactivation_only(serializer.instance, serializer.validated_data):
            require_content_operations()
        serializer.save()

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['request'] = self.request
        return ctx


# ---------------- 成就 ----------------
class AchievementViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminAchievementSerializer
    default_perm = 'achievement:view'
    required_perms = {
        'create': 'achievement:edit',
        'update': 'achievement:edit',
        'partial_update': 'achievement:edit',
        'destroy': 'achievement:delete',
    }

    def get_queryset(self):
        rows = Achievement.objects.all()
        return rows.select_for_update() if self.action in ('update', 'partial_update', 'destroy') else rows

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not hasattr(self, '_achievement_units'):
            self._achievement_units = config_coin_units()
        context['coin_units_per_coin'] = self._achievement_units
        return context

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if response.data.get('code') == 0:
            response.data['data']['coin_units_per_coin'] = self._achievement_units
        return response

    def _confirm_editor(self):
        from rest_framework.exceptions import PermissionDenied

        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            actor = self.request.account
            current = ClubAccount.objects.filter(pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
                business_cycle=actor.business_cycle).first()
            if self.required_perms[self.action] not in get_account_permissions(current):
                raise PermissionDenied('本店成就配置权限已变化，请重新登录核对')

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        self._confirm_editor()
        from stores.license_benefits import require_achievement_configuration
        require_achievement_configuration(account=self.request.account)
        serializer.save()

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        return super().destroy(request, *args, **kwargs)

    def perform_update(self, serializer):
        self._confirm_editor()
        # Serialize edits before deciding whether this is only a safe stop.
        # Existing achievement progress remains available when the tier is
        # downgraded; changing thresholds or re-enabling needs entitlement.
        changed = {key for key, value in serializer.validated_data.items()
                   if getattr(serializer.instance, key) != value}
        disabling_only = changed == {'is_active'} and serializer.validated_data['is_active'] is False
        if changed and not disabling_only:
            from stores.license_benefits import require_achievement_configuration
            require_achievement_configuration(account=self.request.account)
        serializer.save()

    def perform_destroy(self, instance):
        self._confirm_editor()
        super().perform_destroy(instance)


def _confirm_checkin_editor(account):
    from rest_framework.exceptions import PermissionDenied

    if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        current = ClubAccount.objects.filter(pk=account.pk, account_type=ClubAccount.AccountType.STAFF,
            business_cycle=account.business_cycle).first()
        if 'checkin:edit' not in get_account_permissions(current):
            raise PermissionDenied('本店签到配置权限已变化，请重新登录核对')


class CheckinRuleConfigView(APIView):
    permission_classes = [IsConsoleUser]

    @wallet_book_read
    def get(self, request):
        if not {'checkin:view', 'checkin:edit'}.intersection(get_account_permissions(request.account)):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        units = config_coin_units()
        rule = CheckinRuleConfig.objects.filter(pk=1).first() or CheckinRuleConfig()
        return Response({'code': 0, 'data': AdminCheckinRuleSerializer(rule, context={'coin_units_per_coin': units}).data})

    @transaction.atomic
    def put(self, request):
        from wallet.book_write_gate import admit_wallet_write

        if 'checkin:edit' not in get_user_permissions(request.account):
            return Response({'code': 403, 'msg': '无操作权限'}, status=403)
        admit_wallet_write()
        units = config_coin_units()
        rule, _ = CheckinRuleConfig.objects.select_for_update().get_or_create(pk=1)
        _confirm_checkin_editor(request.account)
        serializer = AdminCheckinRuleSerializer(rule, data=request.data, partial=True, context={'coin_units_per_coin': units})
        serializer.is_valid(raise_exception=True)
        if any(getattr(rule, key) != value for key, value in serializer.validated_data.items()):
            from stores.license_benefits import require_checkin_configuration
            require_checkin_configuration(account=request.account)
        serializer.save()
        from users.notifier import notify_checkin_config_after_commit
        notify_checkin_config_after_commit()
        return Response({'code': 0, 'data': serializer.data, 'msg': '签到规则已更新'})


class CheckinGiftViewSet(WalletBookReadViewSetMixin, ModelViewSet):
    serializer_class = AdminCheckinGiftSerializer
    default_perm = 'checkin:view'
    required_perms = {
        'create': 'checkin:edit',
        'update': 'checkin:edit',
        'partial_update': 'checkin:edit',
        'destroy': 'checkin:edit',
    }

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not hasattr(self, '_checkin_units'):
            self._checkin_units = config_coin_units()
        context['coin_units_per_coin'] = self._checkin_units
        return context

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        if response.data.get('code') == 0:
            response.data['data']['coin_units_per_coin'] = self._checkin_units
        return response

    def get_queryset(self):
        qs = CheckinGift.objects.all()
        return qs.select_for_update() if getattr(self, '_lock_checkin_gift', False) else qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        self._lock_checkin_gift = True
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        admit_wallet_write()
        self._lock_checkin_gift = True
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        _confirm_checkin_editor(self.request.account)
        if serializer.validated_data.get('is_active', True):
            from stores.license_benefits import require_checkin_configuration
            require_checkin_configuration(account=self.request.account)
        serializer.save()
        from users.notifier import notify_checkin_config_after_commit
        notify_checkin_config_after_commit()

    def perform_update(self, serializer):
        _confirm_checkin_editor(self.request.account)
        current, values = serializer.instance, serializer.validated_data
        changed = {key: value for key, value in values.items() if getattr(current, key) != value}
        disabling_only = changed == {'is_active': False}
        if changed and not disabling_only and (current.is_active or values.get('is_active', current.is_active)):
            from stores.license_benefits import require_checkin_configuration
            require_checkin_configuration(account=self.request.account)
        serializer.save()
        from users.notifier import notify_checkin_config_after_commit
        notify_checkin_config_after_commit()

    def perform_destroy(self, instance):
        _confirm_checkin_editor(self.request.account)
        instance.delete()
        from users.notifier import notify_checkin_config_after_commit
        notify_checkin_config_after_commit()


class CheckinProgressViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminCheckinProgressSerializer
    default_perm = 'checkin:view'

    def get_queryset(self):
        qs = CheckinMonthProgress.objects.select_related('user', 'account')
        year = self.request.query_params.get('year')
        month = self.request.query_params.get('month')
        full = self.request.query_params.get('full_attendance')
        if year:
            qs = qs.filter(year=year)
        if month:
            qs = qs.filter(month=month)
        if truthy(full):
            qs = qs.filter(full_attendance_awarded=True)
        return qs


# ---------------- 服务项/礼物单 ----------------
from .catalog_write_lock import CatalogMutationMixin


class ServiceItemViewSet(CatalogMutationMixin, EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminServiceItemSerializer
    default_perm = 'service:view'
    required_perms = {
        'create': 'service:edit',
        'update': 'service:edit',
        'partial_update': 'service:edit',
        'destroy': 'service:delete',
    }

    def get_serializer_context(self):
        from orders.amount_contract import order_amount_units

        context = super().get_serializer_context()
        if not hasattr(self, '_catalog_coin_units'):
            self._catalog_coin_units = order_amount_units()
        context['catalog_coin_units'] = self._catalog_coin_units
        return context

    def list(self, request, *args, **kwargs):
        from wallet.money import LEGACY_COIN_UNITS

        response = super().list(request, *args, **kwargs)
        units = self.get_serializer_context()['catalog_coin_units']
        if units != LEGACY_COIN_UNITS:
            response.data['data']['coin_units_per_coin'] = units
        return response

    def create(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        with transaction.atomic():
            admit_wallet_write()
            return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        from wallet.book_write_gate import admit_wallet_write

        with transaction.atomic():
            if isinstance(request.data, Mapping) and {'price', 'commission_fixed'}.intersection(request.data):
                admit_wallet_write()
            return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        from .serializers import _record_content_field
        instance = serializer.save()
        compliance_fields = {'rules': 'SERVICE_RULES', 'details_html': 'SERVICE_DETAILS'}
        for field, compliance_field in compliance_fields.items():
            if field in serializer.validated_data:
                _record_content_field(serializer, 'service_item', instance, compliance_field)

    def get_queryset(self):
        qs = (
            ServiceItem.objects
            .filter(Q(gameplay__isnull=True) | Q(gameplay__is_archived=False))
            .select_related('game_category', 'service_category')
            .order_by('sort_order', 'id')
        )
        item_id = self.request.query_params.get('item_id', '').strip()
        if item_id:
            if not item_id.isascii() or not item_id.isdigit() or len(item_id) > 18:
                raise rest_serializers.ValidationError('商品编号无效')
            qs = qs.filter(pk=int(item_id))
        keyword = self.request.query_params.get('keyword', '').strip()
        if len(keyword) > 100:
            raise rest_serializers.ValidationError('商品名称搜索不能超过100字')
        if keyword:
            qs = qs.filter(name__icontains=keyword)
        for key in ('gameplay', 'platform', 'security_level', 'provider_kind', 'provider_grade'):
            value = self.request.query_params.get(key)
            if value:
                if key == 'gameplay' and not value.isdigit():
                    raise rest_serializers.ValidationError('玩法参数无效')
                qs = qs.filter(**{key: value})
        game_category = self.request.query_params.get('game_category')
        if game_category:
            qs = qs.filter(game_category_id=game_category)
        service_category = self.request.query_params.get('service_category')
        if service_category:
            qs = qs.filter(service_category_id=service_category)
        return qs


# ---------------- 游戏类目 / 分类 字典 ----------------
class GameCategoryViewSet(CatalogMutationMixin, EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminGameCategorySerializer
    default_perm = 'service:view'
    required_perms = {
        'create': 'service:edit',
        'update': 'service:edit',
        'partial_update': 'service:edit',
        'destroy': 'service:delete',
    }

    def get_queryset(self):
        from orders.catalog import visible_service_q
        qs = GameCategory.objects.annotate(
            service_count=Count('service_items', distinct=True),
            active_service_count=Count('service_items', filter=visible_service_q('service_items__'), distinct=True),
            escort_count=Count('escorts', distinct=True),
        ).order_by('sort_order', 'id')
        active = self.request.query_params.get('is_active')
        if active not in (None, ''):
            qs = qs.filter(is_active=truthy(active))
        return qs

    def perform_destroy(self, instance):
        if (instance.service_items.exists() or instance.escorts.exists()
                or hasattr(instance, 'commission_profile')):
            raise rest_serializers.ValidationError('该游戏仍关联服务、陪玩或抽成配置，请使用停用以保留业务关联')
        super().perform_destroy(instance)


class ServiceCategoryViewSet(CatalogMutationMixin, EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminServiceCategorySerializer
    default_perm = 'service:view'
    required_perms = {
        'create': 'service:edit',
        'update': 'service:edit',
        'partial_update': 'service:edit',
        'destroy': 'service:delete',
    }

    def get_queryset(self):
        return ServiceCategory.objects.all().order_by('sort_order', 'id')


# ---------------- 老板分级 ----------------
class BossTypeViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminBossTypeSerializer
    default_perm = 'boss_type:view'
    required_perms = {
        'create': 'boss_type:edit',
        'update': 'boss_type:edit',
        'partial_update': 'boss_type:edit',
        'destroy': 'boss_type:delete',
    }

    def get_queryset(self):
        return BossType.objects.all().order_by('sort_order', 'id')

    def _lock_vip_config(self):
        from engagement.models import ClubOperationConfig
        from engagement.services import config
        config()
        ClubOperationConfig.objects.select_for_update().get(pk=1)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        self._lock_vip_config()
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        self._lock_vip_config()
        list(BossType.objects.select_for_update().filter(pk=kwargs.get('pk')).values_list('pk', flat=True))
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        self._lock_vip_config()
        list(BossType.objects.select_for_update().filter(pk=kwargs.get('pk')).values_list('pk', flat=True))
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        from engagement.notifier import notify_vip_config_changed
        serializer.save()
        transaction.on_commit(notify_vip_config_changed)

    def perform_update(self, serializer):
        from engagement.notifier import notify_vip_config_changed
        from engagement.models import VipTier
        if (serializer.validated_data.get('is_active') is False and serializer.instance.is_active and
                VipTier.objects.filter(boss_type_id=serializer.instance.pk, active=True).exists()):
            raise rest_serializers.ValidationError('该分级关联启用中的 VIP 等级，请先在 VIP 等级页面核对并停用')
        serializer.save()
        transaction.on_commit(notify_vip_config_changed)

    def perform_destroy(self, instance):
        from engagement.notifier import notify_vip_config_changed
        from engagement.models import VipTier
        if VipTier.objects.filter(boss_type_id=instance.pk).exists():
            raise rest_serializers.ValidationError('该分级关联 VIP 历史记录，不能删除；请在 VIP 等级页面管理')
        instance.delete()
        transaction.on_commit(notify_vip_config_changed)


# ---------------- 陪玩等级 ----------------
class EscortLevelViewSet(CatalogMutationMixin, EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminEscortLevelSerializer
    default_perm = 'escort_level:view'
    required_perms = {
        'create': 'escort_level:edit',
        'update': 'escort_level:edit',
        'partial_update': 'escort_level:edit',
        'destroy': 'escort_level:delete',
        'deletion_impact': ['escort_level:view', 'escort_level:delete'],
    }

    def get_queryset(self):
        qs = EscortLevel.objects.all().order_by('sort_order', 'id')
        is_active = self.request.query_params.get('is_active')
        if is_active is not None and is_active != '':
            qs = qs.filter(is_active=truthy(is_active))
        return qs

    @action(detail=True, methods=['get'], url_path='deletion-impact')
    def deletion_impact(self, request, pk=None):
        level = self.get_object()
        return Response({'code': 0, 'data': {
            'id': level.pk, 'name': level.name,
            'providers': EscortProfile.objects.filter(level=level).count(),
            'services': ServiceItem.objects.filter(required_level=level).count(),
            'registrations': ProviderRegistration.objects.filter(level=level).count(),
        }})


# ---------------- 促销活动 ----------------
class PromotionViewSet(EnvelopeViewSetMixin, ModelViewSet):
    def perform_create(self, serializer):
        if serializer.validated_data.get('is_active', True):
            from stores.license_benefits import require_promotion_configuration
            require_promotion_configuration()
        serializer.save()

    def perform_update(self, serializer):
        if serializer.validated_data.get('is_active', serializer.instance.is_active):
            from stores.license_benefits import require_promotion_configuration
            require_promotion_configuration()
        serializer.save()

    serializer_class = AdminPromotionSerializer
    default_perm = 'promotion:view'
    required_perms = {
        'create': 'promotion:edit',
        'update': 'promotion:edit',
        'partial_update': 'promotion:edit',
        'destroy': 'promotion:delete',
    }

    def get_queryset(self):
        now = timezone.now()
        qs = Promotion.objects.select_related('category').prefetch_related('items').annotate(
            window_status=Case(
                When(is_active=False, then=Value('DISABLED')),
                When(start_at__gt=now, then=Value('SCHEDULED')),
                When(end_at__lt=now, then=Value('ENDED')),
                default=Value('IN_WINDOW'), output_field=CharField(),
            )
        )
        is_active = self.request.query_params.get('is_active')
        if is_active is not None and is_active != '':
            qs = qs.filter(is_active=truthy(is_active))
        scope = self.request.query_params.get('scope')
        if scope:
            qs = qs.filter(scope=scope.upper())
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(Q(title__icontains=keyword) | Q(remark__icontains=keyword))
        return qs


# ---------------- 客服名片 ----------------
class SupportCardViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminSupportCardSerializer
    default_perm = 'support:view'
    required_perms = {
        'create': 'support:edit',
        'update': 'support:edit',
        'partial_update': 'support:edit',
        'destroy': 'support:delete',
    }

    def get_queryset(self):
        qs = SupportContactCard.objects.all()
        keyword = self.request.query_params.get('keyword', '').strip()
        if keyword:
            qs = qs.filter(Q(name__icontains=keyword) | Q(company__icontains=keyword) | Q(wechat_id__icontains=keyword))
        return qs


# ---------------- 试音链接 ----------------
class AuditionLinkViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminAuditionLinkSerializer
    default_perm = 'audition:view'
    required_perms = {
        'create': 'audition:edit',
        'update': 'audition:edit',
        'partial_update': 'audition:edit',
        'destroy': 'audition:delete',
        'bind_boss': 'audition:bind_boss',
        'bind_provider': 'audition:bind_provider',
    }

    def get_queryset(self):
        now = timezone.now()
        qs = AuditionLink.objects.select_related('operator', 'boss_user', 'boss_account', 'provider_user', 'provider_account').annotate(
            entry_status=Case(When(is_active=False, then=Value('DISABLED')),
                              When(expire_at__lt=now, then=Value('EXPIRED')),
                              default=Value('ACTIVE'), output_field=CharField()),
        ).order_by('-created_at', '-id')
        is_active = self.request.query_params.get('is_active')
        if is_active is not None and is_active != '':
            qs = qs.filter(is_active=truthy(is_active))
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(Q(title__icontains=keyword) | Q(remark__icontains=keyword))
        return qs

    def perform_create(self, serializer):
        serializer.save(
            operator=self.request.legacy_user,
            operator_account=self.request.account,
        )

    def perform_destroy(self, instance):
        if instance.signups.exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError('已有试音报名，请停用链接，保留报名与审核记录')
        instance.delete()

    @action(detail=True, methods=['post'], url_path='bind-boss')
    def bind_boss(self, request, pk=None):
        from audition.models import _gen_token
        expected_raw = request.data.get('expected_updated_at')
        try:
            expected = rest_serializers.DateTimeField().run_validation(expected_raw)
        except rest_serializers.ValidationError:
            return Response({'code': 400, 'msg': '请重新读取链接后再操作'}, status=400)
        if 'account_id' not in request.data:
            return Response({'code': 400, 'msg': '请选择老板账号或明确解除绑定'}, status=400)
        raw = request.data['account_id']
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0):
            return Response({'code': 400, 'msg': '老板账号标识无效'}, status=400)
        with transaction.atomic():
            link = get_object_or_404(AuditionLink.objects.select_for_update(), pk=pk)
            if link.updated_at != expected:
                return Response({'code': 409, 'msg': '链接已变化，请重新读取后核对'}, status=409)
            account = None
            if raw is not None:
                account = ClubAccount.objects.filter(pk=raw, account_type=ClubAccount.AccountType.BOSS, is_active=True, can_login=True).first()
                if not account:
                    return Response({'code': 400, 'msg': '老板账号不存在或已不可用，请重新选择'}, status=400)
            if link.boss_account_id != raw or link.boss_user_id is not None:
                link.boss_account = account
                link.boss_user = None
                link.boss_token = _gen_token()
                link.save(update_fields=['boss_account', 'boss_user', 'boss_token', 'updated_at'])
        return Response({'code': 0, 'data': self.get_serializer(link).data, 'msg': '老板入口绑定已更新'})

    @action(detail=True, methods=['post'], url_path='bind-provider')
    def bind_provider(self, request, pk=None):
        from audition.models import _gen_token
        try:
            expected = rest_serializers.DateTimeField().run_validation(request.data.get('expected_updated_at'))
        except rest_serializers.ValidationError:
            return Response({'code': 400, 'msg': '请重新读取链接后再操作'}, status=400)
        if 'account_id' not in request.data:
            return Response({'code': 400, 'msg': '请选择陪玩账号或明确解除绑定'}, status=400)
        raw = request.data['account_id']
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0):
            return Response({'code': 400, 'msg': '陪玩账号标识无效'}, status=400)
        with transaction.atomic():
            link = get_object_or_404(AuditionLink.objects.select_for_update(), pk=pk)
            if link.updated_at != expected:
                return Response({'code': 409, 'msg': '链接已变化，请重新读取后核对'}, status=409)
            account = None
            if raw is not None:
                account = ClubAccount.objects.filter(pk=raw, account_type=ClubAccount.AccountType.PROVIDER, is_active=True, can_login=True).first()
                if not account:
                    return Response({'code': 400, 'msg': '陪玩账号不存在或已不可用，请重新选择'}, status=400)
            if link.provider_account_id != raw or link.provider_user_id is not None:
                link.provider_account = account
                link.provider_user = None
                link.provider_token = _gen_token()
                link.save(update_fields=['provider_account', 'provider_user', 'provider_token', 'updated_at'])
        return Response({'code': 0, 'data': self.get_serializer(link).data, 'msg': '陪玩入口绑定已更新'})


# ---------------- 试音报名 ----------------
class AuditionSignupViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminAuditionSignupSerializer
    default_perm = 'audition:signup_view'
    required_perms = {
        'approve': 'audition:signup_audit',
        'reject': 'audition:signup_audit',
    }

    def get_queryset(self):
        qs = AuditionSignup.objects.select_related('link', 'applicant', 'applicant_account', 'auditor', 'auditor_account').order_by('-created_at', '-id')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        link_id = self.request.query_params.get('link')
        if link_id:
            qs = qs.filter(link_id=link_id)
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(game__icontains=keyword)
                | Q(contact__icontains=keyword)
                | Q(applicant__username__icontains=keyword)
                | Q(applicant__nickname__icontains=keyword)
                | Q(applicant_account__username__icontains=keyword)
                | Q(applicant_account__nickname__icontains=keyword)
                | Q(applicant_account__account_no__icontains=keyword)
            )
        return qs

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        with transaction.atomic():
            signup = get_object_or_404(AuditionSignup.objects.select_for_update(), pk=pk)
            if signup.status != AuditionSignup.Status.PENDING:
                return Response({'code': 409, 'msg': '该报名已审核，请刷新后核对'}, status=409)
            signup.status = AuditionSignup.Status.APPROVED
            signup.auditor = request.legacy_user
            signup.auditor_account = request.account
            signup.audited_at = timezone.now()
            from audition.notices import prepare, recovery_enabled, schedule
            notice = prepare(signup)
            if recovery_enabled():
                signup.audit_notice_intent = notice
            signup.save(update_fields=[
                'status', 'auditor', 'auditor_account', 'audited_at', 'audit_notice_intent',
            ])
            schedule(signup.pk, notice)
        return Response({'code': 0, 'data': self.get_serializer(signup).data, 'msg': '已通过'})

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        audit_remark = (request.data.get('audit_remark') or '').strip()[:255]
        if not audit_remark:
            return Response({'code': 400, 'msg': '请填写驳回原因'})
        with transaction.atomic():
            signup = get_object_or_404(AuditionSignup.objects.select_for_update(), pk=pk)
            if signup.status != AuditionSignup.Status.PENDING:
                return Response({'code': 409, 'msg': '该报名已审核，请刷新后核对'}, status=409)
            signup.status = AuditionSignup.Status.REJECTED
            signup.audit_remark = audit_remark
            signup.auditor = request.legacy_user
            signup.auditor_account = request.account
            signup.audited_at = timezone.now()
            from audition.notices import prepare, recovery_enabled, schedule
            notice = prepare(signup)
            if recovery_enabled():
                signup.audit_notice_intent = notice
            signup.save(update_fields=[
                'status', 'audit_remark', 'auditor', 'auditor_account', 'audited_at', 'audit_notice_intent',
            ])
            schedule(signup.pk, notice)
        return Response({'code': 0, 'data': self.get_serializer(signup).data, 'msg': '已驳回'})


# ---------------- 站内消息 ----------------
class MessageViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminMessageSerializer
    default_perm = 'message:view'
    required_perms = {'push': 'message:push', 'push_status': 'message:view',
                      'push_campaigns': 'message:view', 'push_retry': 'message:push'}

    def get_queryset(self):
        qs = Message.objects.select_related('recipient', 'recipient_account').order_by('-created_at', '-id')
        msg_type = self.request.query_params.get('type')
        if msg_type:
            qs = qs.filter(type=msg_type.upper())
        recipient = self.request.query_params.get('recipient')
        if recipient:
            qs = qs.filter(recipient_id=recipient)
        recipient_account = self.request.query_params.get('recipient_account')
        if recipient_account:
            if not recipient_account.isascii() or not recipient_account.isdigit() or int(recipient_account) < 1:
                raise rest_serializers.ValidationError({'recipient_account': '接收账号标识无效'})
            qs = qs.filter(recipient_account_id=int(recipient_account))
        return qs

    @action(detail=False, methods=['post'])
    def push(self, request):
        import uuid
        from site_messages.manual_push import (campaign_result, existing_campaign, fingerprint,
                                               process_campaign, stage_campaign)
        title = request.data.get('title') or ''
        preview = request.data.get('preview') or ''
        detail = request.data.get('detail') or ''
        if not all(isinstance(value, str) for value in (title, preview, detail)):
            return Response({'code': 400, 'msg': '消息标题、摘要和内容必须为文字'}, status=400)
        title = title.strip()
        if not title:
            return Response({'code': 400, 'msg': '请填写标题'})
        preview = preview.strip()
        raw_type = request.data.get('type') or 'SYSTEM'
        if not isinstance(raw_type, str):
            return Response({'code': 400, 'msg': '消息类型无效'}, status=400)
        msg_type = raw_type.upper()
        if msg_type not in Message.Type.values:
            return Response({'code': 400, 'msg': '消息类型无效'}, status=400)
        if len(title) > 100 or len(preview) > 255:
            return Response({'code': 400, 'msg': '标题最多 100 字，摘要最多 255 字'}, status=400)
        broadcast = truthy(request.data.get('broadcast', False))
        raw_audience = request.data.get('audience') or ''
        if not isinstance(raw_audience, str):
            return Response({'code': 400, 'msg': '接收角色无效'}, status=400)
        audience = raw_audience.upper()
        def recipient_list(field):
            if hasattr(request.data, 'getlist'):
                return request.data.getlist(field)
            value = request.data.get(field) or []
            return value if isinstance(value, list) else [value]

        recipient_ids = recipient_list('recipient_ids')
        recipient_account_ids = recipient_list('recipient_account_ids')

        role_map = {
            User.Role.CUSTOMER: ClubAccount.AccountType.BOSS,
            ClubAccount.AccountType.BOSS: ClubAccount.AccountType.BOSS,
            User.Role.PROVIDER: ClubAccount.AccountType.PROVIDER,
            ClubAccount.AccountType.STAFF: ClubAccount.AccountType.STAFF,
        }
        if not broadcast and audience and audience not in role_map:
            return Response({'code': 400, 'msg': '接收角色无效'}, status=400)
        try:
            recipient_ids = sorted({int(value) for value in recipient_ids})
            recipient_account_ids = sorted({int(value) for value in recipient_account_ids})
        except (ValueError, TypeError, OverflowError):
            return Response({'code': 400, 'msg': '接收账号标识无效'}, status=400)
        if any(value < 1 for value in recipient_ids + recipient_account_ids):
            return Response({'code': 400, 'msg': '接收账号标识无效'}, status=400)
        supplied_request = request.data.get('client_request_id')
        request_id = supplied_request if supplied_request is not None else uuid.uuid4().hex
        if not isinstance(request_id, str) or not request_id or len(request_id) > 64 or request_id != request_id.strip():
            return Response({'code': 400, 'msg': '请填写有效的消息请求编号'}, status=400)
        selector = ({'broadcast': True} if broadcast else {'audience': role_map[audience]}
                    if audience in role_map else {'accounts': recipient_account_ids, 'users': recipient_ids})
        digest = fingerprint({'title': title, 'preview': preview, 'detail': detail,
                              'type': msg_type, 'selector': selector})
        campaign = existing_campaign(request.account, request_id, digest)
        if campaign:
            process_campaign(campaign)
            result = campaign_result(campaign)
            result['request_replayed'] = True
            return Response({'code': 0, 'msg': '已读取原群发请求', 'data': result})
        if broadcast or audience in role_map:
            accounts = ClubAccount.objects.filter(is_active=True, license_membership_active=True)
            if not broadcast:
                accounts = accounts.filter(account_type=role_map[audience])
            # Business accounts are the recipient identity. A legacy user is
            # optional and must not determine who receives the message.
            account_cycles = {pk: (cycle, kind) for pk, cycle, kind in
                              accounts.order_by('pk').values_list('pk', 'business_cycle', 'account_type')}
        else:
            if not recipient_ids and not recipient_account_ids:
                return Response({'code': 400, 'msg': '请选择接收人或勾选全员广播'})
            # Business account IDs and legacy user IDs are distinct namespaces.
            # The account is authoritative; a legacy recipient is optional.
            account_cycles = {}
            for rid in recipient_account_ids:
                account_id = rid
                account = ClubAccount.objects.filter(pk=account_id, is_active=True, can_login=True,
                    license_membership_active=True,
                    account_type__in=[ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER]).first()
                if not account:
                    return Response({'code': 400, 'msg': '接收账号已不可用，请重新选择'}, status=400)
                account_cycles[account.pk] = (account.business_cycle, account.account_type)
            for rid in recipient_ids:
                lid = rid
                if not User.objects.filter(pk=lid).exists():
                    return Response({'code': 400, 'msg': '接收人不存在'}, status=400)
                mapped_id = LegacyAccountMap.objects.filter(legacy_user_id=lid).values_list('account_id', flat=True).first()
                account = ClubAccount.objects.filter(pk=mapped_id, is_active=True,
                        license_membership_active=True, can_login=True).first() if mapped_id else None
                if not account:
                    return Response({'code': 400, 'msg': '接收人未关联有效门店账号'}, status=400)
                identity = (account.business_cycle, account.account_type)
                if account.pk in account_cycles and account_cycles[account.pk] != identity:
                    return Response({'code': 409, 'msg': '接收账号状态已变化，请重新选择'}, status=409)
                account_cycles[account.pk] = identity

        campaign, created = stage_campaign(creator=request.account, request_id=request_id, digest=digest,
            title=title, preview=preview, detail=detail, message_type=msg_type, selector=selector,
            account_cycles=account_cycles)
        process_campaign(campaign)
        result = campaign_result(campaign)
        result['request_replayed'] = not created
        return Response({'code': 0, 'msg': f'已创建 {result["count"]} 条站内消息', 'data': result})

    @action(detail=False, methods=['get'], url_path='push-campaigns')
    def push_campaigns(self, request):
        """List this store's durable operator requests, including incomplete work."""
        from site_messages.models import ManualMessageCampaign, ManualMessageRecipient
        rows = ManualMessageCampaign.objects.annotate(
            total=Count('recipients'),
            created_count=Count('recipients', filter=Q(recipients__status=ManualMessageRecipient.Status.CREATED)),
            pending_count=Count('recipients', filter=Q(recipients__status=ManualMessageRecipient.Status.PENDING)),
            failed_count=Count('recipients', filter=Q(recipients__status=ManualMessageRecipient.Status.PENDING)
                               & ~Q(recipients__last_error='')),
            skipped_count=Count('recipients', filter=Q(recipients__status=ManualMessageRecipient.Status.SKIPPED)),
        ).order_by('-created_at', '-pk')
        creator_id = request.query_params.get('creator_id', '')
        if creator_id:
            if not creator_id.isascii() or not creator_id.isdigit() or int(creator_id) < 1:
                return Response({'code': 400, 'msg': '操作人标识无效'}, status=400)
            rows = rows.filter(creator_id=int(creator_id))
        request_id = request.query_params.get('client_request_id', '')
        if request_id:
            if len(request_id) > 64 or request_id != request_id.strip():
                return Response({'code': 400, 'msg': '消息请求编号无效'}, status=400)
            rows = rows.filter(request_id=request_id)
        state = request.query_params.get('status', '')
        if state == 'PENDING':
            rows = rows.filter(pending_count__gt=0)
        elif state == 'FAILED':
            rows = rows.filter(failed_count__gt=0)
        elif state == 'SKIPPED':
            rows = rows.filter(skipped_count__gt=0)
        elif state == 'COMPLETED':
            rows = rows.filter(pending_count=0)
        elif state:
            return Response({'code': 400, 'msg': '群发状态无效'}, status=400)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response([{
            'campaign_id': row.pk, 'client_request_id': row.request_id,
            'creator_id': row.creator_id, 'created_at': row.created_at,
            'title': row.title, 'message_type': row.message_type, 'selector': row.selector,
            'total': row.total, 'count': row.created_count, 'pending_count': row.pending_count,
            'failed_count': row.failed_count, 'skipped_count': row.skipped_count,
        } for row in page])

    @action(detail=False, methods=['get'], url_path='push-status')
    def push_status(self, request):
        from site_messages.manual_push import campaign_result
        from site_messages.models import ManualMessageCampaign, ManualMessageRecipient
        raw_id = request.query_params.get('campaign_id', '')
        if not raw_id.isascii() or not raw_id.isdigit() or int(raw_id) < 1:
            return Response({'code': 400, 'msg': '群发记录编号无效'}, status=400)
        campaign = ManualMessageCampaign.objects.filter(pk=int(raw_id)).first()
        if not campaign:
            return Response({'code': 404, 'msg': '群发记录不存在'}, status=404)
        rows = campaign.recipients.select_related('account').order_by('pk')
        state = request.query_params.get('status', '')
        if state:
            if state == 'FAILED':
                rows = rows.filter(status=ManualMessageRecipient.Status.PENDING).exclude(last_error='')
            elif state not in ManualMessageRecipient.Status.values:
                return Response({'code': 400, 'msg': '接收状态无效'}, status=400)
            else:
                rows = rows.filter(status=state)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(rows, request)
        result = [{'id': row.pk, 'account_id': row.account_id, 'account_no': row.account.account_no,
                   'status': row.status, 'attempts': row.attempts, 'last_error': row.last_error,
                   'message_id': row.message_id, 'next_attempt_at': row.next_attempt_at if row.status == 'PENDING' else None}
                  for row in page]
        response = paginator.get_paginated_response(result)
        response.data['data']['campaign'] = campaign_result(campaign)
        response.data['data']['campaign'].update(preview=campaign.preview, detail=campaign.detail)
        return response

    @action(detail=False, methods=['post'], url_path='push-retry')
    def push_retry(self, request):
        from site_messages.manual_push import campaign_result, process_campaign
        from site_messages.models import ManualMessageCampaign
        raw_id, selected = request.data.get('campaign_id'), request.data.get('recipient_ids')
        if (type(raw_id) is not int or raw_id < 1 or not isinstance(selected, list) or not selected
                or len(selected) > 200 or any(type(item) is not int or item < 1 for item in selected)):
            return Response({'code': 400, 'msg': '请选择群发记录及最多 200 个接收人'}, status=400)
        campaign = ManualMessageCampaign.objects.filter(pk=raw_id).first()
        if not campaign:
            return Response({'code': 404, 'msg': '群发记录不存在'}, status=404)
        selected = set(selected)
        if campaign.recipients.filter(pk__in=selected).count() != len(selected):
            return Response({'code': 400, 'msg': '所选接收人不属于该群发记录'}, status=400)
        process_campaign(campaign, target_ids=selected)
        return Response({'code': 0, 'msg': '已处理所选接收人', 'data': campaign_result(campaign)})


# ---------------- 角色 ----------------
class RoleViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminRoleSerializer
    default_perm = 'role:view'
    required_perms = {
        'create': 'role:edit',
        'update': 'role:edit',
        'partial_update': 'role:edit',
        'destroy': 'role:delete',
    }

    def get_queryset(self):
        return AdminRole.objects.all()

    def perform_destroy(self, instance):
        if instance.code == 'super_admin':
            from rest_framework.exceptions import ValidationError
            raise ValidationError('内置超级管理员角色不可删除')
        if instance.members.exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError('该角色下仍有管理员，无法删除')
        instance.delete()


class PermissionTreeView(APIView):
    permission_classes = [IsConsoleUser]

    def get(self, request):
        return Response({'code': 0, 'data': PERMISSION_GROUPS})


# ---------------- 管理员 / 客服 ----------------
class AdminMembershipViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminMembershipSerializer
    default_perm = 'admin:view'
    required_perms = {
        'create': 'admin:edit',
        'update': 'admin:edit',
        'partial_update': 'admin:edit',
        'destroy': 'admin:edit',
    }

    def get_queryset(self):
        qs = AdminMembership.objects.select_related('account', 'user').prefetch_related('roles')
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | Q(account__phone__icontains=keyword)
            )
        return qs

    def today_dispatch_metrics(self):
        if not hasattr(self, '_today_dispatch_metrics'):
            from .dispatch_original_facts import today_dispatch_totals
            self._today_dispatch_metrics = today_dispatch_totals(as_of=timezone.now())
        return self._today_dispatch_metrics

    def create(self, request, *args, **kwargs):
        from rest_framework.exceptions import PermissionDenied
        from wallet.book_write_gate import admit_wallet_write
        from .closure_recharge_accounts import account_create_closure_refusal
        denied = account_create_closure_refusal()
        if denied is not None:
            return denied
        serializer = AdminCreateMembershipSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            admit_wallet_write()
            if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                actor = ClubAccount.objects.filter(pk=request.account.pk, account_type=ClubAccount.AccountType.STAFF,
                    business_cycle=request.account.business_cycle).first()
                if self.required_perms['create'] not in get_account_permissions(actor):
                    raise PermissionDenied('本店开户权限已变化，请重新登录核对')
            denied = account_create_closure_refusal()
            if denied is not None:
                return denied
            account = ClubAccount.objects.create_account(
                username=data['username'],
                password=data['password'],
                nickname=data.get('nickname', ''),
                phone=data.get('phone') or None,
                account_type=ClubAccount.AccountType.STAFF,
            )
            user = User.objects.create_user(
                username=data['username'],
                password=None,
                nickname=data.get('nickname', ''),
                phone=data.get('phone') or None,
                role=User.Role.ADMIN,
                is_staff=False,
            )
            LegacyAccountMap.objects.create(
                legacy_user_id=user.id,
                account=account,
                legacy_role=User.Role.ADMIN,
            )
            if get_wallet(account=account, user=user, for_update=True, create=False) is None:
                raise WalletAddressingError('原客服钱包初始化待核对')
            membership = AdminMembership.objects.create(
                user=user,
                account=account,
                remark=data.get('remark', ''),
            )
            membership.roles.set(data['roles'])
        membership = self.get_queryset().get(pk=membership.pk)
        return Response(
            {'code': 0, 'data': AdminMembershipSerializer(membership).data},
            status=201,
        )

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        account = instance.account
        user = instance.user
        serializer = AdminUpdateMembershipSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            account_fields = []
            user_fields = []
            if 'nickname' in data:
                nickname = (data.get('nickname') or '').strip()[:50]
                account.nickname = nickname
                account_fields.append('nickname')
                user.nickname = nickname
                user_fields.append('nickname')
            if 'phone' in data:
                phone = (data.get('phone') or '').strip()[:20] or None
                if phone != account.phone:
                    account.is_phone_verified = False
                    user.is_phone_verified = False
                    account_fields.append('is_phone_verified')
                    user_fields.append('is_phone_verified')
                account.phone = phone
                account_fields.append('phone')
                user.phone = phone
                user_fields.append('phone')
            if account_fields:
                account.save(update_fields=account_fields)
            if user_fields:
                user.save(update_fields=user_fields)

            membership_fields = []
            if 'remark' in data:
                instance.remark = (data.get('remark') or '').strip()[:255]
                membership_fields.append('remark')
            is_super_admin = (
                instance.roles.filter(code='super_admin').exists()
                or bool(user and user.is_superuser)
            )
            # 业务超管的角色与启用状态受保护，不依赖 Django 超级用户字段。
            if not is_super_admin:
                if 'roles' in data:
                    instance.roles.set(data['roles'])
                if 'is_active' in data:
                    instance.is_active = truthy(data.get('is_active'))
                    membership_fields.append('is_active')
            if membership_fields:
                instance.save(update_fields=membership_fields)

        instance = self.get_queryset().get(pk=instance.pk)
        return Response({'code': 0, 'data': AdminMembershipSerializer(instance).data})

    def perform_destroy(self, instance):
        if (
            instance.roles.filter(code='super_admin').exists()
            or bool(instance.user and instance.user.is_superuser)
        ):
            from rest_framework.exceptions import ValidationError
            raise ValidationError('超级管理员不可删除')
        instance.delete()


# ---------------- 操作审计日志 ----------------
class AuditLogViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminAuditLogSerializer
    default_perm = 'audit:view'

    def get_queryset(self):
        from stores.license_audit import restrict_audit_logs
        qs = restrict_audit_logs(AdminAuditLog.objects.select_related('operator').exclude(resource='order-export'))
        operator = self.request.query_params.get('operator')
        if operator:
            qs = qs.filter(operator_id=operator)
        keyword = self.request.query_params.get('keyword')
        if keyword:
            qs = qs.filter(
                Q(operator_name__icontains=keyword)
                | Q(path__icontains=keyword)
                | Q(resource__icontains=keyword)
            )
        method = self.request.query_params.get('method')
        if method:
            qs = qs.filter(method=method.upper())
        start_date = self.request.query_params.get('start_date')
        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)
        end_date = self.request.query_params.get('end_date')
        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)
        return qs
