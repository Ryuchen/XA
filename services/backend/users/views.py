import calendar
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, time, timedelta

from PIL import Image, UnidentifiedImageError
from stores.conf import settings
from stores.context import current_currency_name
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, IntegrityError, InterfaceError
from stores.db import transaction
from django.db.models import (
    BigIntegerField, Case, Count, Exists, ExpressionWrapper, F, FloatField, IntegerField, OuterRef,
    Prefetch, Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from club_accounts.authentication import ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount, WechatIdentity
from club_accounts.permissions import IsClubAccountAuthenticated, resolve_club_account
from club_accounts.tokens import refresh_account_access_token
from orders.models import GameCategory, Order, ServiceItem
from orders.catalog import skill_service_q, visible_service_q
from site_messages.utils import create_message
from wallet.book_snapshot import read_addressed_wallet, wallet_book_read
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.models import (
    Transaction,
    get_pass_daily_price,
    get_pass_delay_seconds,
    get_platform_wallet,
)
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units, submitted_coin_units
from wallet.services import WalletAddressingError, get_wallet, claim_fund_write, peek_fund_write
from wallet.receipts import fund_success, recover_fund_result
from common.logging_utils import log_money_event
from common.media import build_media_url
from common.catalog_images import bounded_public_image_url

from .models import (
    Achievement, CheckinGift, CheckinMonthProgress, CheckinRecord, CheckinRuleConfig,
    CustomerGameProfile, EscortProfile, EscortSchedule, ProviderPassPurchase, ProviderQualification,
    WechatPhoneLock,
)

User = get_user_model()

ROLE_REVERSE_MAP = {
    ClubAccount.AccountType.BOSS: 'customer',
    ClubAccount.AccountType.PROVIDER: 'provider',
    ClubAccount.AccountType.STAFF: 'support',
}

WECHAT_API_TIMEOUT = 5


def _validate_avatar(avatar):
    if avatar.size > 5 * 1024 * 1024:
        raise ValueError('头像不能超过 5MB')
    try:
        picture = Image.open(avatar)
        extension = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}.get(picture.format)
        if not extension or picture.width * picture.height > 20_000_000:
            raise ValueError('请使用不超过 2000 万像素的 JPG、PNG 或 WebP 头像')
        picture.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('头像图片内容无效') from exc
    avatar.seek(0)
    avatar.name = f'{uuid.uuid4().hex}.{extension}'


class WechatLoginError(ValueError):
    def __init__(self, message, error_code='WECHAT_UNAVAILABLE', code=400):
        super().__init__(message)
        self.error_code = error_code
        self.code = code


def _wechat_binding_info(account):
    wechat_bound = bool(account.is_openid_bound and (account.openid or account.wechat_identities.exists()))
    phone_verified = bool(account.phone and account.is_phone_verified)
    return {
        'isWechatBound': wechat_bound,
        'isH5WechatBound': account.wechat_identities.filter(channel='OFFICIAL_H5', appid=settings.WECHAT_H5_APPID).exists(),
        'isPhoneVerified': phone_verified,
        'bindingState': 'PHONE_BOUND' if wechat_bound and phone_verified else (
            'WECHAT_BOUND' if wechat_bound else 'UNBOUND'
        ),
    }


def _legacy_user_for_account(account):
    mapping = getattr(account, 'legacy_mapping', None)
    return User.objects.filter(pk=mapping.legacy_user_id).first() if mapping else None


def _lock_wechat_phone(phone):
    # Account rows cannot lock an as-yet-unowned phone. Both entry points must
    # acquire this stable row BEFORE account locks and hold it until commit.
    if phone:
        WechatPhoneLock.objects.get_or_create(phone=phone)
        WechatPhoneLock.objects.select_for_update().get(phone=phone)


def _wechat_http_get(url):
    with urllib.request.urlopen(url, timeout=WECHAT_API_TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8'))


class AccountLoginView(APIView):
    """陪玩端账号密码登录：仅服务 PROVIDER 角色。

    陪玩账号由客服在后台开户（见 console 的创建陪玩账号接口），此端点只负责校验登录，
    不再接收 role / bindCode，也不会改写既有账号角色。
    开发期 WECHAT_MOCK_LOGIN=True 时按用户名自动创建陪玩账号、不强校验密码；
    生产环境用 ClubAccount 密码哈希校验真实密码。
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    # 口令登录：爆破的首选目标，限流优先级最高。
    throttle_scope = 'login'

    def post(self, request):
        # Keep the old URL, but require the same password+SMS proof as the new flow.
        from .password_login import PasswordLoginView
        return PasswordLoginView().post(request)


class AccountRefreshView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        raw_refresh_token = request.data.get('refresh')
        if not raw_refresh_token:
            return Response({'code': 400, 'msg': '缺少 refresh token'})
        try:
            access_token = refresh_account_access_token(raw_refresh_token)
        except (DatabaseError, InterfaceError) as exc:
            raise ClubAccountAuthenticationUnavailable() from exc
        except TokenError:
            return Response(
                {'code': 401, 'msg': '登录已过期，请重新登录'},
                status=401,
            )
        return Response({'code': 0, 'data': {'token': access_token}})


class MeView(APIView):
    """当前登录用户资料：GET 读取，PATCH 更新昵称/手机号/常用游戏资料。"""
    permission_classes = [IsClubAccountAuthenticated]

    def _serialize(self, account):
        game_profiles = [
            {
                'game_category': profile.game_category_id,
                'game_category_name': profile.game_category.name,
                'region': profile.region,
                'nickname': profile.nickname,
                'uid': profile.uid,
                'is_default': profile.is_default,
            }
            for profile in account.game_profiles.select_related('game_category').filter(
                game_category__is_active=True,
            )
        ]
        return {
            'id': str(account.id),
            'username': account.username,
            'nickname': account.nickname or account.username,
            'role': ROLE_REVERSE_MAP.get(account.account_type, 'customer'),
            'phone': account.phone or '',
            'avatar': bounded_public_image_url(account.avatar_url or ''),
            'game_region': account.game_region,
            'game_nickname': account.game_nickname,
            'game_uid': account.game_uid,
            'game_profiles': game_profiles,
            **_wechat_binding_info(account),
        }

    def get(self, request):
        return Response({'code': 0, 'data': self._serialize(request.account)})

    def patch(self, request):
        account = request.account
        legacy_user = getattr(request, 'legacy_user', None)
        if 'phone' in request.data:
            phone = request.data.get('phone') or ''
            if not isinstance(phone, str):
                return Response({'code': 400, 'errorCode': 'INVALID_INPUT', 'msg': '手机号格式错误'})
            if account.account_type == ClubAccount.AccountType.BOSS and phone.strip() != (account.phone or ''):
                return Response({
                    'code': 400,
                    'errorCode': 'PHONE_VERIFICATION_REQUIRED',
                    'msg': '请通过微信手机号授权修改绑定手机号',
                })
        # Validate every scalar before game profile writes, so malformed mixed
        # updates cannot save one part and then report a validation failure.
        editable = {'nickname': 50, 'phone': 20, 'game_region': 50,
                    'game_nickname': 50, 'game_uid': 50}
        for field, max_len in editable.items():
            if field not in request.data:
                continue
            value = request.data.get(field) or ''
            if not isinstance(value, str) or len(value.strip()) > max_len:
                return Response({'code': 400, 'msg': f'{field} 格式或长度无效'})
        game_profiles = request.data.get('game_profiles')
        if game_profiles is not None:
            if account.account_type != ClubAccount.AccountType.BOSS:
                return Response({'code': 403, 'msg': '仅老板可维护常用游戏资料'})
            if not isinstance(game_profiles, list):
                return Response({'code': 400, 'msg': 'game_profiles 必须为数组'})
            category_ids = [item.get('game_category') for item in game_profiles if isinstance(item, dict)]
            if len(category_ids) != len(game_profiles) or any(not isinstance(item, int) for item in category_ids):
                return Response({'code': 400, 'msg': '请选择有效的游戏类目'})
            if len(set(category_ids)) != len(category_ids):
                return Response({'code': 400, 'msg': '游戏类目不能重复'})
            active_categories = set(
                GameCategory.objects.filter(id__in=category_ids, is_active=True).values_list('id', flat=True)
            )
            if active_categories != set(category_ids):
                return Response({'code': 400, 'msg': '包含不存在或已停用的游戏类目'})

            normalized = []
            for item in game_profiles:
                values = {}
                for source, target in (('region', 'region'), ('nickname', 'nickname'), ('uid', 'uid')):
                    raw_value = item.get(source) or ''
                    if not isinstance(raw_value, str):
                        return Response({'code': 400, 'msg': f'{source} 格式无效'})
                    value = raw_value.strip()
                    if len(value) > 50:
                        return Response({'code': 400, 'msg': f'{source} 长度不能超过 50'})
                    values[target] = value
                values['game_category_id'] = item['game_category']
                values['is_default'] = bool(item.get('is_default'))
                normalized.append(values)

            with transaction.atomic():
                locked_account = ClubAccount.objects.select_for_update().get(pk=account.pk)
                if (locked_account.account_type != ClubAccount.AccountType.BOSS or not locked_account.is_active
                        or not locked_account.can_login or not locked_account.license_membership_active
                        or locked_account.business_cycle != account.business_cycle):
                    return Response({'code': 409, 'msg': '老板账号状态已变化，请重新登录'}, status=409)
                account = locked_account
                default_assigned = False
                saved_profiles = []
                for values in normalized:
                    has_content = any(values[field] for field in ('region', 'nickname', 'uid'))
                    if not has_content:
                        CustomerGameProfile.objects.filter(
                            account=account,
                            game_category_id=values['game_category_id'],
                        ).delete()
                        continue
                    is_default = values.pop('is_default') and not default_assigned
                    profile, _ = CustomerGameProfile.objects.update_or_create(
                        account=account,
                        game_category_id=values.pop('game_category_id'),
                        defaults={
                            **values,
                            'user': legacy_user,
                            'is_default': is_default,
                        },
                    )
                    if is_default:
                        default_assigned = True
                    saved_profiles.append(profile)
                CustomerGameProfile.objects.filter(account=account).exclude(
                    game_category_id__in=category_ids,
                ).delete()
                if saved_profiles and not default_assigned:
                    saved_profiles[0].is_default = True
                    saved_profiles[0].save(update_fields=['is_default'])
                    default_assigned = True
                default_profile = next((item for item in saved_profiles if item.is_default), None)
                if default_profile is None and saved_profiles:
                    default_profile = saved_profiles[0]
                account.game_region = default_profile.region if default_profile else ''
                account.game_nickname = default_profile.nickname if default_profile else ''
                account.game_uid = default_profile.uid if default_profile else ''
                account.save(update_fields=['game_region', 'game_nickname', 'game_uid'])
                if legacy_user:
                    legacy_user.game_region = account.game_region
                    legacy_user.game_nickname = account.game_nickname
                    legacy_user.game_uid = account.game_uid
                    legacy_user.save(update_fields=[
                        'game_region', 'game_nickname', 'game_uid',
                    ])

        # 允许更新的字段及其最大长度
        editable = {
            'nickname': 50,
            'phone': 20,
            'game_region': 50,
            'game_nickname': 50,
            'game_uid': 50,
        }
        updated_fields = []
        for field, max_len in editable.items():
            if field not in request.data:
                continue
            value = (request.data.get(field) or '').strip()
            if len(value) > max_len:
                return Response({'code': 400, 'msg': f'{field} 长度不能超过 {max_len}'})
            if field == 'phone' and value != (account.phone or ''):
                account.is_phone_verified = False
                updated_fields.append('is_phone_verified')
            setattr(account, field, value)
            updated_fields.append(field)

        if updated_fields:
            account.save(update_fields=updated_fields)
            if legacy_user:
                for field in updated_fields:
                    setattr(legacy_user, field, getattr(account, field))
                legacy_user.save(update_fields=updated_fields)

        return Response({'code': 0, 'msg': '已更新', 'data': self._serialize(account)})


class MeAvatarView(APIView):
    """用户主动选择微信头像后，仅更新当前登录老板的头像。"""
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return Response({'code': 403, 'msg': '仅老板可通过此入口修改头像'})
        avatar = request.FILES.get('avatar')
        if not avatar:
            return Response({'code': 400, 'msg': '请选择头像'})
        try:
            _validate_avatar(avatar)
        except ValueError as exc:
            return Response({'code': 400, 'errorCode': 'INVALID_AVATAR', 'msg': str(exc)})
        with transaction.atomic():
            account = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
            account.avatar = avatar
            account.save(update_fields=['avatar'])
            account.avatar_url = build_media_url(request, account.avatar)
            account.save(update_fields=['avatar_url'])
            if request.legacy_user:
                User.objects.filter(pk=request.legacy_user.pk).update(avatar_url=account.avatar_url)
        return Response({'code': 0, 'data': {'avatar': account.avatar_url}})


def _provider_display_labels(account_ids):
    from engagement.models import MemberTag, ProviderNaming

    checked_at = timezone.now()
    names = ProviderNaming.objects.filter(
        provider_id__in=account_ids, provider_business_cycle=F('provider__business_cycle'),
        is_visible=True, expires_at__gt=checked_at,
    ).order_by().values_list('provider_id', 'pk', 'title', 'expires_at', Value(False), Value(False))
    tags = MemberTag.objects.filter(
        account_id__in=account_ids, is_active=True, reviewed_at__isnull=False, suspended_at__isnull=True,
    ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=checked_at)).order_by().values_list(
        'account_id', 'pk', 'title', 'expires_at', 'highlighted', Value(True),
    )
    naming_map = {}
    tag_map = {}
    for account_id, pk, title, expires_at, highlighted, is_tag in names.union(tags, all=True):
        label = {'id': pk, 'title': title, 'expires_at': expires_at}
        if is_tag:
            tag_map.setdefault(account_id, []).append(dict(label, highlighted=bool(highlighted)))
        else:
            naming_map.setdefault(account_id, []).append(label)
    for rows in naming_map.values():
        rows.sort(key=lambda row: row['expires_at'], reverse=True)
    for rows in tag_map.values():
        rows.sort(key=lambda row: row['id'], reverse=True)
        del rows[3:]
    return naming_map, tag_map


class EscortProfileListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, provider_id=None):
        return self._get(request, resolve_club_account(request), provider_id)

    @wallet_book_read
    def _get(self, request, account, provider_id):
        game = request.query_params.get('game', '').strip()
        game_category_id = request.query_params.get('game_category', '').strip()
        service_item_id = request.query_params.get('service_item', '').strip()
        gender = request.query_params.get('gender', 'ANY')
        if gender not in ('ANY', 'MALE', 'FEMALE'):
            return Response({'code': 400, 'msg': '陪玩性别参数无效'}, status=400)
        detail = provider_id is not None
        shortcuts = not detail and request.query_params.get('shortcuts') == '1'
        picker = not detail and request.query_params.get('picker') == '1' and not shortcuts
        directory = detail or shortcuts or (request.query_params.get('directory') == '1' and not service_item_id)
        service = None
        if service_item_id:
            if not service_item_id.isascii() or not service_item_id.isdigit() or len(service_item_id) > 18:
                return Response({'code': 400, 'msg': '服务项目参数无效'}, status=400)
            service = ServiceItem.objects.filter(visible_service_q(), pk=int(service_item_id)).select_related(
                'game_category', 'required_level', 'service_category',
            ).first()
            if service is None:
                if detail:
                    return Response({'code': 404, 'msg': '服务已下架，请返回重新选择'}, status=404)
                return Response({'code': 0, 'data': []})
        if game_category_id and (not game_category_id.isascii() or not game_category_id.isdigit() or len(game_category_id) > 18):
            return Response({'code': 400, 'msg': '游戏类目参数无效'}, status=400)
        profiles = EscortProfile.objects.filter(
            is_verified=True,
            account__is_active=True, account__can_login=True, account__can_view=True,
        ).select_related('account', 'user', 'level').prefetch_related(
            'game_categories',
            Prefetch('service_items', queryset=ServiceItem.objects.select_related('game_category')),
            'user__schedules',
            Prefetch('qualifications', queryset=ProviderQualification.objects.select_related('game_category')),
        )
        if settings.PROVIDER_WECHAT_GATE_ENABLED:
            profiles = profiles.annotate(has_wechat_identity=Exists(
                WechatIdentity.objects.filter(account_id=OuterRef('account_id')),
            ))
        from .qualifications import filtered_qualifications,serialize_qualification,qualification_rows,service_requirement,scope_matches,service_skill
        if detail:
            profiles = profiles.filter(account_id=provider_id)
        qualification_filter = None if detail else filtered_qualifications(request.query_params)
        if qualification_filter is not None:profiles=profiles.filter(qualification_filter).distinct()
        recent_ids = []
        if shortcuts:
            if account is None:
                return Response({'code': 401, 'msg': '登录后可查看最近选择的陪玩'}, status=401)
            from .companion_shortcuts import recent_provider_ids
            recent_ids = recent_provider_ids(account)
            profiles = profiles.filter(Q(account_id__in=recent_ids) | Q(recommendation_slot__isnull=False))
        if gender != 'ANY' and not detail:
            profiles = profiles.filter(gender=gender)
        from orders.capacity import CONFIG_KEY as CAPACITY_KEY, current_capacity_limit
        from wallet.club_rules import DEPOSIT_TARGET_KEY, parse_deposit_targets
        from wallet.models import SystemConfig
        from wallet.refund_deposit import protection_enabled
        from wallet.refund_recovery_order import RecoveryOfferRead, annotate_recovery_offer, enabled as recovery_order_enabled
        allow_refund_recovery = recovery_order_enabled()
        read_recovery_offer = protection_enabled()
        if read_recovery_offer:
            profiles = annotate_recovery_offer(profiles, allow_recovery=allow_refund_recovery)
        config_values = None
        cash_target = None
        if not directory:
            config_values = dict(SystemConfig.objects.filter(
                key__in=(DEPOSIT_TARGET_KEY, CAPACITY_KEY),
            ).values_list('key', 'value'))
            cash_target = parse_deposit_targets(config_values.get(DEPOSIT_TARGET_KEY))['cash_target']
            deposit_rule = Q(deposit_mode='EARNINGS') | Q(deposit_paid__gte=cash_target)
            if allow_refund_recovery:
                from wallet.models import RefundDepositDeficit
                deposit_rule |= Q(pk__in=RefundDepositDeficit.objects.filter(
                    remaining__gt=0).values('profile_id'))
            profiles = profiles.filter(deposit_rule).exclude(status=EscortProfile.Status.OFFLINE)
        if detail:
            # A visible profile remains browsable when its current availability or
            # service qualification changes; only the selection action is blocked.
            pass
        elif service_item_id.isdigit():
            # Legacy services with no game category do not require an explicit
            # service skill, matching order_acceptance_error and direct orders.
            if service.game_category_id is not None:
                skills=Q(service_items__id=int(service_item_id))
                if service.catalog_family:
                    skills |= Q(service_items__catalog_family=service.catalog_family,service_items__game_category_id=service.game_category_id,service_items__platform=service.platform)
                if service.gameplay_id:
                    skills |= Q(service_items__gameplay_id=service.gameplay_id,service_items__game_category_id=service.game_category_id,service_items__platform=service.platform)
                profiles = profiles.filter(skills).distinct()
        elif game_category_id.isdigit():
            # 精准筛选：仅展示可接该游戏类目的陪玩（未配置可接游戏的陪玩不出现）
            profiles = profiles.filter(game_categories__id=int(game_category_id), game_categories__is_active=True).distinct()
        elif game:
            profiles = profiles.filter(
                Q(service_area__icontains=game)
                | Q(user__received_orders__service__game_category__name__iexact=game)
            ).distinct()

        from orders.services import capacity_orders_for
        capacity_limit = current_capacity_limit(config_values=config_values)
        # Reuse the dispatch capacity predicate, including legacy IDs, double
        # providers and released shares, in one database round trip for the list.
        active_count = capacity_orders_for(
            account_id=OuterRef('account_id'), provider_id=OuterRef('user_id'),
        ).order_by().values(group=Value(1)).annotate(total=Count('pk', distinct=True)).values('total')
        profiles = profiles.annotate(
            active_order_count=Coalesce(Subquery(active_count, output_field=IntegerField()), 0),
            pass_priority=Case(
                When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.BLACK, then=Value(4)),
                When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.GOLD, then=Value(3)),
                When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.SILVER, then=Value(2)),
                When(pass_expires_at__gt=timezone.now(), pass_tier=EscortProfile.PassTier.BRONZE, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            ),
            review_count=Count('user__received_evaluations',
                               filter=Q(user__received_evaluations__voided_at__isnull=True), distinct=True),
            positive_review_count=Count(
                'user__received_evaluations',
                filter=Q(user__received_evaluations__score__gte=4, user__received_evaluations__voided_at__isnull=True),
                distinct=True,
            ),
        ).annotate(
            favorable_rate=Case(
                When(review_count=0, then=Value(0.0)),
                default=ExpressionWrapper(
                    Value(100.0) * F('positive_review_count') / F('review_count'),
                    output_field=FloatField(),
                ),
                output_field=FloatField(),
            )
        ).order_by('-pass_priority', '-favorable_rate', '-rating_avg', '-rating_count', '-completed_order_count', 'id')

        eligible_variants = []
        eligible_catalog = detail and not service and request.query_params.get('eligible_catalog') == '1'
        if eligible_catalog:
            from orders.purchase_benefits import account_service_q
            eligible_variants = list(ServiceItem.objects.filter(
                visible_service_q(), account_service_q(account),
            ).exclude(service_category__is_gift=True).select_related(
                'gameplay', 'game_category', 'service_category', 'required_level'))
        elif detail and service:
            if service.catalog_family and not (service.service_category and service.service_category.is_gift):
                from orders.purchase_benefits import account_service_q
                eligible_variants = list(ServiceItem.objects.filter(
                    visible_service_q(), account_service_q(account), catalog_family=service.catalog_family,
                    gameplay_id=service.gameplay_id, game_category_id=service.game_category_id,
                ).exclude(service_category__is_gift=True).select_related(
                    'gameplay', 'game_category', 'service_category', 'required_level'))
            else:
                eligible_variants = [service]
        from stores.context import current_store
        from stores.display import provider_display_name
        from .recruitment_eligibility import roster_recruitment_errors

        profiles = list(profiles)
        recruitment_errors = roster_recruitment_errors([p.account for p in profiles])
        store = current_store()
        store_prefix = getattr(store, 'provider_name_prefix', '') if store else ''
        data = []
        listed_profiles = []
        for p in profiles:
            # Historical shortcuts may show availability, but never grant a new service qualification.
            if shortcuts and service and (not p.can_take_service(service) or not service_skill(p,service)):
                continue
            recovery_offer = RecoveryOfferRead.from_roster(p) if read_recovery_offer else None
            acceptance_error = p.order_acceptance_error(service, provider_gender=gender,
                                                       deposit_required_override=cash_target,
                                                       recovery_offer_read=recovery_offer,
                                                       allow_refund_recovery=allow_refund_recovery,
                                                       roster_recruitment_error=recruitment_errors[p.account_id])
            if not acceptance_error and p.active_order_count >= capacity_limit:
                acceptance_error = '该陪玩当前接单已满，请稍后再约'
            if detail and not acceptance_error and p.status == EscortProfile.Status.OFFLINE:
                acceptance_error = '该陪玩暂不可接单，请稍后再约'
            can_order = not acceptance_error
            if shortcuts:
                can_order = can_order and p.status != EscortProfile.Status.OFFLINE
            if not directory and not can_order:
                continue
            identity = p.account or p.user
            qualified=qualification_rows(p)
            requirement=service_requirement(service) if service and not detail else None
            if requirement:qualified=[q for q in qualified if scope_matches(q,requirement)]
            qualified=[q for q in qualified if q.is_active]
            for key in ('provider_kind','platform','security_level'):
                if request.query_params.get(key):qualified=[q for q in qualified if getattr(q,key)==request.query_params[key]]
            if game_category_id:qualified=[q for q in qualified if q.game_category_id==int(game_category_id)]
            reference=qualified[0].price_per_hour if len(qualified)==1 and qualified[0].price_per_hour is not None else p.price_per_hour
            nickname = p.display_name or identity.nickname or identity.username
            item = {
                'id': p.account_id or p.user_id,
                'nickname': nickname,
                'display_name': provider_display_name(nickname),
                'store_prefix': store_prefix,
                'gender': p.gender,
                'recommendation_slot': p.recommendation_slot,
                'avatar': identity.avatar_url or '',
                'rank': p.rank_tier,
                'level_name': p.level.name if p.level_id and p.level.is_active else '',
                'rating': float(p.rating_avg),
                'ratingCount': p.rating_count,
                'favorableRate': round(float(p.favorable_rate or 0), 1),
                'orderCount': p.completed_order_count,
                'winRate': float(p.win_rate),
                'pricePerHour': reference or 0,
                'qualifications': [serialize_qualification(q) for q in qualified],
                'hasReferenceHourlyPrice': reference is not None,
                'bio': p.bio,
                'city': p.city,
                'status': p.status,
                'can_order': can_order,
                'is_verified': p.is_verified,
                'voice_card_url': build_media_url(request, p.voice_card),
                'game_category_ids': [c.id for c in p.game_categories.all()],
                'game_category_names': [c.name for c in p.game_categories.all() if c.is_active],
                'service_item_ids': [s.id for s in p.service_items.all()],
            }
            if detail:
                item['order_unavailable_reason'] = acceptance_error
                if service or eligible_catalog:
                    item['eligible_service_item_ids'] = [variant.pk for variant in eligible_variants
                        if p.status != EscortProfile.Status.OFFLINE
                        and p.active_order_count < capacity_limit
                        and not p.order_acceptance_error(variant, provider_gender=gender,
                                                         recovery_offer_read=recovery_offer,
                                                         allow_refund_recovery=allow_refund_recovery,
                                                         roster_recruitment_error=recruitment_errors[p.account_id])]
            data.append(item)
            listed_profiles.append(p)

        from .companion_picker import companion_service_amounts, order_service_companions
        from wallet.config_amounts import config_coin_units, project_config_amounts

        naming_map, tag_map = _provider_display_labels([p.account_id for p in listed_profiles])
        amounts = companion_service_amounts(listed_profiles, include_recent=picker)
        units = config_coin_units()
        for item in data:
            item['namings'] = naming_map.get(item['id'], [])
            item['display_tags'] = tag_map.get(item['id'], [])
            item['monthly_order_amount'] = amounts['monthly'].get(item['id'], 0)
            project_config_amounts(item, ('pricePerHour',), units)
            if units != LEGACY_COIN_UNITS:
                monthly = item['monthly_order_amount']
                if monthly is not None:
                    item['monthly_order_amount'] = convert_coin_units(monthly, LEGACY_COIN_UNITS, units)
                for qualification in item['qualifications']:
                    price = qualification['price_per_hour']
                    if price is not None:
                        qualification['price_per_hour'] = convert_coin_units(price, LEGACY_COIN_UNITS, units)

        if detail:
            if not data:
                return Response({'code': 404, 'msg': '陪玩资料暂不可查看，请返回列表重新选择'}, status=404)
            return Response({'code': 0, 'data': data[0]})
        if shortcuts:
            by_id = {row['id']: row for row in data}
            recent = [by_id[pk] for pk in recent_ids if pk in by_id]
            recommended = sorted((row for row in data if row['recommendation_slot']), key=lambda row: row['recommendation_slot'])[:4]
            return Response({'code': 0, 'data': {'recent': recent, 'recommended': recommended}})
        if picker:
            data = order_service_companions(data, listed_profiles, amounts['recent'])
        return Response({'code': 0, 'data': data})


class EscortProfileDetailView(EscortProfileListView):
    """Use the same public identity, visibility and current metrics as the roster."""


class UpdateEscortStatusView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return Response({'code': 403, 'msg': '仅陪玩可操作'})

        try:
            profile = request.account.escort_profile
        except EscortProfile.DoesNotExist:
            return Response({'code': 403, 'msg': '未创建大神资料'})

        status = request.data.get('status', '').upper()
        if status not in ('AVAILABLE', 'BUSY', 'OFFLINE'):
            return Response({'code': 400, 'msg': '状态非法'})

        profile.status = getattr(EscortProfile.Status, status)
        profile.save(update_fields=['status'])
        return Response({'code': 0, 'msg': '状态已更新'})


class ProviderStatsView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    INCOME_TREND_DAYS = 7

    def _income_trend(self, incomes, amount, today):
        """近 N 日陪玩收益趋势（INCOME+SUCCESS 按自然日聚合，缺失日补零）。"""
        start_date = today - timedelta(days=self.INCOME_TREND_DAYS - 1)
        buckets = {
            (start_date + timedelta(days=i)).isoformat(): 0
            for i in range(self.INCOME_TREND_DAYS)
        }
        rows = (incomes.filter(created_at__date__gte=start_date, created_at__date__lte=today)
                .annotate(day=TruncDate('created_at')).values('day').annotate(total=Sum(amount)))
        for row in rows:
            buckets[row['day'].isoformat()] = row['total'] or 0
        return [{'date': day, 'income': amount} for day, amount in buckets.items()]

    def _income_stats(self, request, today):
        from django.conf import settings

        unknown = {'total_income': None, 'income_trend': None}
        try:
            if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                wallet = read_addressed_wallet(account=request.account, user=request.legacy_user)
            else:
                wallet = get_wallet(account=request.account, user=request.legacy_user, create=False, bind_missing=False)
        except WalletAddressingError:
            return unknown
        units = wallet.coin_units_per_coin if wallet else LEGACY_COIN_UNITS
        incomes = Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.INCOME,
            status=Transaction.Status.SUCCESS) if wallet else Transaction.objects.none()
        amount = F('amount')
        if units != LEGACY_COIN_UNITS:
            amount = Case(When(coin_units_per_coin=LEGACY_COIN_UNITS,
                               then=F('amount') * (units // LEGACY_COIN_UNITS)),
                          default=F('amount'), output_field=BigIntegerField())
        elif incomes.exclude(coin_units_per_coin=LEGACY_COIN_UNITS).exists():
            return unknown
        return {
            'total_income': incomes.aggregate(total=Sum(amount))['total'] or 0,
            'income_trend': self._income_trend(incomes, amount, today),
            **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {}),
        }

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return Response({'code': 403, 'msg': '仅陪玩可查看'})
        return self._stats(request)

    @wallet_book_read
    def _stats(self, request):
        from orders.models import OrderParticipationSegment, OrderProvider
        from orders.services import active_orders_for
        account = request.account
        # A service can have two players or several successive participants.
        # A released pre-start assignment with no share is not a completed job.
        meaningful = Q(providers__released_at__isnull=True) | Q(providers__settlement_base__gt=0) | Q(providers__provider_income__gt=0)
        identity = (Q(provider_account=account)
                    | (Q(providers__provider_account=account) & meaningful)
                    | Q(original_attribution__segments__provider_account=account,
                        original_attribution__segments__started_at__isnull=False))
        if request.legacy_user:
            identity |= Q(provider_account__isnull=True, provider=request.legacy_user)
            identity |= Q(providers__provider_account__isnull=True, providers__provider=request.legacy_user) & meaningful
        orders = Order.objects.filter(identity, is_gift_snapshot=False).distinct()
        today_date = timezone.localdate()
        today_segments = OrderParticipationSegment.objects.filter(
            provider_account=account, accepted_at__date=today_date).values('attribution__order_id')
        today_legacy_shares = OrderProvider.objects.filter(provider_account=account,
            order__original_attribution__isnull=True, created_at__date=today_date).values('order_id')
        today = orders.filter(Q(pk__in=today_segments) | Q(pk__in=today_legacy_shares)
                              | Q(original_attribution__isnull=True, provider_account=account,
                                  created_at__date=today_date))
        if request.legacy_user:
            today = orders.filter(Q(pk__in=today_segments) | Q(pk__in=today_legacy_shares)
                | Q(original_attribution__isnull=True, provider_account=account, created_at__date=today_date)
                | Q(original_attribution__isnull=True, provider_account__isnull=True,
                    provider=request.legacy_user, created_at__date=today_date))

        profile = EscortProfile.objects.filter(account=account).first()

        from orders.main_order_waiver import verified_waiver_order_ids
        completed_orders = orders.filter(status=Order.Status.COMPLETED)
        waived = verified_waiver_order_ids(completed_orders.values('pk'))
        total_completed = completed_orders.exclude(pk__in=waived).count()
        total_cancelled = orders.filter(status=Order.Status.CANCELLED).count()
        finished = total_completed + total_cancelled
        completion_rate = round(total_completed / finished * 100) if finished else 0

        from orders.services import count_capacity_orders
        from orders.capacity import current_capacity_limit
        active_orders = count_capacity_orders(request.account)

        return Response({
            'code': 0,
            'data': {
                'today_orders': today.count(),
                'serving': active_orders_for(account, provider_id=getattr(request.legacy_user, 'pk', None))
                    .filter(status=Order.Status.IN_SERVICE, is_gift_snapshot=False).count(),
                'active_orders': active_orders,
                'max_concurrent_orders': current_capacity_limit(),
                'total_completed': total_completed,
                'pending': orders.filter(status=Order.Status.PENDING).count(),
                'rating_avg': float(profile.rating_avg) if profile else 0,
                'rating_count': profile.rating_count if profile else 0,
                **self._income_stats(request, today_date),
                'completion_rate': completion_rate,
                'escort_status': profile.status if profile else EscortProfile.Status.OFFLINE,
            }
        })


class ProviderPassView(APIView):
    """陪玩通行证：余额购买，决定公共单池的提前可见时间。

    档位价格与延迟已下沉到 ``SystemConfig``（``wallet.models`` 的
    ``get_pass_daily_price`` / ``get_pass_delay_seconds``），运营调价即时生效、
    无需发版；未配置时回落出厂默认值，与历史硬编码完全一致。
    """

    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = 'wallet_write'

    def _profile(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return None
        return EscortProfile.objects.filter(account=request.account).prefetch_related('qualifications__game_category').first()

    def _data(self, request, profile, *, wallet=None):
        from .pass_rules import pass_purchase_block_reason
        from .pass_points import available as points_payment_available
        if wallet is None:
            lookup = read_addressed_wallet if settings.WALLET_BOOK_WRITE_GATE_ENABLED else get_wallet
            wallet = lookup(account=request.account, user=request.legacy_user)
        units = wallet.coin_units_per_coin
        products = []
        for tier, label in EscortProfile.PassTier.choices:
            products.append({
                'tier': tier, 'name': label,
                'daily_price': convert_coin_units(get_pass_daily_price(tier), LEGACY_COIN_UNITS, units),
                'delay_seconds': get_pass_delay_seconds(tier),
            })
        owner = Q(account=request.account) | Q(account__isnull=True, provider_id=profile.user_id)
        history_qs = ProviderPassPurchase.objects.filter(owner).select_related('refund', 'point_redemption')
        # Keep every historical queued purchase reachable even when more than
        # twenty later purchases are present in the normal history page.
        recent = list(history_qs[:20])
        known = {item.pk for item in recent}
        pending = list(history_qs.filter(starts_at__gt=timezone.now(), refund__isnull=True))
        history = recent + [item for item in pending if item.pk not in known]
        now = timezone.now()
        from .pass_license import status as pass_license_status
        license_status = pass_license_status()
        return {
            'balance': wallet.balance,
            **({'coin_units_per_coin': units} if units != LEGACY_COIN_UNITS else {}),
            'license_status': license_status,
            'license_purchase_allowed': license_status == 'ALLOW',
            'points_payment_available': points_payment_available(),
            'active_tier': profile.active_pass_tier,
            'active_tier_display': dict(EscortProfile.PassTier.choices).get(
                profile.active_pass_tier, '无通行证',
            ),
            'expires_at': profile.pass_expires_at,
            'current_delay_seconds': profile.order_visibility_delay_seconds,
            'no_pass_delay_seconds': get_pass_delay_seconds(''),
            'purchase_block_reason': ('本店已暂停销售通行证' if license_status == 'DISABLED'
                else '门店授权状态暂时无法核验，请稍后重试' if license_status == 'UNKNOWN'
                else '门店授权暂不允许购买通行证，请联系平台' if license_status != 'ALLOW'
                else pass_purchase_block_reason(profile)),
            'products': products,
            'history': [{
                'id': item.id, 'tier': item.tier,
                'tier_display': item.get_tier_display(), 'days': item.days,
                'paid_amount': convert_coin_units(item.paid_amount, LEGACY_COIN_UNITS, units), 'starts_at': item.starts_at,
                'point_discount_amount': convert_coin_units(item.point_discount_amount, LEGACY_COIN_UNITS, units),
                'points_hundredths': item.point_redemption.points_hundredths if hasattr(item, 'point_redemption') else 0,
                'points_returned': item.refund.points_returned if hasattr(item, 'refund') else 0,
                'expires_at': item.expires_at, 'created_at': item.created_at,
                'refunded': hasattr(item, 'refund'),
                'refundable': not hasattr(item, 'refund') and item.starts_at > now,
            } for item in history],
        }

    @wallet_book_read
    def get(self, request):
        profile = self._profile(request)
        if profile is None:
            return Response({'code': 403, 'msg': '仅陪玩可购买通行证'})
        return Response({'code': 0, 'data': self._data(request, profile)})

    @recover_fund_result('provider.pass')
    def post(self, request):
        profile = self._profile(request)
        if profile is None:
            return Response({'code': 403, 'msg': '仅陪玩可购买通行证'})
        # 装饰器已先核对持久资金回执；这里只守卫真正的新购买。
        from .closure_purchase import provider_pass_closure_refusal
        denied = provider_pass_closure_refusal()
        if denied is not None:
            return denied
        points_requested = 'points_quote_token' in request.data
        points_token = request.data.get('points_quote_token')
        if points_requested:
            from .pass_points import available
            if not available():
                return Response({'code': 400, 'msg': '通行证积分抵扣暂未开放'}, status=400)
            if not isinstance(points_token, str) or not points_token:
                return Response({'code': 400, 'msg': '积分报价无效，请重新核对'}, status=400)
        tier = str(request.data.get('tier') or '').upper()
        if tier not in dict(EscortProfile.PassTier.choices):
            return Response({'code': 400, 'msg': '请选择有效通行证'})
        try:
            from rest_framework import serializers
            days = serializers.IntegerField(min_value=1, max_value=1).run_validation(request.data.get('days', 1))
        except serializers.ValidationError:
            return Response({'code': 400, 'msg': '购买天数非法'})
        if days != 1:
            return Response({'code': 400, 'msg': '通行证按日采购，每次有效期 1 天'})
        try:
            requested_units = submitted_coin_units(request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)

        with transaction.atomic():
            admit_wallet_write()
            from .pass_license import status as pass_license_status, refusal
            denied = refusal(pass_license_status())
            if denied is not None:
                return denied
            if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
                from club_accounts.provider_lifecycle import ProviderLifecycleError, lock_active_provider_operation
                try:
                    active = lock_active_provider_operation(request.account)
                except ProviderLifecycleError:
                    return Response({'code': 503, 'msg': '陪玩账号状态暂不可核验，请联系客服'}, status=503)
                if not active:
                    return Response({'code': 409, 'msg': '陪玩账号状态已变化，请重新登录'}, status=409)
            from .pass_rules import lock_pass_config, pass_purchase_block_reason
            lock_pass_config()
            # Serialize the final sale decision with the store's switch.
            denied = refusal(pass_license_status(lock=True))
            if denied is not None:
                return denied
            daily_price = get_pass_daily_price(tier, lock=True)
            if daily_price < 1 or daily_price > 2147483647:
                return Response({'code': 400, 'msg': '通行证价格配置异常，请联系客服'})
            if ('expected_daily_price' in request.data and request.data['expected_daily_price']
                    != convert_coin_units(daily_price, LEGACY_COIN_UNITS, requested_units)):
                return Response({'code': 400, 'msg': '通行证价格已更新，请刷新后确认购买'})
            original_amount = daily_price * days
            paid_amount = original_amount
            locked_profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            replayed, reason = peek_fund_write(account=request.account, request_id=request.data.get('client_request_id'))
            if replayed:
                return Response({'code': 409, 'msg': reason})
            # 等待价格/档案锁期间可能开始闭店；持久回执之后再次守住新写。
            denied = provider_pass_closure_refusal()
            if denied is not None:
                return denied
            reason = pass_purchase_block_reason(locked_profile)
            if reason:
                return Response({'code': 400, 'msg': reason})
            wallet = get_wallet(
                account=request.account, user=request.legacy_user, for_update=True,
            )
            if not wallet.is_active:
                return Response({'code': 403, 'msg': '钱包不可用'})
            units = wallet.coin_units_per_coin
            if (requested_units != units
                    and ('expected_daily_price' in request.data or 'coin_units_per_coin' in request.data)):
                return Response({'code': 409, 'errorCode': 'WALLET_UNIT_CHANGED',
                                 'msg': '钱包记账单位已变化，请刷新后重新确认'}, status=409)
            point_terms = None
            point_profile = None
            if points_token is not None:
                from club_accounts.provider_lifecycle import lock_provider_accounts_for_read
                from engagement.services import locked_profile as locked_points_profile
                from .pass_points import lock_and_verify
                locked_account = lock_provider_accounts_for_read([request.account.pk]).get(request.account.pk)
                if (not locked_account or not locked_account.is_active or not locked_account.can_login
                        or locked_account.business_cycle != request.account.business_cycle):
                    from rest_framework.exceptions import ValidationError
                    raise ValidationError('陪玩账号状态已变化，请重新登录')
                point_profile = locked_points_profile(locked_account)
                point_terms = lock_and_verify(locked_account, tier, daily_price, points_token, point_profile)
                paid_amount = point_terms['calculation']['payable_units']
            wallet_amount = convert_coin_units(paid_amount, LEGACY_COIN_UNITS, units)
            if wallet.balance < wallet_amount:
                if points_token is not None:
                    transaction.set_rollback(True)
                return Response({'code': 400, 'msg': f'{current_currency_name()}余额不足，请联系客服核对'})
            platform_wallet = get_platform_wallet(for_update=True)
            if (platform_wallet.coin_units_per_coin != units
                    or (units != LEGACY_COIN_UNITS and not platform_wallet.is_active)):
                if points_token is not None:
                    transaction.set_rollback(True)
                return Response({'code': 409, 'msg': '陪玩和门店钱包单位待核对'}, status=409)
            if platform_wallet.balance + wallet_amount > coin_amount_limit(units):
                if points_token is not None:
                    transaction.set_rollback(True)
                return Response({'code': 400, 'msg': '平台入账金额超过系统范围，请联系客服'})
            from stores.certificate_admission import enabled as certificate_enforcement_enabled
            if certificate_enforcement_enabled():
                denied = refusal(pass_license_status(lock=True))
                if denied is not None:
                    transaction.set_rollback(True)
                    return denied
            allowed, reason = claim_fund_write(
                account=request.account, request_id=request.data.get('client_request_id'),
                scope='provider.pass', fingerprint=f'{tier}:{days}:{paid_amount}',
            )
            if not allowed:
                if points_token is not None:
                    transaction.set_rollback(True)
                return Response({'code': 409, 'msg': reason})
            starts_at = timezone.now()
            expires_at = starts_at + timedelta(days=days)
            before = wallet.balance
            wallet.balance -= wallet_amount
            wallet.save(update_fields=['balance'])
            tx = Transaction.objects.create(
                wallet=wallet, amount=-wallet_amount, coin_units_per_coin=units,
                tx_type=Transaction.TxType.PASS_PURCHASE,
                balance_before=before, balance_after=wallet.balance,
                remark=f'{dict(EscortProfile.PassTier.choices)[tier]} {days}天',
            )
            purchase = ProviderPassPurchase.objects.create(
                provider=request.legacy_user,
                account=request.account,
                business_cycle=request.account.business_cycle,
                tier=tier,
                days=days,
                daily_price=daily_price, original_amount=original_amount,
                discount_amount=0, point_discount_amount=original_amount - paid_amount,
                paid_amount=paid_amount, starts_at=starts_at,
                expires_at=expires_at, transaction=tx,
            )
            if point_terms and point_terms['calculation']['points_hundredths']:
                from engagement.services import change_points
                from .models import ProviderPassPointRedemption
                calculation, rules = point_terms['calculation'], point_terms['rules']
                ledger = change_points(point_profile, -calculation['points_hundredths'],
                    f'pass:{purchase.pk}:points', 'PASS_POINTS', f'通行证购买 #{purchase.pk} 积分抵扣')
                ProviderPassPointRedemption.objects.create(purchase=purchase, ledger=ledger,
                    points_hundredths=calculation['points_hundredths'], discount_units=calculation['discount_units'],
                    group_points_hundredths=rules['group_point_hundredths'], group_coin_units=rules['group_coin_units'],
                    max_ratio_basis_points=rules['max_ratio_basis_points'], config_version=rules['version'],
                    groups=calculation['selected_groups'])
            platform_before = platform_wallet.balance
            platform_wallet.balance += wallet_amount
            platform_wallet.save(update_fields=['balance'])
            Transaction.objects.create(
                wallet=platform_wallet, amount=wallet_amount, coin_units_per_coin=units,
                tx_type=Transaction.TxType.PASS_INCOME,
                balance_before=platform_before, balance_after=platform_wallet.balance,
                external_tx_id=tx.tx_no, remark=f'通行证购买 #{purchase.pk}：{tx.remark}',
            )
            locked_profile.pass_tier = tier
            locked_profile.pass_expires_at = expires_at
            locked_profile.save(update_fields=['pass_tier', 'pass_expires_at'])
            result = fund_success(request, 'provider.pass', msg='通行证购买成功',
                                  data=self._data(request, locked_profile, wallet=wallet))
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda: notify_wallet_update(wallet))

        return result


class EscortScheduleView(APIView):
    """陪玩每周循环档期：GET 读取已设时段，PUT 整表覆盖。

    PUT 接收 slots 列表，每项 {weekday, start_minute, end_minute}，
    结束分钟小于开始分钟表示次日；在事务内锁定本人档案并整表替换。
    """

    permission_classes = [IsClubAccountAuthenticated]

    def _serialize(self, account):
        user_id = EscortProfile.objects.filter(account=account).values_list('user_id', flat=True).first()
        owned = Q(account=account)
        if user_id:
            owned |= Q(account__isnull=True, provider_id=user_id)
        return [
            {
                'weekday': s.weekday,
                'start_minute': s.start_minute,
                'end_minute': s.end_minute,
            }
            for s in EscortSchedule.objects.filter(owned).order_by('weekday', 'start_minute', 'end_minute', 'pk')
        ]

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return Response({'code': 403, 'msg': '仅陪玩可查看档期'})
        return Response({'code': 0, 'data': self._serialize(request.account)})

    def put(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return Response({'code': 403, 'msg': '仅陪玩可设置档期'})

        slots = request.data.get('slots')
        if not isinstance(slots, list):
            return Response({'code': 400, 'msg': '档期数据格式非法'})

        def integer(value):
            if type(value) is int:
                return value
            if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 4:
                return int(value.strip())
            raise ValueError('invalid integer')

        cleaned = set()
        for slot in slots:
            try:
                weekday = integer(slot['weekday'])
                start_minute = integer(slot['start_minute'])
                end_minute = integer(slot['end_minute'])
            except (KeyError, TypeError, ValueError):
                return Response({'code': 400, 'msg': '档期数据格式非法'})
            if weekday < 0 or weekday > 6:
                return Response({'code': 400, 'msg': '星期取值非法'})
            if not 0 <= start_minute < 1440 or not 0 <= end_minute <= 1440 or start_minute == end_minute:
                return Response({'code': 400, 'msg': '开始或结束时间无效，请选择不同的起止时间'})
            cleaned.add((weekday, start_minute, end_minute))

        with transaction.atomic():
            profile = EscortProfile.objects.select_for_update().filter(account=request.account).first()
            if not profile:
                return Response({'code': 403, 'msg': '未创建陪玩资料'})
            owned = Q(account=request.account) | Q(account__isnull=True, provider_id=profile.user_id)
            EscortSchedule.objects.filter(owned).delete()
            EscortSchedule.objects.bulk_create([
                EscortSchedule(
                    provider_id=profile.user_id,
                    account=request.account,
                    weekday=weekday,
                    start_minute=start_minute,
                    end_minute=end_minute,
                )
                for weekday, start_minute, end_minute in sorted(cleaned)
            ])
            saved = self._serialize(request.account)

        return Response({
            'code': 0,
            'msg': '档期已保存',
            'data': saved,
        })


class EscortMeView(APIView):
    """陪玩本人资料：GET 读取，PATCH 更新可自助维护字段。

    可编辑：display_name/bio/city/service_area/gender。
    受保护（仅展示）：price_per_hour/level/rating/抽成/认证/押金等由后台维护。
    """
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    GENDER_VALUES = {choice.value for choice in EscortProfile.Gender}

    def _get_profile(self, request):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return None
        return EscortProfile.objects.filter(account=request.account).prefetch_related('qualifications__game_category').first()

    def _file_url(self, field, request=None):
        return build_media_url(request, field)

    def _serialize(self, profile, request=None):
        from .qualifications import qualification_rows, serialize_qualification, notification_options, project_profile_prices
        from engagement.models import MemberTag
        from wallet.config_amounts import config_coin_units
        tags = MemberTag.objects.filter(account=profile.account, is_active=True, reviewed_at__isnull=False, suspended_at__isnull=True).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())).order_by('-id')[:3]
        from identifiers.services import get_entity_number
        units = config_coin_units()
        data = {
            'entity_no': get_entity_number(profile.account),
            'display_tags': [{'id': tag.pk, 'title': tag.title, 'highlighted': tag.highlighted, 'expires_at': tag.expires_at} for tag in tags],
            'dispatch_notification_options':notification_options(profile),
            'dispatch_notification_preferences':profile.dispatch_notification_preferences,
            'qualifications':[serialize_qualification(q) for q in qualification_rows(profile)],
            'active_pass_tier':profile.active_pass_tier,
            'display_name': profile.display_name,
            'isWechatBound': bool(profile.account.is_openid_bound and (profile.account.openid or profile.account.wechat_identities.exists())),
            'isWechatH5Bound': bool(profile.account.is_openid_bound and profile.account.wechat_identities.filter(
                channel='OFFICIAL_H5', appid=settings.WECHAT_H5_APPID).exists()),
            'wechatAvatarReady': bool(profile.wechat_avatar_legacy_exempt or profile.wechat_avatar_verified_at),
            'wechatAvatarLegacyExempt': profile.wechat_avatar_legacy_exempt,
            'avatarSource': profile.avatar_source,
            'isPhoneVerified': profile.account.is_phone_verified,
            'gender': profile.gender,
            'bio': profile.bio,
            'city': profile.city,
            'service_area': profile.service_area,
            'price_per_hour': (profile.price_per_hour or 0) if units == LEGACY_COIN_UNITS else profile.price_per_hour,
            'rank_tier': profile.rank_tier,
            'status': profile.status,
            'is_verified': profile.is_verified,
            'rating_avg': float(profile.rating_avg),
            'rating_count': profile.rating_count,
            'completed_order_count': profile.completed_order_count,
            'avatar_url': self._file_url(profile.avatar, request) or bounded_public_image_url(profile.account.avatar_url or ''),
            'intro_video_url': self._file_url(profile.intro_video, request),
            'voice_card_url': self._file_url(profile.voice_card, request),
            'cheat_proof_url': self._file_url(profile.cheat_proof, request),
            'game_category_ids': list(profile.game_categories.values_list('id', flat=True)),
            'service_item_ids': list(profile.service_items.values_list('id', flat=True)),
        }
        return project_profile_prices(data, units)

    @wallet_book_read
    def get(self, request):
        profile = self._get_profile(request)
        if profile is None:
            return Response({'code': 403, 'msg': '当前账号未创建大神资料'})
        return Response({'code': 0, 'data': self._serialize(profile, request)})

    def patch(self, request):
        profile = self._get_profile(request)
        if profile is None:
            return Response({'code': 403, 'msg': '当前账号未创建大神资料'})

        if 'qualifications' in request.data:
            return Response({'code':403,'msg':'接单资格只能由管理后台配置'},status=403)
        # 可编辑文本字段及最大长度
        editable = {
            'display_name': 50,
            'bio': 500,
            'city': 50,
            'service_area': 255,
        }
        changes = {}
        if 'dispatch_notification_preferences' in request.data:
            from .qualifications import notification_options
            raw=request.data['dispatch_notification_preferences']
            allowed={row['key']:row['eligible'] for row in notification_options(profile)}
            if not isinstance(raw,dict) or any(k not in allowed or type(v) is not bool for k,v in raw.items()):
                return Response({'code':400,'msg':'派单通知设置无效'},status=400)
            if any(value and not allowed[key] for key,value in raw.items()):
                return Response({'code':400,'msg':'只能开启已认证的护航类型通知'},status=400)
            changes['dispatch_notification_preferences']=raw
        for field, max_len in editable.items():
            if field not in request.data:
                continue
            value = request.data.get(field)
            if not isinstance(value, str):
                return Response({'code': 400, 'msg': f'{field} 必须为文本'})
            value = value.strip()
            if len(value) > max_len:
                return Response({'code': 400, 'msg': f'{field} 长度不能超过 {max_len}'})
            if field == 'display_name' and not value:
                return Response({'code': 400, 'msg': '昵称不能为空'})
            changes[field] = value

        if 'gender' in request.data:
            gender = request.data.get('gender')
            if not isinstance(gender, str) or gender.strip().upper() not in self.GENDER_VALUES:
                return Response({'code': 400, 'msg': '性别取值非法'})
            changes['gender'] = gender.strip().upper()

        try:
            remove_voice = serializers.BooleanField().run_validation(request.data.get('remove_voice_card', False))
        except serializers.ValidationError:
            return Response({'code': 400, 'msg': '移除语音卡参数无效'})
        if remove_voice:
            if 'voice_card' in request.FILES:
                return Response({'code': 400, 'msg': '更换和移除语音卡不能同时操作'})
            changes['voice_card'] = None

        upload_rules = {
            'avatar': (5 * 1024 * 1024, '头像不能超过 5MB'),
            'intro_video': (50 * 1024 * 1024, '介绍视频不能超过 50MB'),
            'voice_card': (10 * 1024 * 1024, '语音卡不能超过 10MB'),
            'cheat_proof': (10 * 1024 * 1024, '查外挂凭证不能超过 10MB'),
        }
        for field, (max_size, error_message) in upload_rules.items():
            upload = request.FILES.get(field)
            if upload is None:
                continue
            if upload.size > max_size:
                return Response({'code': 400, 'msg': error_message})
            try:
                if field == 'avatar':
                    _validate_avatar(upload)
                else:
                    validator = serializers.ImageField() if field == 'cheat_proof' else serializers.FileField()
                    validator.run_validation(upload)
                EscortProfile._meta.get_field(field).run_validators(upload)
            except (ValueError, serializers.ValidationError, DjangoValidationError):
                return Response({'code': 400, 'msg': (
                    '语音卡请使用 MP3、M4A、WAV、AAC 或 OGG 文件' if field == 'voice_card'
                    else '请上传有效的图片或文件'
                )})
            changes[field] = upload

        # 可接服务项：陪玩自助勾选。传入服务项 ID 列表后覆盖设置，
        # 并同步把这些服务项所属游戏并入 game_categories（勾服务项即隐含可接该游戏）。
        item_ids = None
        if 'service_items' in request.data:
            raw = request.data.get('service_items')
            if isinstance(raw, str):
                # multipart/表单可能以逗号分隔字符串传入
                raw = [seg for seg in raw.split(',') if seg.strip()]
            if not isinstance(raw, (list, tuple)) or any(
                not isinstance(v, (int, str)) or isinstance(v, bool)
                or not str(v).strip().isascii() or not str(v).strip().isdigit()
                or len(str(v).strip()) > 19 or int(v) <= 0 or int(v) > 9223372036854775807
                for v in raw
            ):
                return Response({'code': 400, 'msg': '请选择有效的服务项目'})
            item_ids = {int(v) for v in raw}

        # 全部校验通过后一次写入；头像同步账号，保证老板端立即显示最新头像。
        with transaction.atomic():
            # Checkout and transfer lock service before provider; keep skill
            # changes in that order so personal commission snapshots can
            # safely hold the provider lock while checking authorization.
            items = (list(ServiceItem.objects.select_for_update().filter(
                skill_service_q(), id__in=item_ids).order_by('id')) if item_ids is not None else None)
            if 'avatar' in changes:
                account = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
                if (account.account_type != ClubAccount.AccountType.PROVIDER or not account.is_active
                        or not account.can_login or account.business_cycle != request.account.business_cycle):
                    return Response({'code': 409, 'msg': '账号状态已变化，请重新登录后修改头像'}, status=409)
            profile = EscortProfile.objects.select_for_update().get(pk=profile.pk)
            if 'avatar' in changes and profile.account_id != request.account.pk:
                return Response({'code': 409, 'msg': '陪玩资料已变化，请刷新后重试'}, status=409)
            display_name_result = None
            if ('display_name' in changes
                    and changes['display_name'] != profile.display_name):
                from common.compliance import check_content
                display_name_result = check_content('PROVIDER_DISPLAY_NAME', changes['display_name'])
            if item_ids is not None:
                previous=set(profile.service_items.values_list('pk',flat=True))
                if any(item.pk not in previous and not profile.can_take_service(item) for item in items):
                    return Response({'code':400,'msg':'所选服务超出当前接单资格，请联系运营认证'})
                if len(items) != len(item_ids):
                    return Response({'code': 400, 'msg': '部分服务已下架或不存在，请刷新后重选'})
            if 'avatar' in changes:
                changes['avatar_source'] = 'UPLOAD'
            for field, value in changes.items():
                if field=='dispatch_notification_preferences':value=dict(profile.dispatch_notification_preferences,**value)
                setattr(profile, field, value)
            if changes:
                profile.save(update_fields=list(changes))
            if display_name_result is not None:
                from common.compliance import record_content_receipt
                record_content_receipt(
                    'escort_profile', profile.pk, 'PROVIDER_DISPLAY_NAME', display_name_result,
                    actor_account=request.account,
                )
            if 'avatar' in changes:
                avatar_url = build_media_url(request, profile.avatar)
                ClubAccount.objects.filter(pk=profile.account_id).update(avatar_url=avatar_url)
                if profile.user_id:
                    User.objects.filter(pk=profile.user_id).update(avatar_url=avatar_url)
            if item_ids is not None:
                profile.service_items.set(items)
                profile.game_categories.set({item.game_category_id for item in items if item.game_category_id}|set(profile.qualifications.values_list('game_category_id',flat=True)))

            return Response({'code': 0, 'msg': '已更新', 'data': self._serialize(profile, request)})

    # Taro.uploadFile 使用 POST 上传 multipart；与 PATCH 共用同一更新逻辑。
    post = patch


class EscortSkillOptionsView(APIView):
    """陪玩「我的技能」可选项树：按游戏分组返回其下启用的服务项，供陪玩勾选可接项目。"""
    permission_classes = [IsClubAccountAuthenticated]

    @wallet_book_read
    def get(self, request):
        from wallet.config_amounts import config_coin_units, project_config_amounts

        units = config_coin_units()
        items = (
            ServiceItem.objects.filter(skill_service_q())
            .select_related('game_category', 'required_level')
            .order_by('game_category__sort_order', 'game_category_id', 'sort_order', 'id')
        )
        profile=EscortProfile.objects.filter(account=request.account).prefetch_related('qualifications__game_category').first()
        from .qualifications import public_requirement
        groups = {}
        order = []
        for item in items:
            game = item.game_category
            if game.id not in groups:
                groups[game.id] = {
                    'game_category_id': game.id,
                    'game_category_name': game.name,
                    'items': [],
                }
                order.append(game.id)
            groups[game.id]['items'].append(project_config_amounts({
                'id': item.id,
                'name': item.name,
                'price': item.price,
                'price_unit': item.price_unit,
                'provider_requirement':public_requirement(item),
                'qualified':bool(profile and profile.can_take_service(item)),
                'required_level_name': item.required_level.name if item.required_level_id else '',
                'platform': item.platform,
                'platform_name': item.get_platform_display() if item.platform else '',
                'security_level': item.security_level,
                'security_level_name': item.get_security_level_display() if item.security_level else '',
            }, ('price',), units))
        return Response({'code': 0, 'data': [groups[gid] for gid in order]})


class CustomerAchievementView(APIView):
    """老板成就馆与会员标签共享本店已确认服务实销口径。"""
    permission_classes = [IsClubAccountAuthenticated]

    @wallet_book_read
    def get(self, request):
        from engagement.achievement_metrics import confirmed_service_metrics
        from engagement.models import EarnedAchievement
        from wallet.config_amounts import config_coin_units, project_config_amounts

        units = config_coin_units()
        agg = confirmed_service_metrics(request.account)
        earned = set(EarnedAchievement.objects.filter(account=request.account,
            business_cycle=request.account.business_cycle).values_list('achievement_id', flat=True))
        metrics = {
            Achievement.Metric.ORDERS: agg['count'],
            Achievement.Metric.AMOUNT: agg['amount'],
        }

        data = []
        for item in Achievement.objects.filter(Q(is_active=True) | Q(pk__in=earned)):
            current = metrics.get(item.metric, 0)
            row = {
                'code': item.code,
                'title': item.title,
                'desc': item.desc,
                'icon': item.icon,
                'metric': item.metric,
                'unlocked': item.pk in earned,
                'current': current,
                'target': item.target,
            }
            if item.metric == Achievement.Metric.AMOUNT:
                project_config_amounts(row, ('current', 'target'), units)
            data.append(row)

        return Response({'code': 0, 'data': data})


# 每月签到奖励档位（浪花内部账务单位）：按本月累计签到次数取档，超出则循环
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
            checkin_day=seq_in_month, is_active=True,
        ).first()
    if gift is not None:
        return gift, gift.reward_amount
    index = (seq_in_month - 1) % len(MONTHLY_CHECKIN_REWARDS)
    return None, MONTHLY_CHECKIN_REWARDS[index]


def checkin_gift_payload(seq_in_month, gift=None):
    """统一的礼物展示结构，保证 GET / POST 两端字段与默认值完全一致。"""
    return {
        'name': gift.name if gift else f'第{seq_in_month}天签到礼物',
        'description': gift.description if gift else '',
        'icon': gift.icon if gift else '🎁',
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
    if amount > 0 and (not wallet.is_active
            or max(wallet.balance, wallet.total_gift) + amount > coin_amount_limit(wallet.coin_units_per_coin)):
        raise serializers.ValidationError('签到奖励暂无法入账，请联系门店核对钱包')
    record = CheckinRecord.objects.create(
        user=legacy_user,
        account=account,
        checkin_date=target_date,
        seq_in_month=seq_in_month,
        reward_amount=reward_amount,
        gift_name=payload['name'],
        gift_icon=payload['icon'],
        is_makeup=is_makeup,
    )

    if amount > 0:
        balance_before = wallet.balance
        wallet.balance += amount
        wallet.total_gift += amount
        wallet.save(update_fields=['balance', 'total_gift'])
        reward_tx = Transaction.objects.create(
            wallet=wallet,
            amount=amount,
            coin_units_per_coin=wallet.coin_units_per_coin,
            tx_type=Transaction.TxType.REWARD,
            balance_before=balance_before,
            balance_after=wallet.balance,
            remark=f'月度签到礼物：{payload["name"]}',
        )
        from engagement.models import PointFundingLot
        from engagement.services import record_wallet_adjustment
        record_wallet_adjustment(wallet=wallet, tx=reward_tx, kind=PointFundingLot.Kind.GIFT)
        record.reward_transaction = reward_tx
        record.save(update_fields=['reward_transaction'])
        from wallet.notifier import notify_wallet_update
        transaction.on_commit(lambda: notify_wallet_update(wallet))
        log_money_event(
            'checkin.reward',
            account_id=account.pk,
            user_id=getattr(legacy_user, 'pk', None),
            tx_type=Transaction.TxType.REWARD,
            amount=amount,
            coin_units_per_coin=wallet.coin_units_per_coin,
            balance_before=balance_before,
            balance_after=wallet.balance,
            reason=f'seq={seq_in_month};makeup={is_makeup}',
        )
    return gift, amount, record


class CheckinSpendReview(APIException):
    status_code = 503
    default_code = 'CHECKIN_SPEND_REVIEW'
    default_detail = '当日实付或退款流水待核对，请稍后刷新签到日历'


def _checkin_refund_credit(credit, wallet, order_id, seen, *, addon=False):
    order_ids = (None, order_id) if addon else (order_id,)
    if (credit.pk in seen or credit.wallet_id != wallet.pk or credit.order_id not in order_ids
            or credit.tx_type != Transaction.TxType.REFUND or credit.status != Transaction.Status.SUCCESS
            or credit.amount <= 0 or credit.balance_after != credit.balance_before + credit.amount
            or credit.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or credit.reversals.filter(status=Transaction.Status.SUCCESS).exists()):
        raise CheckinSpendReview()
    seen.add(credit.pk)
    return convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)


def _checkin_main_refunds(refunds, wallet, seen):
    total = 0
    for refund in refunds.select_related('customer_transaction', 'points_refund__coin_transaction', 'points_refund__redemption',
                                         'negotiation_execution__customer_transaction', 'negotiation_execution__proposal__case'):
        credit = refund.customer_transaction
        negotiated = getattr(refund, 'negotiation_execution', None)
        if negotiated is not None:
            if (negotiated.proposal.case.order_id != refund.order_id or not negotiated.customer_transaction_id
                    or (credit is not None and credit.pk != negotiated.customer_transaction_id)):
                raise CheckinSpendReview()
            credit = negotiated.customer_transaction
        points_return = getattr(refund, 'points_refund', None)
        if points_return is not None:
            if (points_return.redemption.order_id != refund.order_id
                    or bool(points_return.coin_units) != bool(points_return.coin_transaction_id)
                    or (credit is not None and credit.pk != points_return.coin_transaction_id)):
                raise CheckinSpendReview()
            credit = points_return.coin_transaction
            if credit is None:
                continue
        if credit is None:
            total += convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        else:
            returned = _checkin_refund_credit(credit, wallet, refund.order_id, seen)
            if points_return is not None and returned != convert_coin_units(
                    points_return.coin_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
                raise CheckinSpendReview()
            total += returned
    return total


def _daily_paid_amount(account, target_date, *, wallet):
    """按实际付款日统计服务、礼物和加购的店币实付净额。"""
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(target_date, time.min), tz)
    end = start + timedelta(days=1)
    from orders.models import OrderAddonPayment, OrderAddonRefund, OrderRefund

    payments = Transaction.objects.filter(
        wallet_id=wallet.pk,
        order__customer_account=account,
        order__business_cycle=account.business_cycle,
        status=Transaction.Status.SUCCESS,
        amount__lt=0,
        reversal_of__isnull=True,
        reversals__isnull=True,
        created_at__gte=start,
        created_at__lt=end,
    ).exclude(
        pk__in=Subquery(OrderAddonPayment.objects.values('buyer_transaction_id')),
    ).filter(
        Q(tx_type=Transaction.TxType.PAY, order__is_gift_snapshot=False)
        | Q(tx_type=Transaction.TxType.GIFT, order__is_gift_snapshot=True)
    )
    order_paid = -sum(convert_coin_units(row['total'], row['coin_units_per_coin'], COIN_HUNDREDTHS)
                      for row in payments.order_by().values('coin_units_per_coin').annotate(total=Sum('amount')))
    seen_refunds = set()
    order_refunded = _checkin_main_refunds(OrderRefund.objects.filter(
        order_id__in=Subquery(payments.values('order_id'))), wallet, seen_refunds)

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
    addon_paid = -sum(convert_coin_units(row['total'], row['buyer_transaction__coin_units_per_coin'], COIN_HUNDREDTHS)
                      for row in addons.order_by().values('buyer_transaction__coin_units_per_coin')
                      .annotate(total=Sum('buyer_transaction__amount')))
    addon_refunds = OrderAddonRefund.objects.filter(
        payment_id__in=Subquery(addons.values('pk')),
    ).select_related('buyer_transaction', 'payment__intent')
    addon_refunded = 0
    for refund in addon_refunds:
        if refund.order_id != refund.payment.intent.order_id or not refund.matches_buyer_credit_amount():
            raise CheckinSpendReview()
        addon_refunded += _checkin_refund_credit(refund.buyer_transaction, wallet, refund.order_id, seen_refunds, addon=True)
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
        progress.save(update_fields=['makeup_cards', 'card_grant_days', 'updated_at'])
        from users.notifier import notify_checkin_progress_after_commit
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
    throttle_scope = 'checkin'

    def _month_records(self, account, today):
        return CheckinRecord.objects.filter(
            account=account,
            checkin_date__year=today.year,
            checkin_date__month=today.month,
        )

    def get(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return Response({'code': 403, 'msg': '仅老板可签到'})
        try:
            return self._update_calendar(request)
        except WalletBookWritePaused:
            from stores.license_benefits import check_new_benefits
            checkin_license, _ = check_new_benefits('CHECKIN')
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
        if (current.business_cycle != request.account.business_cycle or not current.license_membership_active):
            if allow_writes:
                transaction.set_rollback(True)
            return Response({'code': 409, 'msg': '账号状态已变化，请重新登录后查看签到'}, status=409)
        today = timezone.localdate()
        progress_key = {'account': request.account, 'year': today.year, 'month': today.month}
        if allow_writes:
            progress, created = CheckinMonthProgress.objects.select_for_update().get_or_create(
                **progress_key, defaults={'user': request.legacy_user},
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
            from stores.license_benefits import check_new_benefits
            checkin_license, _ = check_new_benefits('CHECKIN')
        checkin_allowed = checkin_license == 'ALLOW'
        if allow_writes:
            granted = _sync_makeup_card(progress, rule, today_spend, today, units=units, license_allows_grant=checkin_allowed)
            if created and not granted:
                from users.notifier import notify_checkin_progress_after_commit
                notify_checkin_progress_after_commit(progress.year, progress.month)

        gifts = {gift.checkin_day: gift for gift in CheckinGift.objects.filter(is_active=True)}
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        rewards = []
        for day in range(1, days_in_month + 1):
            # 与 POST 走同一个 resolve_checkin_reward，日历展示的金额
            # 就是签下去真正会到账的金额。
            gift, amount = resolve_checkin_reward(day, gifts)
            rewards.append({
                'seq': day,
                'amount': convert_coin_units(amount, LEGACY_COIN_UNITS, units),
                **checkin_gift_payload(day, gift),
            })
        next_seq = checked_count if today_checked else checked_count + 1
        next_gift, next_reward = resolve_checkin_reward(next_seq, gifts)

        return Response({
            'code': 0,
            'data': {
                'year': today.year,
                'month': today.month,
                'account_business_cycle': current.business_cycle,
                'days_in_month': days_in_month,
                'today': today.day,
                'today_checked': today_checked,
                'checked_days': checked_days,
                'checked_count': checked_count,
                'continuous_days': _continuous_days(checked_set, today),
                'rewards': rewards,
                'next_reward': convert_coin_units(next_reward, LEGACY_COIN_UNITS, units),
                'next_gift': checkin_gift_payload(next_seq, next_gift),
                'balance': wallet.balance,
                'coin_units_per_coin': units,
                'today_spend': today_spend,
                'daily_spend_required': daily_required,
                'makeup_card_spend_required': convert_coin_units(rule.makeup_card_spend_required, LEGACY_COIN_UNITS, units),
                'today_eligible': checkin_allowed and today_spend >= daily_required,
                'license_status': checkin_license,
                'makeup_cards': progress.makeup_cards,
                'max_makeup_cards': rule.max_makeup_cards,
                'card_earned_today': today.isoformat() in (progress.card_grant_days or []),
                'makeup_available_days': [
                    day for day in range(1, today.day)
                    if day not in checked_set
                ],
                'full_attendance': progress.full_attendance_awarded,
        'full_attendance_reward': {
            'name': rule.full_attendance_reward_name,
            'description': rule.full_attendance_reward_desc,
            'icon': '🏆',
            'tag_code': rule.full_attendance_tag_code,
        },
            }
        })

    def post(self, request):
        if request.account.account_type != ClubAccount.AccountType.BOSS:
            return Response({'code': 403, 'msg': '仅老板可签到'})

        requested_day = request.data.get('day')
        is_makeup = requested_day not in (None, '')
        from . import checkin_receipts
        from wallet.services import DERIVED_KEY_PREFIX
        key = None
        if 'client_request_id' in request.data or 'expected_date' in request.data:
            key = serializers.CharField(max_length=64).run_validation(request.data.get('client_request_id'))
            if key.startswith(DERIVED_KEY_PREFIX):
                raise serializers.ValidationError('签到请求编号无效')
            expected_date = serializers.DateField().run_validation(request.data.get('expected_date'))
            expected_cycle = serializers.IntegerField(min_value=1).run_validation(request.data.get('account_business_cycle'))
            if expected_cycle != request.account.business_cycle:
                return Response({'code': 409, 'errorCode': 'CHECKIN_ACCOUNT_CHANGED',
                                 'msg': '原签到请求属于其他账号周期'}, status=409)
            if is_makeup and serializers.IntegerField(min_value=1, max_value=31).run_validation(requested_day) != expected_date.day:
                raise checkin_receipts.CheckinReceiptConflict('补签日期与原请求不一致')
            signature = checkin_receipts.fingerprint(request.account, expected_date, is_makeup)

        def replay(*, lock=False):
            if key:
                result = checkin_receipts.find(request.account, key, signature, expected_date, is_makeup, lock=lock)
                if result is not None:
                    return Response({'code': 0, 'data': result, 'replayed': True, 'msg': '已恢复原签到回执'})
            return None

        recovered = replay()
        if recovered is not None:
            return recovered
        from stores.license_benefits import check_new_benefits
        checkin_license, _ = check_new_benefits('CHECKIN')
        checkin_allowed = checkin_license == 'ALLOW'
        if not is_makeup and checkin_license == 'UNKNOWN':
            return Response({'code': 503, 'errorCode': 'LICENSE_UNAVAILABLE',
                             'msg': '门店授权状态暂时无法核验，请稍后重试'}, status=503)
        if not is_makeup and not checkin_allowed:
            return Response({'code': 403, 'msg': '门店授权暂不允许发放新的签到权益，请联系平台'}, status=403)
        full_attendance_just_awarded = False
        notice_cycle = request.account.business_cycle
        recover_notice = (getattr(settings, 'CHECKIN_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))

        try:
            with transaction.atomic():
                admit_wallet_write()
                rule = _checkin_rule()
                wallet = get_wallet(account=request.account, user=request.legacy_user, for_update=True)
                units = wallet.coin_units_per_coin
                current = ClubAccount.objects.select_for_update().get(pk=request.account.pk)
                if (current.business_cycle != request.account.business_cycle or not current.license_membership_active):
                    transaction.set_rollback(True)
                    return Response({'code': 409, 'msg': '账号状态已变化，请重新登录后签到'}, status=409)
                recovered = replay(lock=True)
                if recovered is not None:
                    return recovered
                today = timezone.localdate()
                first_allowed_date = today.replace(day=1) if is_makeup else today
                if key and not first_allowed_date <= expected_date <= today:
                    transaction.set_rollback(True)
                    return Response({'code': 409, 'errorCode': 'CHECKIN_DATE_CHANGED',
                                     'msg': '签到日期已变化，请刷新后重新选择'}, status=409)
                target_date = today
                if is_makeup:
                    try:
                        target_date = today.replace(day=int(requested_day))
                    except (TypeError, ValueError):
                        return Response({'code': 400, 'msg': '请选择有效的补签日期'})
                    if target_date >= today:
                        return Response({'code': 400, 'msg': '只能补签本月今日之前的日期'})
                progress, _ = CheckinMonthProgress.objects.select_for_update().get_or_create(
                    account=request.account,
                    year=today.year,
                    month=today.month,
                    defaults={'user': request.legacy_user},
                )
                # A concurrent check-in can make this request wait past the
                # license deadline. Decide again after that wait, before any
                # new card or reward is granted. Existing makeup cards remain
                # usable even when new issuance is unavailable.
                checkin_license, _ = check_new_benefits('CHECKIN')
                checkin_allowed = checkin_license == 'ALLOW'
                if not is_makeup and not checkin_allowed:
                    transaction.set_rollback(True)
                    if checkin_license == 'UNKNOWN':
                        return Response({'code': 503, 'errorCode': 'LICENSE_UNAVAILABLE',
                                         'msg': '门店授权状态暂时无法核验，请稍后重试'}, status=503)
                    return Response({'code': 403, 'msg': '门店授权暂不允许发放新的签到权益，请联系平台'}, status=403)
                today_spend = _daily_paid_amount(request.account, today, wallet=wallet)
                _sync_makeup_card(progress, rule, today_spend, today, units=units, license_allows_grant=checkin_allowed)

                if is_makeup:
                    if progress.makeup_cards <= 0:
                        return Response({'code': 400, 'msg': '暂无可用补签卡'})
                    if self._month_records(request.account, today).filter(
                        checkin_date=target_date,
                    ).exists():
                        return Response({'code': 400, 'msg': '该日期已签到'})
                else:
                    daily_required = convert_coin_units(rule.daily_spend_required, LEGACY_COIN_UNITS, units)
                    if today_spend < daily_required:
                        needed = (daily_required - today_spend) // units
                        return Response({
                            'code': 400,
                            'msg': (f'今日还需消费 {needed} {current_currency_name()}才可签到'
                                    if needed else '今日消费尚未达到签到门槛'),
                        })
                    if self._month_records(request.account, today).filter(
                        checkin_date=today,
                    ).exists():
                        return Response({'code': 400, 'msg': '今日已签到'})

                if key:
                    allowed, reason = claim_fund_write(account=request.account, request_id=key, scope=checkin_receipts.SCOPE)
                    if not allowed:
                        transaction.set_rollback(True)
                        return Response({'code': 409, 'msg': reason}, status=409)
                if is_makeup:
                    progress.makeup_cards -= 1
                    progress.save(update_fields=['makeup_cards', 'updated_at'])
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
                    progress.save(update_fields=[
                        'full_attendance_awarded', 'full_attendance_reward_name',
                        'full_attendance_tag_code', 'full_attendance_awarded_at',
                        'full_attendance_notice_intent', 'full_attendance_notice_cycle',
                        'full_attendance_notice_detail', 'updated_at',
                    ])
                    full_attendance_just_awarded = True
                from users.notifier import notify_checkin_progress_after_commit
                notify_checkin_progress_after_commit(progress.year, progress.month)
                result = {
                    'record_id': record.pk,
                    'account_business_cycle': current.business_cycle,
                    'checkin_date': target_date.isoformat(),
                    'is_makeup': is_makeup,
                    'reward_amount': reward_amount,
                    'gift': checkin_gift_payload(seq_in_month, gift),
                    'seq_in_month': seq_in_month,
                    'checked_count': checked_count,
                    'balance': wallet.balance,
                    'coin_units_per_coin': units,
                    'makeup_cards': progress.makeup_cards,
                    'full_attendance_awarded': full_attendance_just_awarded,
                }
                if key:
                    checkin_receipts.save(request.account, key, signature, result)
        except WalletBookWritePaused:
            recovered = replay()
            if recovered is not None:
                return recovered
            return Response({'code': 503, 'errorCode': 'WALLET_BOOK_WRITE_PAUSED',
                             'msg': '门店钱包正在切换记账单位，请稍后刷新签到日历'}, status=503)
        except IntegrityError:
            return Response({'code': 400, 'msg': '该日期已签到'})

        if full_attendance_just_awarded:
            if recover_notice:
                from site_messages.checkin_notice import deliver
                transaction.on_commit(lambda: deliver(progress.pk), robust=True)
            else:
                from site_messages.utils import create_cycle_message
                guarded = getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
                writer = create_cycle_message if guarded else create_message
                transaction.on_commit(lambda: writer(
                    recipient_id=getattr(request.legacy_user, 'id', None),
                    recipient_account_id=request.account.id,
                    recipient_business_cycle=notice_cycle if guarded else None,
                    title='月度全勤奖励已获得',
                    preview=f'恭喜获得 {rule.full_attendance_reward_name}',
                    detail=rule.full_attendance_reward_desc,
                    action_url='/pages/checkin/index',
                ), robust=True)

        return Response({
            'code': 0,
            'msg': '补签成功' if is_makeup else '签到成功',
            'data': result,
        })


class QualificationOptionsView(APIView):
    permission_classes=[AllowAny]
    def get(self,request):
        from .qualifications import options_payload
        data=options_payload()
        account=resolve_club_account(request)
        if account is None or account.account_type!='STAFF':
            for scope in data['scopes']:
                for grade in scope['grades']:grade.pop('commission_rate',None)
        return Response({'code':0,'data':data})
