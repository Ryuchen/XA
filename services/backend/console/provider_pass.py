"""通行证运营配置与购买记录；金额沿用整数账务单位。"""
import hashlib
import json

from stores.db import transaction
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from rest_framework import serializers
from rest_framework.exceptions import APIException
from identifiers.serializers import EntityNumberModelSerializer, EntityNumberListSerializer
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ReadOnlyModelViewSet

from club_accounts.models import ClubAccount
from users.models import EscortProfile, ProviderPassPurchase
from users.pass_repayment import verify_refund_funding
from wallet.models import (
    SystemConfig, PASS_DAILY_PRICE_KEY_PREFIX, PASS_DELAY_SECONDS_KEY_PREFIX,
    DEFAULT_PASS_DAILY_PRICES, DEFAULT_PASS_DELAY_SECONDS, get_pass_delay_seconds, parse_int_config,
)
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .mixins import EnvelopeViewSetMixin
from .permissions import IsConsoleUser, get_account_permissions


class PassConfigUnitChanged(APIException):
    status_code = 409
    default_code = 'WALLET_UNIT_CHANGED'
    default_detail = '门店金额单位已变化，请重新读取通行证规则'


class PassConfigUnitUnavailable(APIException):
    status_code = 503
    default_code = 'WALLET_BOOK_READ_UNAVAILABLE'
    default_detail = '门店金额单位暂不可核对，请稍后重新读取通行证规则'


class PassTierInput(serializers.Serializer):
    tier = serializers.ChoiceField(choices=EscortProfile.PassTier.choices)
    daily_price = serializers.IntegerField(min_value=1, max_value=coin_amount_limit(COIN_HUNDREDTHS))
    delay_seconds = serializers.IntegerField(min_value=0, max_value=86400)


class PassConfigInput(serializers.Serializer):
    products = PassTierInput(many=True)
    no_pass_delay_seconds = serializers.IntegerField(min_value=0, max_value=86400)
    coin_units_per_coin = serializers.ChoiceField(choices=(LEGACY_COIN_UNITS, COIN_HUNDREDTHS), required=False)
    version = serializers.CharField(min_length=64, max_length=64, required=False)

    def validate(self, attrs):
        units = attrs.get('coin_units_per_coin', LEGACY_COIN_UNITS)
        if units != self.context.get('coin_units_per_coin', LEGACY_COIN_UNITS):
            raise PassConfigUnitChanged()
        tiers = [tier for tier, _ in EscortProfile.PassTier.choices]
        products = attrs['products']
        if len(products) != len(tiers) or {item['tier'] for item in products} != set(tiers):
            raise serializers.ValidationError('请完整配置四种通行证，每种只能出现一次')
        values = {item['tier']: item for item in products}
        delays = [values[tier]['delay_seconds'] for tier in tiers] + [attrs['no_pass_delay_seconds']]
        if delays != sorted(delays):
            raise serializers.ValidationError('可见延迟应按黑卡、金卡、银卡、铜卡、无卡依次递增或相同')
        for item in products:
            try:
                price = convert_coin_units(item['daily_price'], units, LEGACY_COIN_UNITS)
            except ValueError as exc:
                raise serializers.ValidationError('通行证日价超出价表精度，请重新填写') from exc
            if price > coin_amount_limit(LEGACY_COIN_UNITS):
                raise serializers.ValidationError('通行证日价超出支持范围')
            item['daily_price'] = price
        return attrs


def pass_config_snapshot(*, lock=False):
    from orders.amount_contract import order_amount_units
    from users.pass_rules import PASS_SALES_ENABLED_KEY, pass_sales_choice
    from .config_readiness import PASS_KEYS

    try:
        units = order_amount_units()
    except ValueError as exc:
        raise PassConfigUnitUnavailable() from exc
    rows = SystemConfig.objects.filter(key__in=(*PASS_KEYS, PASS_SALES_ENABLED_KEY)).order_by('key')
    if lock:
        rows = rows.select_for_update()
    raw = dict(rows.values_list('key', 'value'))
    configuration = {
        'products': [
            {'tier': tier, 'name': name,
             'daily_price': convert_coin_units(parse_int_config(raw.get(PASS_DAILY_PRICE_KEY_PREFIX + tier),
                 DEFAULT_PASS_DAILY_PRICES[tier]), LEGACY_COIN_UNITS, units),
             'delay_seconds': parse_int_config(raw.get(PASS_DELAY_SECONDS_KEY_PREFIX + tier), DEFAULT_PASS_DELAY_SECONDS[tier])}
            for tier, name in EscortProfile.PassTier.choices
        ],
        'no_pass_delay_seconds': parse_int_config(raw.get(PASS_DELAY_SECONDS_KEY_PREFIX + 'NONE'), DEFAULT_PASS_DELAY_SECONDS['']),
    }
    identity = raw
    if units != LEGACY_COIN_UNITS:
        configuration['coin_units_per_coin'] = units
        identity = {**raw, 'coin_units_per_coin': units}
    encoded = json.dumps(identity, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    try:
        sales = pass_sales_choice(raw.get(PASS_SALES_ENABLED_KEY))
    except ValueError:
        sales = None
    return {'configuration': configuration, 'sales_enabled': sales, 'sales_configured': PASS_SALES_ENABLED_KEY in raw,
            'version': hashlib.sha256(encoded.encode()).hexdigest()}


def save_pass_config(data):
    """The caller holds the pass rule lock and passes prices in the stored unit."""
    for product in data['products']:
        for prefix, field in ((PASS_DAILY_PRICE_KEY_PREFIX, 'daily_price'), (PASS_DELAY_SECONDS_KEY_PREFIX, 'delay_seconds')):
            SystemConfig.objects.update_or_create(key=f"{prefix}{product['tier']}", defaults={'value': str(product[field])})
    SystemConfig.objects.update_or_create(key=PASS_DELAY_SECONDS_KEY_PREFIX + 'NONE',
        defaults={'value': str(data['no_pass_delay_seconds'])})


def _store_pass_configuration(snapshot):
    return {**snapshot['configuration'], 'version': snapshot['version']}


class ProviderPassConfigView(APIView):
    permission_classes = [IsConsoleUser]

    def get(self, request):
        if not get_account_permissions(request.account).intersection({'escort:view', 'escort:edit'}):
            return Response({'code': 403, 'msg': '无通行证查看权限'}, status=403)
        return Response({'code': 0, 'data': _store_pass_configuration(pass_config_snapshot())})

    def put(self, request):
        if 'escort:edit' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无通行证配置权限'}, status=403)
        from users.pass_rules import lock_pass_config
        from wallet.book_write_gate import admit_wallet_write

        with transaction.atomic():
            admit_wallet_write()
            lock_pass_config()
            if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                actor = ClubAccount.objects.filter(pk=request.account.pk, account_type=ClubAccount.AccountType.STAFF,
                    business_cycle=request.account.business_cycle).first()
                if 'escort:edit' not in get_account_permissions(actor):
                    return Response({'code': 403, 'msg': '本店通行证配置权限已变化，请重新登录核对'}, status=403)
            before = pass_config_snapshot(lock=True)
            units = before['configuration'].get('coin_units_per_coin', LEGACY_COIN_UNITS)
            serializer = PassConfigInput(data=request.data, context={'coin_units_per_coin': units})
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            submitted_version = data.get('version')
            versioned = 'coin_units_per_coin' in data or submitted_version is not None
            if versioned and submitted_version != before['version']:
                return Response({'code': 409, 'errorCode': 'CONFIG_CHANGED', 'msg': '通行证配置已变化，请重新读取'}, status=409)
            save_pass_config(data)
            after = _store_pass_configuration(pass_config_snapshot(lock=True))
        return Response({'code': 0, 'data': after, 'msg': '通行证规则已更新'})


class NoPassDelayView(APIView):
    """Configure the dispatch delay that applies even when pass sales stop."""
    permission_classes = [IsConsoleUser]

    def get(self, request):
        if not get_account_permissions(request.account).intersection({'escort:view', 'escort:edit'}):
            return Response({'code': 403, 'msg': '无通行证配置查看权限'}, status=403)
        key = f'{PASS_DELAY_SECONDS_KEY_PREFIX}NONE'
        return Response({'code': 0, 'data': {'delay_seconds': get_pass_delay_seconds(''),
            'configured': SystemConfig.objects.filter(key=key).exists()}})

    def put(self, request):
        if 'escort:edit' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无通行证配置权限'}, status=403)
        if (not isinstance(request.data, dict) or set(request.data) != {'delay_seconds'}
                or type(request.data['delay_seconds']) is not int
                or not 0 <= request.data['delay_seconds'] <= 86400):
            return Response({'code': 400, 'msg': '无通行证可见延迟须为 0 至 86400 秒整数'}, status=400)
        from users.pass_rules import lock_pass_config
        from .models import AdminAuditLog
        with transaction.atomic():
            lock_pass_config()
            if any(request.data['delay_seconds'] < get_pass_delay_seconds(tier)
                   for tier, _ in EscortProfile.PassTier.choices):
                return Response({'code': 400, 'msg': '无通行证延迟不能短于通行证档位延迟'}, status=400)
            before = get_pass_delay_seconds('')
            key = f'{PASS_DELAY_SECONDS_KEY_PREFIX}NONE'
            SystemConfig.objects.update_or_create(key=key,
                defaults={'value': str(request.data['delay_seconds']), 'remark': '无通行证订单可见延迟（秒）'})
            AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=request.account,
                operator_name=(request.account.nickname or request.account.username)[:150], method='PUT',
                path=request.path[:255], resource='no-pass-delay', object_id=key,
                request_body={'before': before, 'after': request.data['delay_seconds']}, status_code=200)
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': {'delay_seconds': request.data['delay_seconds'], 'configured': True}})


class ProviderPassAvailabilityView(APIView):
    """Control new sales only; existing paid passes keep their entitlement."""
    permission_classes = [IsConsoleUser]

    def get(self, request):
        if not get_account_permissions(request.account).intersection({'escort:view', 'escort:edit'}):
            return Response({'code': 403, 'msg': '无通行证查看权限'}, status=403)
        from users.pass_rules import pass_sales_enabled
        try:
            return Response({'code': 0, 'data': {'enabled': pass_sales_enabled()}})
        except ValueError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)

    def put(self, request):
        if 'escort:edit' not in get_account_permissions(request.account):
            return Response({'code': 403, 'msg': '无通行证配置权限'}, status=403)
        if not isinstance(request.data, dict) or set(request.data) != {'enabled'} or type(request.data['enabled']) is not bool:
            return Response({'code': 400, 'msg': '请明确选择是否销售通行证'}, status=400)
        from users.pass_rules import PASS_SALES_ENABLED_KEY, lock_pass_config, pass_sales_enabled
        from .config_readiness import _last_confirmation, _snapshot
        from .models import AdminAuditLog
        with transaction.atomic():
            lock_pass_config()
            try:
                before = pass_sales_enabled()
                if request.data['enabled']:
                    snapshot = _snapshot('provider_pass', lock=True)
                    previous = _last_confirmation('provider_pass')
                    if (not previous or not isinstance(previous.request_body, dict)
                            or previous.request_body.get('fingerprint') != snapshot['fingerprint']):
                        raise ValueError('请先核对并确认当前通行证价格及可见延迟')
            except ValueError as exc:
                return Response({'code': 409, 'msg': str(exc)}, status=409)
            SystemConfig.objects.update_or_create(key=PASS_SALES_ENABLED_KEY,
                defaults={'value': '1' if request.data['enabled'] else '0', 'remark': '本店通行证销售开关'})
            AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=request.account,
                operator_name=(request.account.nickname or request.account.username)[:150], method='PUT',
                path=request.path[:255], resource='provider-pass-sales', object_id=PASS_SALES_ENABLED_KEY,
                request_body={'before': before, 'after': request.data['enabled']}, status_code=200)
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': {'enabled': request.data['enabled']}})


class PassPurchaseSerializer(EntityNumberModelSerializer):
    account_no = serializers.CharField(source='account.account_no', default='', read_only=True)
    nickname = serializers.CharField(source='provider.nickname', read_only=True)
    username = serializers.CharField(source='provider.username', read_only=True)
    tier_display = serializers.CharField(source='get_tier_display', read_only=True)
    tx_no = serializers.CharField(source='transaction.tx_no', read_only=True)
    refunded_at = serializers.DateTimeField(source='refund.created_at', default=None, read_only=True)
    refund_amount = serializers.IntegerField(source='refund.amount', default=None, read_only=True)
    refund_shortfall = serializers.IntegerField(source='refund.shortfall_amount', default=None, read_only=True)
    refund_shortfall_coin_hundredths = serializers.IntegerField(
        source='refund.shortfall_coin_hundredths', default=None, read_only=True)
    points_hundredths = serializers.IntegerField(source='point_redemption.points_hundredths', default=0, read_only=True)
    points_returned = serializers.IntegerField(source='refund.points_returned', default=0, read_only=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        refund = getattr(instance, 'refund', None)
        if refund is not None:
            try:
                verify_refund_funding(refund)
            except ValidationError:
                data['refund_shortfall'] = data['refund_shortfall_coin_hundredths'] = None
        units = instance.transaction.coin_units_per_coin
        if units != LEGACY_COIN_UNITS:
            for field in ('original_amount', 'paid_amount', 'point_discount_amount', 'refund_amount'):
                if data[field] is not None:
                    data[field] = convert_coin_units(data[field], LEGACY_COIN_UNITS, units)
            data['coin_units_per_coin'] = units
            data['refund_shortfall'] = data['refund_shortfall_coin_hundredths']
        return data

    class Meta:
        model = ProviderPassPurchase
        fields = ['id', 'account_no', 'nickname', 'username', 'tier', 'tier_display',
                  'days', 'original_amount', 'paid_amount', 'point_discount_amount', 'points_hundredths',
                  'starts_at', 'expires_at', 'created_at', 'tx_no',
                  'refunded_at', 'refund_amount', 'refund_shortfall', 'refund_shortfall_coin_hundredths', 'points_returned']


class ProviderPassPurchaseViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    default_perm = 'escort:view'
    serializer_class = PassPurchaseSerializer

    def get_queryset(self):
        qs = ProviderPassPurchase.objects.select_related(
            'account', 'provider', 'transaction', 'point_redemption', 'refund__provider_transaction__wallet',
            'refund__shop_transaction__wallet__user', 'refund__shop_transaction__reversal_of',
        ).order_by('-created_at', '-id')
        keyword = self.request.query_params.get('keyword', '').strip()
        if keyword:
            qs = qs.filter(Q(account__account_no__icontains=keyword) | Q(provider__nickname__icontains=keyword)
                           | Q(provider__username__icontains=keyword) | Q(transaction__tx_no__icontains=keyword))
        tier = self.request.query_params.get('tier')
        if tier:
            qs = qs.filter(tier=tier)
        return qs
