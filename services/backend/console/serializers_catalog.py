"""后台服务项目与配置字典的序列化器。

从 console/serializers.py 按领域切出（第 13 轮）；import 路径由 console/serializers.py 保持不变。
"""

from common.media import build_media_url
from identifiers.serializers import EntityNumberModelSerializer
from orders.models import GameCategory, Order, ServiceCategory, ServiceItem
from promotions.models import Promotion
from rest_framework import serializers
from stores.context import current_currency_name
from stores.db import transaction
from support.models import SupportContactCard
from urllib.parse import urlsplit
from users.models import BossType, EscortLevel
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .serializer_content import _check_content_field, _record_content_field
import re

class AdminBossTypeSerializer(EntityNumberModelSerializer):
    class Meta:
        model = BossType
        fields = ['id', 'name', 'discount_rate', 'color', 'remark', 'sort_order',
                  'is_active', 'created_at']
        read_only_fields = ['created_at']


class AdminEscortLevelSerializer(EntityNumberModelSerializer):
    class Meta:
        model = EscortLevel
        fields = ['id', 'name', 'commission_rate', 'remark', 'sort_order',
                  'is_active', 'created_at']
        read_only_fields = ['created_at']


class AdminGameCategorySerializer(EntityNumberModelSerializer):
    icon = serializers.ImageField(write_only=True, required=False, allow_null=True)
    icon_url = serializers.SerializerMethodField()
    service_count = serializers.IntegerField(read_only=True)
    active_service_count = serializers.IntegerField(read_only=True)
    escort_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = GameCategory
        fields = ['id', 'name', 'icon', 'icon_url', 'remark', 'sort_order', 'is_active', 'created_at', 'service_count', 'active_service_count', 'escort_count']
        read_only_fields = ['created_at']

    def get_icon_url(self, obj):
        return build_media_url(self.context.get('request'), obj.icon)


class AdminServiceCategorySerializer(EntityNumberModelSerializer):
    def validate_is_gift(self, value):
        if self.instance and value != self.instance.is_gift and Order.objects.filter(service__service_category=self.instance).exists():
            raise serializers.ValidationError('该分类已有订单，不能变更礼物属性，请新建分类')
        return value

    class Meta:
        model = ServiceCategory
        fields = ['id', 'name', 'is_gift', 'order_kind', 'remark', 'sort_order', 'is_active', 'created_at']
        read_only_fields = ['created_at']


class AdminServiceItemSerializer(EntityNumberModelSerializer):
    price = serializers.IntegerField(min_value=1, max_value=coin_amount_limit(COIN_HUNDREDTHS), error_messages={
        'min_value': '商品价格必须大于 0', 'max_value': '商品价格超出允许范围',
    })
    commission_fixed = serializers.IntegerField(min_value=0, max_value=coin_amount_limit(COIN_HUNDREDTHS), required=False)

    @property
    def coin_units(self):
        return self.context.get('catalog_coin_units', LEGACY_COIN_UNITS)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.coin_units != LEGACY_COIN_UNITS:
            data['coin_units_per_coin'] = self.coin_units
            for field in ('price', 'commission_fixed'):
                data[field] = convert_coin_units(data[field], LEGACY_COIN_UNITS, self.coin_units)
        return data

    @transaction.atomic
    def update(self, instance, validated_data):
        old_game = instance.game_category_id
        changed_text = tuple(
            field for field in ('rules', 'details_html')
            if field in validated_data and validated_data[field] != getattr(instance, field)
        )
        instance = super().update(instance, validated_data)
        compliance_fields = {'rules': 'SERVICE_RULES', 'details_html': 'SERVICE_DETAILS'}
        if not self.context.get('compliance_receipts_recorded_externally'):
            for field in changed_text:
                _record_content_field(self, 'service_item', instance, compliance_fields[field])
        if old_game != instance.game_category_id:
            for profile in instance.escorts.select_for_update().order_by('pk'):
                if old_game and not profile.service_items.filter(game_category_id=old_game).exists():
                    profile.game_categories.remove(old_game)
                if instance.game_category_id:
                    profile.game_categories.add(instance.game_category_id)
        return instance

    rules = serializers.CharField(max_length=5000, allow_blank=True, required=False)
    details_html = serializers.CharField(max_length=100000, allow_blank=True, required=False)

    def validate_rules(self, value):
        return _check_content_field(self, 'SERVICE_RULES', value)

    def validate_details_html(self, value):
        from common.rich_text import sanitize_catalog_html
        return _check_content_field(self, 'SERVICE_DETAILS', sanitize_catalog_html(value))

    cover_url = serializers.CharField(max_length=500, allow_blank=True, required=False)
    rules_images = serializers.ListField(child=serializers.CharField(max_length=500), max_length=10, required=False)
    introduction_images = serializers.ListField(child=serializers.CharField(max_length=500), max_length=10, required=False)
    def validate_cover_url(self, value):
        if value.startswith('/media/club-catalog/'):
            from engagement.serializers import image_url
            return image_url(value)
        if value:
            serializers.URLField().run_validation(value)
        return value
    def validate_rules_images(self, value):
        return [self.validate_cover_url(url) for url in value if url]
    validate_introduction_images = validate_rules_images
    gameplay_name = serializers.CharField(source='gameplay.name', read_only=True, default='')
    is_gift = serializers.BooleanField(source='service_category.is_gift', read_only=True, default=False)

    def validate(self, attrs):
        from orders.gameplay import validate_pool

        amounts = ('price', 'commission_fixed')
        if any(field in attrs for field in amounts):
            from wallet.money import LEGACY_AMOUNT_LIMIT, submitted_coin_units
            from .catalog_write_lock import CatalogCoinUnitChanged

            try:
                submitted = submitted_coin_units(self.initial_data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
            except ValueError as exc:
                raise serializers.ValidationError({'coin_units_per_coin': str(exc)}) from exc
            if submitted != self.coin_units:
                raise CatalogCoinUnitChanged()
            for field in amounts:
                if field in attrs:
                    try:
                        attrs[field] = convert_coin_units(attrs[field], submitted, LEGACY_COIN_UNITS)
                    except ValueError as exc:
                        raise serializers.ValidationError({field: str(exc)}) from exc
                    if attrs[field] > LEGACY_AMOUNT_LIMIT:
                        raise serializers.ValidationError({field: '金额超出允许范围'})
        get = lambda key, default=None: attrs.get(key, getattr(self.instance, key, default))
        from users.qualifications import grade_options
        provider_kind, grade = get('provider_kind',''), get('provider_grade','')
        if provider_kind or grade:
            if not provider_kind or not grade or not get('game_category') or grade not in grade_options(provider_kind,get('platform',''),get('security_level','')):
                raise serializers.ValidationError('请完整配置游戏、接单方向、端手游、难度及订单档位')
        experience = get('experience_kind', '')
        benefit = get('benefit_kind', '')
        if get('fulfillment_provider_count', 1) == 1 and get('billing_provider_count', 1) != 1:
            raise serializers.ValidationError('单陪服务计费人数必须为 1')
        if experience:
            attrs['service_type'] = 'EXPERIENCE'
        elif get('service_type','REGULAR') == 'EXPERIENCE':
            raise serializers.ValidationError('体验单须选择体验资格类型')
        if experience and (get('platform') not in ('PC','MOBILE') or get('is_addon')
                or get('fulfillment_provider_count',1) != 1 or get('billing_provider_count',1) != 1 or get('purchase_mode','DIRECT') != 'DIRECT'):
            raise serializers.ValidationError('体验套餐须为端游/手游的一份单陪主套餐，直接下单')
        if benefit and (experience or get('is_addon') or get('fulfillment_provider_count',1) != 1 or get('billing_provider_count',1) != 1):
            raise serializers.ValidationError('VIP服务券仅可绑定普通单陪主套餐')
        if benefit == 'COMPANION_HOUR' and get('price_unit','份') not in ('小时','时','hour'):
            raise serializers.ValidationError('小时陪玩券绑定套餐须按小时计价')
        if self.instance and Order.objects.filter(service=self.instance).exists():
            if experience != self.instance.experience_kind or benefit != self.instance.benefit_kind:
                raise serializers.ValidationError('已有订单的套餐不能变更体验资格或VIP权益类型，请新建套餐')
        category = get('service_category')
        is_gift = bool(category and category.is_gift)
        if get('room_enabled', False) and (is_gift or get('is_addon')):
            raise serializers.ValidationError({'room_enabled': '礼物和加购项目不能单独创建服务房间'})
        # One store coin is ten ledger units. Service catalogue list prices
        # are configured in multiples of ten store coins; gift prices have
        # their own rules. Do not rewrite older prices or block unrelated edits.
        price_is_new = (self.instance is None or
            ('price' in attrs and attrs['price'] != self.instance.price) or
            ('service_category' in attrs and self.instance.service_category_id
             and self.instance.service_category.is_gift and not is_gift) or
            (attrs.get('is_active') is True and not self.instance.is_active))
        if not is_gift and price_is_new and get('price', 0) % 100:
            raise serializers.ValidationError({'price': '服务标价必须是 10 店币的整数倍'})
        if get('commission_override',False):
            if is_gift:
                raise serializers.ValidationError('礼物使用独立抽成规则，不支持自定义订单抽成')
            if get('commission_type','PERCENT') == 'PERCENT' and get('commission_rate') is None:
                raise serializers.ValidationError({'commission_rate':'自定义百分比抽成须填写抽成率'})
        if not is_gift and (get('gift_naming_days', 0) or get('gift_festival', '') or get('gift_starts_at') or get('gift_ends_at')):
            raise serializers.ValidationError('冠名天数与节日限定仅适用于礼物')
        if get('gift_festival', '') and get('price', 0) < 2100:
            raise serializers.ValidationError(f'节日限定礼物最低 21 元，即 210 {current_currency_name()}')
        start, end = get('gift_starts_at'), get('gift_ends_at')
        if start and end and start >= end:
            raise serializers.ValidationError('礼物结束时间必须晚于开始时间')
        if self.instance and Order.objects.filter(service=self.instance).exists():
            was_gift = bool(self.instance.service_category and self.instance.service_category.is_gift)
            if was_gift != is_gift:
                raise serializers.ValidationError('已有订单的商品不能在服务和礼物之间转换，请新建商品')
        if is_gift and (provider_kind or grade or get('required_level') or get('is_addon') or get('purchase_mode', 'DIRECT') != 'DIRECT'):
            raise serializers.ValidationError('礼物须直接赠送，不能配置接单档位、附加费用或客服确认下单')
        gameplay = get('gameplay')
        if gameplay:
            if get('purchase_mode', 'DIRECT') == 'DIRECT' and (not get('platform') or not get('security_level')):
                raise serializers.ValidationError('请选择游戏平台与适用难度（通用服务可选择不限难度）')
            category = get('service_category')
            if category and category.is_gift:
                raise serializers.ValidationError('礼物不能作为玩法商品')
            if gameplay.kind == 'ROULETTE':
                attrs['roulette_pool'] = validate_pool(get('roulette_pool', []))
            elif get('roulette_pool', []):
                raise serializers.ValidationError('普通玩法不能配置转盘奖池')
        elif not provider_kind and (get('platform') or get('security_level') or get('roulette_pool', [])):
            raise serializers.ValidationError('请先选择所属玩法')
        return attrs

    game_category_name = serializers.CharField(source='game_category.name', read_only=True, default='')
    service_category_name = serializers.CharField(source='service_category.name', read_only=True, default='')
    required_level_name = serializers.CharField(source='required_level.name', read_only=True, default='')

    class Meta:
        model = ServiceItem
        fields = ['id', 'name', 'description', 'price', 'gift_naming_days', 'gift_festival', 'gift_starts_at', 'gift_ends_at', 'gameplay', 'gameplay_name', 'platform', 'security_level', 'rules', 'details_html', 'rules_images', 'introduction_images', 'roulette_pool',
                  'game_category', 'game_category_name',
                  'service_category', 'service_category_name', 'is_gift',
                  'required_level', 'required_level_name', 'provider_kind', 'provider_grade',
                  'commission_override', 'commission_type', 'commission_fixed', 'commission_rate', 'commission_policy', 'experience_kind', 'benefit_kind', 'service_type', 'allows_discount_coupons', 'cover_url', 'images', 'highlights', 'sort_order',
                  'is_active', 'created_at', 'price_unit', 'billing_provider_count', 'fulfillment_provider_count', 'purchase_mode', 'purchase_note',
                  'catalog_key', 'catalog_source', 'is_addon', 'room_enabled', 'catalog_family', 'catalog_variant']
        read_only_fields = ['catalog_key', 'catalog_source']


class AdminPromotionSerializer(EntityNumberModelSerializer):
    scope_display = serializers.CharField(source='get_scope_display', read_only=True)
    category_name = serializers.CharField(source='category.name', read_only=True, default='')
    item_names = serializers.SerializerMethodField()
    window_status = serializers.CharField(read_only=True)

    class Meta:
        model = Promotion
        fields = ['id', 'title', 'remark', 'discount_rate', 'commission_type', 'commission_fixed', 'commission_rate',
                  'scope', 'scope_display', 'category', 'category_name', 'items', 'item_names',
                  'start_at', 'end_at', 'priority', 'is_active', 'window_status',
                  'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']

    def get_item_names(self, obj):
        return [{'id': s.id, 'name': s.name} for s in obj.items.all()]

    def validate(self, attrs):
        start_at = attrs.get('start_at', getattr(self.instance, 'start_at', None))
        end_at = attrs.get('end_at', getattr(self.instance, 'end_at', None))
        if start_at and end_at and end_at <= start_at:
            raise serializers.ValidationError({'end_at': '结束时间必须晚于开始时间'})
        scope = attrs.get('scope', getattr(self.instance, 'scope', Promotion.Scope.ALL))
        category = attrs.get('category', getattr(self.instance, 'category', None))
        if scope == Promotion.Scope.CATEGORY and not category:
            raise serializers.ValidationError({'category': '请选择适用分类'})
        if scope == Promotion.Scope.ITEMS:
            items = attrs.get('items', self.instance.items.all() if self.instance else [])
            if not items:
                raise serializers.ValidationError({'items': '请选择参与活动的商品'})
        return attrs


class AdminSupportCardSerializer(EntityNumberModelSerializer):
    class Meta:
        model = SupportContactCard
        fields = ['id', 'name', 'company', 'wechat_id', 'wecom_corp_id',
                  'wecom_service_url', 'avatar_url', 'qrcode_url',
                  'tips', 'is_active', 'sort_order', 'staff_account', 'created_at', 'updated_at']

    def validate(self, attrs):
        from support.assignment import active_staff
        account = attrs.get('staff_account', getattr(self.instance, 'staff_account', None))
        active = attrs.get('is_active', getattr(self.instance, 'is_active', True))
        if active and (not account or not active_staff(account.pk)):
            raise serializers.ValidationError({'staff_account': '启用的客服名片须绑定本店在职后台员工'})
        if account and not active_staff(account.pk):
            raise serializers.ValidationError({'staff_account': '请选择本店在职后台员工'})
        corp_id = attrs.get('wecom_corp_id', getattr(self.instance, 'wecom_corp_id', ''))
        service_url = attrs.get('wecom_service_url', getattr(self.instance, 'wecom_service_url', ''))
        if bool(corp_id) != bool(service_url):
            raise serializers.ValidationError('企业ID和微信客服接入链接必须同时填写')
        if service_url:
            parts = urlsplit(service_url)
            if parts.scheme != 'https' or parts.netloc.lower() != 'work.weixin.qq.com' or not re.fullmatch(r'/kfid/[A-Za-z0-9_-]+/?', parts.path):
                raise serializers.ValidationError({'wecom_service_url': '请完整复制企业微信后台生成的 https://work.weixin.qq.com/kfid/... 客服链接'})
        return attrs
