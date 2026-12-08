"""签到、补签、奖励结算与老板端成就。

从 users/views.py 按领域切出（第 14 轮）；import 路径由 users/views.py 保持不变。
"""

import calendar
from . import checkin_receipts
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from common.api_envelope import error_response
from common.logging_utils import log_money_event
from datetime import datetime, time, timedelta
from django.db import IntegrityError
from django.db.models import Q, Subquery, Sum
from django.utils import timezone
from engagement.achievement_metrics import confirmed_service_metrics
from engagement.models import EarnedAchievement, PointFundingLot
from engagement.services import record_wallet_adjustment
from .models import Achievement, CheckinGift, CheckinMonthProgress, CheckinRecord, CheckinRuleConfig
from orders.models import OrderAddonPayment, OrderAddonRefund, OrderRefund
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView
from site_messages.checkin_notice import deliver
from site_messages.utils import create_cycle_message, create_message
from stores.conf import settings
from stores.context import current_currency_name
from stores.db import transaction
from stores.license_benefits import check_new_benefits
from users.notifier import notify_checkin_progress_after_commit
from wallet.book_snapshot import read_addressed_wallet, wallet_book_read
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.config_amounts import config_coin_units, project_config_amounts
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.notifier import notify_wallet_update
from wallet.services import DERIVED_KEY_PREFIX, claim_fund_write, get_wallet


class CustomerAchievementView(APIView):
    """老板成就馆与会员标签共享本店已确认服务实销口径。"""

    permission_classes = [IsClubAccountAuthenticated]

    @wallet_book_read
    def get(self, request):

        units = config_coin_units()
        agg = confirmed_service_metrics(request.account)
        earned = set(
            EarnedAchievement.objects.filter(
                account=request.account, business_cycle=request.account.business_cycle
            ).values_list("achievement_id", flat=True)
        )
        metrics = {
            Achievement.Metric.ORDERS: agg["count"],
            Achievement.Metric.AMOUNT: agg["amount"],
        }

        data = []
        for item in Achievement.objects.filter(Q(is_active=True) | Q(pk__in=earned)):
            current = metrics.get(item.metric, 0)
            row = {
                "code": item.code,
                "title": item.title,
                "desc": item.desc,
                "icon": item.icon,
                "metric": item.metric,
                "unlocked": item.pk in earned,
                "current": current,
                "target": item.target,
            }
            if item.metric == Achievement.Metric.AMOUNT:
                project_config_amounts(row, ("current", "target"), units)
            data.append(row)

        return Response({"code": 0, "data": data})


MONTHLY_CHECKIN_REWARDS = [10, 20, 30, 40, 50, 60, 200]


def _checkin_rule():
    rule, _ = CheckinRuleConfig.objects.get_or_create(pk=1)
    return rule


def resolve_checkin_reward(seq_in_month, gift_map=None):
    """签到奖励的**唯一**口径：返回 ``(gift, reward_amount)``。

    此前 GET（日历展示）和 POST（实际发钱）各自拼了一遍
    「有配置礼物就用礼物金额，否则按七日循环表取」的逻辑。
    两处只要有一处漏改，用户就会看到「日历上写着 200，签下去只到账 20」——
    这种账面与实发不一致的问题，用户会当成平台在耍赖。

    Args:
        seq_in_month: 本月第几次签到（从 1 开始）。
        gift_map: 可选的 ``{checkin_day: CheckinGift}`` 预取字典。
            渲染整月日历时传入可避免 N+1 查询；不传则按需单查。

    Returns:
        tuple[CheckinGift | None, int]: 命中的礼物配置与奖励金额
        （内部账务单位整数）。
    """
    if gift_map is not None:
        gift = gift_map.get(seq_in_month)
    else:
        gift = CheckinGift.objects.filter(
            checkin_day=seq_in_month,
            is_active=True,
        ).first()
    if gift is not None:
        return gift, gift.reward_amount
    index = (seq_in_month - 1) % len(MONTHLY_CHECKIN_REWARDS)
    return None, MONTHLY_CHECKIN_REWARDS[index]


def checkin_gift_payload(seq_in_month, gift=None):
    """统一的礼物展示结构，保证 GET / POST 两端字段与默认值完全一致。"""
    return {
        "name": gift.name if gift else f"第{seq_in_month}天签到礼物",
        "description": gift.description if gift else "",
        "icon": gift.icon if gift else "🎁",
    }


def _reward_for_seq(seq_in_month):
    """兼容旧调用点：只取奖励金额。"""
    return resolve_checkin_reward(seq_in_month)[1]


def _award_checkin(*, account, legacy_user, target_date, seq_in_month, is_makeup, wallet):
    """落一条签到记录并把奖励打进钱包。签到发钱的**唯一**实现。

    必须在 ``transaction.atomic`` 内调用：记录与入账要么一起成功，
    要么一起回滚 —— 否则会出现「记录写了钱没到」或「钱到了记录没写」，
    两种都会引来客诉且无法自证。

    并发保护依赖 ``CheckinRecord`` 上 (account, checkin_date) 的唯一约束：
    同日重复提交由数据库抛 ``IntegrityError``，调用方转成「该日期已签到」。

    Args:
        account: 签到的 ``ClubAccount``。
        legacy_user: 对应的旧 ``CustomUser``。
        target_date: 签到日期（补签时为过去某天）。
        seq_in_month: 本月第几次签到，决定奖励档位。
        is_makeup: 是否补签。
        wallet: 当前事务已锁定的老板钱包。

    Returns:
        tuple: ``(gift, reward_amount, checkin_record)``，奖励金额使用钱包单位。
    """
    gift, reward_amount = resolve_checkin_reward(seq_in_month)
    payload = checkin_gift_payload(seq_in_month, gift)

    amount = convert_coin_units(reward_amount, LEGACY_COIN_UNITS, wallet.coin_units_per_coin)
    if amount > 0 and (
        not wallet.is_active
        or max(wallet.balance, wallet.total_gift) + amount > coin_amount_limit(wallet.coin_units_per_coin)
    ):
        raise serializers.ValidationError("签到奖励暂无法入账，请联系门店核对钱包")
    record = CheckinRecord.objects.create(
        user=legacy_user,
        account=account,
        checkin_date=target_date,
        seq_in_month=seq_in_month,
        reward_amount=reward_amount,
        gift_name=payload["name"],
        gift_icon=payload["icon"],
        is_makeup=is_makeup,
    )

    if amount > 0:
        balance_before = wallet.balance
        wallet.balance += amount
        wallet.total_gift += amount
        wallet.save(update_fields=["balance", "total_gift"])
        reward_tx = Transaction.objects.create(
            wallet=wallet,
            amount=amount,
            coin_units_per_coin=wallet.coin_units_per_coin,
            tx_type=Transaction.TxType.REWARD,
            balance_before=balance_before,
            balance_after=wallet.balance,
            remark=f"月度签到礼物：{payload['name']}",
        )
        record_wallet_adjustment(wallet=wallet, tx=reward_tx, kind=PointFundingLot.Kind.GIFT)
        record.reward_transaction = reward_tx
        record.save(update_fields=["reward_transaction"])
        transaction.on_commit(lambda: notify_wallet_update(wallet))
        log_money_event(
            "checkin.reward",
            account_id=account.pk,
            user_id=getattr(legacy_user, "pk", None),
            tx_type=Transaction.TxType.REWARD,
            amount=amount,
            coin_units_per_coin=wallet.coin_units_per_coin,
            balance_before=balance_before,
            balance_after=wallet.balance,
            reason=f"seq={seq_in_month};makeup={is_makeup}",
        )
    return gift, amount, record


class CheckinSpendReview(APIException):
    status_code = 503
    default_code = "CHECKIN_SPEND_REVIEW"
    default_detail = "当日实付或退款流水待核对，请稍后刷新签到日历"


def _checkin_refund_credit(credit, wallet, order_id, seen, *, addon=False):
    order_ids = (None, order_id) if addon else (order_id,)
    if (
        credit.pk in seen
        or credit.wallet_id != wallet.pk
        or credit.order_id not in order_ids
        or credit.tx_type != Transaction.TxType.REFUND
        or credit.status != Transaction.Status.SUCCESS
        or credit.amount <= 0
        or credit.balance_after != credit.balance_before + credit.amount
        or credit.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        or credit.reversals.filter(status=Transaction.Status.SUCCESS).exists()
    ):
        raise CheckinSpendReview()
    seen.add(credit.pk)
    return convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)


def _checkin_main_refunds(refunds, wallet, seen):
    total = 0
    for refund in refunds.select_related(
        "customer_transaction",
        "points_refund__coin_transaction",
        "points_refund__redemption",
        "negotiation_execution__customer_transaction",
        "negotiation_execution__proposal__case",
    ):
        credit = refund.customer_transaction
        negotiated = getattr(refund, "negotiation_execution", None)
        if negotiated is not None:
            if (
                negotiated.proposal.case.order_id != refund.order_id
                or not negotiated.customer_transaction_id
                or (credit is not None and credit.pk != negotiated.customer_transaction_id)
            ):
                raise CheckinSpendReview()
            credit = negotiated.customer_transaction
        points_return = getattr(refund, "points_refund", None)
        if points_return is not None:
            if (
                points_return.redemption.order_id != refund.order_id
                or bool(points_return.coin_units) != bool(points_return.coin_transaction_id)
                or (credit is not None and credit.pk != points_return.coin_transaction_id)
            ):
                raise CheckinSpendReview()
            credit = points_return.coin_transaction
            if credit is None:
                continue
        if credit is None:
            total += convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        else:
            returned = _checkin_refund_credit(credit, wallet, refund.order_id, seen)
            if points_return is not None and returned != convert_coin_units(
                points_return.coin_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS
            ):
                raise CheckinSpendReview()
            total += returned
    return total


def _daily_paid_amount(account, target_date, *, wallet):
    """按实际付款日统计服务、礼物和加购的店币实付净额。"""
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(target_date, time.min), tz)
    end = start + timedelta(days=1)

    payments = (
        Transaction.objects.filter(
            wallet_id=wallet.pk,
            order__customer_account=account,
            order__business_cycle=account.business_cycle,
            status=Transaction.Status.SUCCESS,
            amount__lt=0,
            reversal_of__isnull=True,
            reversals__isnull=True,
            created_at__gte=start,
            created_at__lt=end,
        )
        .exclude(
            pk__in=Subquery(OrderAddonPayment.objects.values("buyer_transaction_id")),
        )
        .filter(
            Q(tx_type=Transaction.TxType.PAY, order__is_gift_snapshot=False)
            | Q(tx_type=Transaction.TxType.GIFT, order__is_gift_snapshot=True)
        )
    )
    order_paid = -sum(
        convert_coin_units(row["total"], row["coin_units_per_coin"], COIN_HUNDREDTHS)
        for row in payments.order_by().values("coin_units_per_coin").annotate(total=Sum("amount"))
    )
    seen_refunds = set()
    order_refunded = _checkin_main_refunds(
        OrderRefund.objects.filter(order_id__in=Subquery(payments.values("order_id"))), wallet, seen_refunds
    )

    addons = OrderAddonPayment.objects.filter(
        intent__buyer=account,
        intent__order__business_cycle=account.business_cycle,
        buyer_transaction__wallet_id=wallet.pk,
        buyer_transaction__status=Transaction.Status.SUCCESS,
        buyer_transaction__tx_type=Transaction.TxType.PAY,
        buyer_transaction__amount__lt=0,
        buyer_transaction__reversal_of__isnull=True,
        buyer_transaction__reversals__isnull=True,
        paid_at__gte=start,
        paid_at__lt=end,
    )
    addon_paid = -sum(
        convert_coin_units(row["total"], row["buyer_transaction__coin_units_per_coin"], COIN_HUNDREDTHS)
        for row in addons.order_by()
        .values("buyer_transaction__coin_units_per_coin")
        .annotate(total=Sum("buyer_transaction__amount"))
    )
    addon_refunds = OrderAddonRefund.objects.filter(
        payment_id__in=Subquery(addons.values("pk")),
    ).select_related("buyer_transaction", "payment__intent")
    addon_refunded = 0
    for refund in addon_refunds:
        if refund.order_id != refund.payment.intent.order_id or not refund.matches_buyer_credit_amount():
            raise CheckinSpendReview()
        addon_refunded += _checkin_refund_credit(
            refund.buyer_transaction, wallet, refund.order_id, seen_refunds, addon=True
        )
    spend = order_paid + addon_paid - order_refunded - addon_refunded
    if spend < 0:
        raise CheckinSpendReview()
    return spend * wallet.coin_units_per_coin // COIN_HUNDREDTHS


def _sync_makeup_card(progress, rule, today_spend, today, *, units, license_allows_grant):
    """消费满档后按天发一张补签卡，月库存最多保留配置上限。"""
    grant_key = today.isoformat()
    grant_days = list(progress.card_grant_days or [])
    if (
        license_allows_grant
        and today_spend >= convert_coin_units(rule.makeup_card_spend_required, LEGACY_COIN_UNITS, units)
        and grant_key not in grant_days
        and progress.makeup_cards < rule.max_makeup_cards
    ):
        progress.makeup_cards += 1
        grant_days.append(grant_key)
        progress.card_grant_days = grant_days
        progress.save(update_fields=["makeup_cards", "card_grant_days", "updated_at"])
        notify_checkin_progress_after_commit(progress.year, progress.month)
        return True
    return False


def _continuous_days(checked_days, today):
    """根据本月已签日期集合，计算截至今天的连续签到天数。"""
    if today.day not in checked_days:
        return 0
    days = 0
    cursor = today.day
    while cursor >= 1 and cursor in checked_days:
        days += 1
        cursor -= 1
    return days


class CheckinView(APIView):
    """老板月度消费签到：满额签到、补签卡及全勤 KOOK Tag 奖励。"""

    permission_classes = [IsClubAccountAuthenticated]
    # 签到直接发钱，限流防连点刷奖励（仅作用于 POST，GET 日历不受影响）。
    throttle_scope = "checkin"

    def _month_records(self, account, today):
        return CheckinRecord.objects.filter(
            account=account,
            checkin_date__year=today.year,
            checkin_date__month=today.month,
        )

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return Response({"code": 403, "msg": "仅老板可签到"})
        try:
            return self._update_calendar(request)
        except WalletBookWritePaused:
            checkin_license, _ = check_new_benefits("CHECKIN")
            return self._read_calendar(request, checkin_license)

    @transaction.atomic
    def _update_calendar(self, request):
        admit_wallet_write()
        return self._calendar(request, allow_writes=True)

    @wallet_book_read
    def _read_calendar(self, request, checkin_license):
        return self._calendar(request, allow_writes=False, checkin_license=checkin_license)

    def _calendar(self, request, *, allow_writes, checkin_license=None):
        if allow_writes:
            rule = _checkin_rule()
            wallet = get_wallet(account=request.account, user=request.legacy_user, for_update=True)
            accounts = ClubAccount.objects.select_for_update()
        else:
            rule = CheckinRuleConfig.objects.filter(pk=1).first() or CheckinRuleConfig()
            wallet = read_addressed_wallet(account=request.account, user=request.legacy_user)
            accounts = ClubAccount.objects.all()
        current = accounts.get(pk=request.account.pk)
        if current.business_cycle != request.account.business_cycle or not current.license_membership_active:
            if allow_writes:
                transaction.set_rollback(True)
            return Response({"code": 409, "msg": "账号状态已变化，请重新登录后查看签到"}, status=409)
        today = timezone.localdate()
        progress_key = {"account": request.account, "year": today.year, "month": today.month}
        if allow_writes:
            progress, created = CheckinMonthProgress.objects.select_for_update().get_or_create(
                **progress_key,
                defaults={"user": request.legacy_user},
            )
        else:
            progress = CheckinMonthProgress.objects.filter(**progress_key).first() or CheckinMonthProgress()
        records = self._month_records(request.account, today)
        checked_days = sorted(r.checkin_date.day for r in records)
        checked_set = set(checked_days)
        checked_count = len(checked_days)
        today_checked = today.day in checked_set
        units = wallet.coin_units_per_coin
        today_spend = _daily_paid_amount(request.account, today, wallet=wallet)
        daily_required = convert_coin_units(rule.daily_spend_required, LEGACY_COIN_UNITS, units)
        if allow_writes:
            checkin_license, _ = check_new_benefits("CHECKIN")
        checkin_allowed = checkin_license == "ALLOW"
        if allow_writes:
            granted = _sync_makeup_card(
                progress, rule, today_spend, today, units=units, license_allows_grant=checkin_allowed
            )
            if created and not granted:
                notify_checkin_progress_after_commit(progress.year, progress.month)

        gifts = {gift.checkin_day: gift for gift in CheckinGift.objects.filter(is_active=True)}
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        rewards = []
        for day in range(1, days_in_month + 1):
            # 与 POST 走同一个 resolve_checkin_reward，日历展示的金额
            # 就是签下去真正会到账的金额。
            gift, amount = resolve_checkin_reward(day, gifts)
            rewards.append(
                {
                    "seq": day,
                    "amount": convert_coin_units(amount, LEGACY_COIN_UNITS, units),
                    **checkin_gift_payload(day, gift),
                }
            )
        next_seq = checked_count if today_checked else checked_count + 1
        next_gift, next_reward = resolve_checkin_reward(next_seq, gifts)

        return Response(
            {
                "code": 0,
                "data": {
                    "year": today.year,
                    "month": today.month,
                    "account_business_cycle": current.business_cycle,
                    "days_in_month": days_in_month,
                    "today": today.day,
                    "today_checked": today_checked,
                    "checked_days": checked_days,
                    "checked_count": checked_count,
                    "continuous_days": _continuous_days(checked_set, today),
                    "rewards": rewards,
                    "next_reward": convert_coin_units(next_reward, LEGACY_COIN_UNITS, units),
                    "next_gift": checkin_gift_payload(next_seq, next_gift),
                    "balance": wallet.balance,
                    "coin_units_per_coin": units,
                    "today_spend": today_spend,
                    "daily_spend_required": daily_required,
                    "makeup_card_spend_required": convert_coin_units(
                        rule.makeup_card_spend_required, LEGACY_COIN_UNITS, units
                    ),
                    "today_eligible": checkin_allowed and today_spend >= daily_required,
                    "license_status": checkin_license,
                    "makeup_cards": progress.makeup_cards,
                    "max_makeup_cards": rule.max_makeup_cards,
                    "card_earned_today": today.isoformat() in (progress.card_grant_days or []),
                    "makeup_available_days": [day for day in range(1, today.day) if day not in checked_set],
                    "full_attendance": progress.full_attendance_awarded,
                    "full_attendance_reward": {
                        "name": rule.full_attendance_reward_name,
                        "description": rule.full_attendance_reward_desc,
                        "icon": "🏆",
                        "tag_code": rule.full_attendance_tag_code,
                    },
                },
            }
        )

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return Response({"code": 403, "msg": "仅老板可签到"})

        requested_day = request.data.get("day")
        is_makeup = requested_day not in (None, "")
        key = None
        if "client_request_id" in request.data or "expected_date" in request.data:
            key = serializers.CharField(max_length=64).run_validation(request.data.get("client_request_id"))
            if key.startswith(DERIVED_KEY_PREFIX):
                raise serializers.ValidationError("签到请求编号无效")
            expected_date = serializers.DateField().run_validation(request.data.get("expected_date"))
            expected_cycle = serializers.IntegerField(min_value=1).run_validation(
                request.data.get("account_business_cycle")
            )
            if expected_cycle != request.account.business_cycle:
                return error_response(409, "CHECKIN_ACCOUNT_CHANGED", "原签到请求属于其他账号周期")
            if (
                is_makeup
                and serializers.IntegerField(min_value=1, max_value=31).run_validation(requested_day)
                != expected_date.day
            ):
                raise checkin_receipts.CheckinReceiptConflict("补签日期与原请求不一致")
            signature = checkin_receipts.fingerprint(request.account, expected_date, is_makeup)

        def replay(*, lock=False):
            if key:
                result = checkin_receipts.find(request.account, key, signature, expected_date, is_makeup, lock=lock)
                if result is not None:
                    return Response({"code": 0, "data": result, "replayed": True, "msg": "已恢复原签到回执"})
            return None

        recovered = replay()
        if recovered is not None:
            return recovered
        checkin_license, _ = check_new_benefits("CHECKIN")
        checkin_allowed = checkin_license == "ALLOW"
        if not is_makeup and checkin_license == "UNKNOWN":
            return error_response(503, "LICENSE_UNAVAILABLE", "门店授权状态暂时无法核验，请稍后重试")
        if not is_makeup and not checkin_allowed:
            return Response({"code": 403, "msg": "门店授权暂不允许发放新的签到权益，请联系平台"}, status=403)
        full_attendance_just_awarded = False
        notice_cycle = request.account.business_cycle
        recover_notice = getattr(settings, "CHECKIN_NOTICE_RECOVERY_ENABLED", False) and getattr(
            settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False
        )

        try:
            with transaction.atomic():
                admit_wallet_write()
                rule = _checkin_rule()
                wallet = get_wallet(account=request.account, user=request.legacy_user, for_update=True)
                units = wallet.coin_units_per_coin
                current = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
                if current.business_cycle != request.account.business_cycle or not current.license_membership_active:
                    transaction.set_rollback(True)
                    return Response({"code": 409, "msg": "账号状态已变化，请重新登录后签到"}, status=409)
                recovered = replay(lock=True)
                if recovered is not None:
                    return recovered
                today = timezone.localdate()
                first_allowed_date = today.replace(day=1) if is_makeup else today
                if key and not first_allowed_date <= expected_date <= today:
                    transaction.set_rollback(True)
                    return error_response(409, "CHECKIN_DATE_CHANGED", "签到日期已变化，请刷新后重新选择")
                target_date = today
                if is_makeup:
                    try:
                        target_date = today.replace(day=int(requested_day))
                    except (TypeError, ValueError):
                        return Response({"code": 400, "msg": "请选择有效的补签日期"})
                    if target_date >= today:
                        return Response({"code": 400, "msg": "只能补签本月今日之前的日期"})
                progress, _ = CheckinMonthProgress.objects.select_for_update().get_or_create(
                    account=request.account,
                    year=today.year,
                    month=today.month,
                    defaults={"user": request.legacy_user},
                )
                # A concurrent check-in can make this request wait past the
                # license deadline. Decide again after that wait, before any
                # new card or reward is granted. Existing makeup cards remain
                # usable even when new issuance is unavailable.
                checkin_license, _ = check_new_benefits("CHECKIN")
                checkin_allowed = checkin_license == "ALLOW"
                if not is_makeup and not checkin_allowed:
                    transaction.set_rollback(True)
                    if checkin_license == "UNKNOWN":
                        return error_response(503, "LICENSE_UNAVAILABLE", "门店授权状态暂时无法核验，请稍后重试")
                    return Response({"code": 403, "msg": "门店授权暂不允许发放新的签到权益，请联系平台"}, status=403)
                today_spend = _daily_paid_amount(request.account, today, wallet=wallet)
                _sync_makeup_card(progress, rule, today_spend, today, units=units, license_allows_grant=checkin_allowed)

                if is_makeup:
                    if progress.makeup_cards <= 0:
                        return Response({"code": 400, "msg": "暂无可用补签卡"})
                    if (
                        self._month_records(request.account, today)
                        .filter(
                            checkin_date=target_date,
                        )
                        .exists()
                    ):
                        return Response({"code": 400, "msg": "该日期已签到"})
                else:
                    daily_required = convert_coin_units(rule.daily_spend_required, LEGACY_COIN_UNITS, units)
                    if today_spend < daily_required:
                        needed = (daily_required - today_spend) // units
                        return Response(
                            {
                                "code": 400,
                                "msg": (
                                    f"今日还需消费 {needed} {current_currency_name()}才可签到"
                                    if needed
                                    else "今日消费尚未达到签到门槛"
                                ),
                            }
                        )
                    if (
                        self._month_records(request.account, today)
                        .filter(
                            checkin_date=today,
                        )
                        .exists()
                    ):
                        return Response({"code": 400, "msg": "今日已签到"})

                if key:
                    allowed, reason = claim_fund_write(
                        account=request.account, request_id=key, scope=checkin_receipts.SCOPE
                    )
                    if not allowed:
                        transaction.set_rollback(True)
                        return Response({"code": 409, "msg": reason}, status=409)
                if is_makeup:
                    progress.makeup_cards -= 1
                    progress.save(update_fields=["makeup_cards", "updated_at"])
                seq_in_month = self._month_records(request.account, today).count() + 1
                gift, reward_amount, record = _award_checkin(
                    account=request.account,
                    legacy_user=request.legacy_user,
                    target_date=target_date,
                    seq_in_month=seq_in_month,
                    is_makeup=is_makeup,
                    wallet=wallet,
                )

                checked_count = self._month_records(request.account, today).count()
                days_in_month = calendar.monthrange(today.year, today.month)[1]
                if checkin_allowed and checked_count == days_in_month and not progress.full_attendance_awarded:
                    progress.full_attendance_awarded = True
                    progress.full_attendance_reward_name = rule.full_attendance_reward_name
                    progress.full_attendance_tag_code = rule.full_attendance_tag_code
                    progress.full_attendance_awarded_at = timezone.now()
                    if recover_notice:
                        progress.full_attendance_notice_intent = True
                        progress.full_attendance_notice_cycle = notice_cycle
                        progress.full_attendance_notice_detail = rule.full_attendance_reward_desc
                    progress.save(
                        update_fields=[
                            "full_attendance_awarded",
                            "full_attendance_reward_name",
                            "full_attendance_tag_code",
                            "full_attendance_awarded_at",
                            "full_attendance_notice_intent",
                            "full_attendance_notice_cycle",
                            "full_attendance_notice_detail",
                            "updated_at",
                        ]
                    )
                    full_attendance_just_awarded = True
                notify_checkin_progress_after_commit(progress.year, progress.month)
                result = {
                    "record_id": record.pk,
                    "account_business_cycle": current.business_cycle,
                    "checkin_date": target_date.isoformat(),
                    "is_makeup": is_makeup,
                    "reward_amount": reward_amount,
                    "gift": checkin_gift_payload(seq_in_month, gift),
                    "seq_in_month": seq_in_month,
                    "checked_count": checked_count,
                    "balance": wallet.balance,
                    "coin_units_per_coin": units,
                    "makeup_cards": progress.makeup_cards,
                    "full_attendance_awarded": full_attendance_just_awarded,
                }
                if key:
                    checkin_receipts.save(request.account, key, signature, result)
        except WalletBookWritePaused:
            recovered = replay()
            if recovered is not None:
                return recovered
            return error_response(503, "WALLET_BOOK_WRITE_PAUSED", "门店钱包正在切换记账单位，请稍后刷新签到日历")
        except IntegrityError:
            return Response({"code": 400, "msg": "该日期已签到"})

        if full_attendance_just_awarded:
            if recover_notice:
                transaction.on_commit(lambda: deliver(progress.pk), robust=True)
            else:
                guarded = getattr(settings, "PROVIDER_LIFECYCLE_INTEGRATION_ENABLED", False)
                writer = create_cycle_message if guarded else create_message
                transaction.on_commit(
                    lambda: writer(
                        recipient_id=getattr(request.legacy_user, "id", None),
                        recipient_account_id=request.account.id,
                        recipient_business_cycle=notice_cycle if guarded else None,
                        title="月度全勤奖励已获得",
                        preview=f"恭喜获得 {rule.full_attendance_reward_name}",
                        detail=rule.full_attendance_reward_desc,
                        action_url="/pages/checkin/index",
                    ),
                    robust=True,
                )

        return Response(
            {
                "code": 0,
                "msg": "补签成功" if is_makeup else "签到成功",
                "data": result,
            }
        )
