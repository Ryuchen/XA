from rest_framework import serializers
from identifiers.serializers import EntityNumberModelSerializer

from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from .models import Order, ServiceFavorite, ServiceItem
from .catalog import visible_service_q


class ServiceItemSerializer(EntityNumberModelSerializer):
    # Public prices are the full package price; accounting retains per-person
    # unit prices and applies billing_provider_count exactly once.
    price = serializers.SerializerMethodField()
    unit_price = serializers.IntegerField(source="price", read_only=True)

    def get_price(self, obj):
        return obj.price * obj.billing_provider_count

    gameplay_name = serializers.CharField(source="gameplay.name", read_only=True, default="")
    gameplay_kind = serializers.CharField(source="gameplay.kind", read_only=True, default="")
    gameplay_theme = serializers.CharField(source="gameplay.theme", read_only=True, default="custom")
    gameplay_cover_url = serializers.CharField(source="gameplay.cover_url", read_only=True, default="")
    platform_name = serializers.CharField(source="get_platform_display", read_only=True)
    security_level_name = serializers.CharField(source="get_security_level_display", read_only=True)
    game_category_name = serializers.CharField(source="game_category.name", read_only=True, default="")
    service_category_name = serializers.CharField(source="service_category.name", read_only=True, default="")
    is_gift = serializers.BooleanField(source="service_category.is_gift", read_only=True, default=False)
    gift_commission_rate = serializers.SerializerMethodField()
    required_level_name = serializers.CharField(source="required_level.name", read_only=True, default="")
    provider_requirement = serializers.SerializerMethodField()

    def get_provider_requirement(self, obj):
        from users.qualifications import public_requirement

        return public_requirement(obj)

    class Meta:
        model = ServiceItem
        fields = [
            "id",
            "name",
            "description",
            "price",
            "unit_price",
            "billing_provider_count",
            "fulfillment_provider_count",
            "gift_naming_days",
            "gift_festival",
            "gift_starts_at",
            "gift_ends_at",
            "gameplay",
            "gameplay_name",
            "gameplay_kind",
            "gameplay_theme",
            "gameplay_cover_url",
            "platform",
            "platform_name",
            "security_level",
            "security_level_name",
            "game_category",
            "game_category_name",
            "service_category",
            "service_category_name",
            "is_gift",
            "gift_commission_rate",
            "required_level",
            "required_level_name",
            "provider_kind",
            "provider_grade",
            "provider_requirement",
            "cover_url",
            "price_unit",
            "purchase_mode",
            "purchase_note",
            "is_addon",
            "catalog_family",
            "catalog_variant",
            "experience_kind",
            "service_type",
            "allows_discount_coupons",
        ]

    def to_representation(self, instance):
        from common.catalog_images import catalog_display_url

        data = super().to_representation(instance)
        units = self.context.get("catalog_coin_units", LEGACY_COIN_UNITS)
        if units != LEGACY_COIN_UNITS:
            data["coin_units_per_coin"] = units
            for field in ("price", "unit_price"):
                data[field] = convert_coin_units(data[field], LEGACY_COIN_UNITS, units)
        for field in ("cover_url", "gameplay_cover_url"):
            if field in data:
                data[field] = catalog_display_url(data[field])
        for field in ("images", "rules_images", "introduction_images"):
            if field in data:
                data[field] = list(
                    dict.fromkeys(url for value in (data[field] or []) if (url := catalog_display_url(value)))
                )
        return data

    def get_gift_commission_rate(self, obj):
        from .gifts import GIFT_COMMISSION_RATE

        if not (obj.service_category and obj.service_category.is_gift):
            return None
        return GIFT_COMMISSION_RATE if obj.commission_rate is None else obj.commission_rate


class ServiceItemDetailSerializer(ServiceItemSerializer):
    details_html = serializers.SerializerMethodField()
    details_images = serializers.SerializerMethodField()
    account_fields = serializers.SerializerMethodField()

    def get_account_fields(self, obj):
        from .account_fields import effective

        try:
            return effective(obj)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from None

    def _content(self, obj):
        from common.rich_text import catalog_content

        cache = getattr(self, "_catalog_content_cache", None)
        if cache is None:
            cache = self._catalog_content_cache = {}
        if obj.pk not in cache:
            cache[obj.pk] = catalog_content(obj)
        return cache[obj.pk]

    def get_details_html(self, obj):
        return self._content(obj)["html"]

    def get_details_images(self, obj):
        return self._content(obj)["images"]

    variants = serializers.SerializerMethodField()
    roulette_pool = serializers.SerializerMethodField()
    rules = serializers.SerializerMethodField()

    def get_variants(self, obj):
        if not obj.catalog_family or (obj.service_category and obj.service_category.is_gift):
            return []
        from .purchase_benefits import account_service_q

        variants = (
            ServiceItem.objects.filter(
                visible_service_q(),
                account_service_q(getattr(self.context.get("request"), "account", None)),
                catalog_family=obj.catalog_family,
                gameplay_id=obj.gameplay_id,
                game_category_id=obj.game_category_id,
                is_active=True,
            )
            .exclude(service_category__is_gift=True)
            .select_related("gameplay", "game_category", "service_category", "required_level")
            .order_by("sort_order", "id")
        )
        coupon = self.context.get("selected_coupon")
        if coupon:
            from coupons.benefits import applies_to

            variants = [variant for variant in variants if applies_to(coupon.coupon, variant)]
        return ServiceItemSerializer(variants, many=True, context=self.context).data

    def get_rules(self, obj):
        return obj.rules or (obj.gameplay.rules if obj.gameplay_id else "")

    def get_roulette_pool(self, obj):
        from .gameplay import public_pool

        return public_pool(obj.roulette_pool) if obj.roulette_pool else []

    sales_count = serializers.SerializerMethodField()
    is_favorited = serializers.SerializerMethodField()

    class Meta:
        model = ServiceItem
        fields = ServiceItemSerializer.Meta.fields + [
            "rules",
            "details_html",
            "details_images",
            "rules_images",
            "introduction_images",
            "roulette_pool",
            "variants",
            "account_fields",
            "id",
            "name",
            "description",
            "price",
            "cover_url",
            "images",
            "highlights",
            "sales_count",
            "is_favorited",
        ]

    def get_sales_count(self, obj):
        # 已完成订单数
        return Order.objects.filter(
            service_id=obj.id,
            status=Order.Status.COMPLETED,
        ).count()

    def get_is_favorited(self, obj):
        request = self.context.get("request")
        if not request or not getattr(request, "account", None):
            return False
        return ServiceFavorite.objects.filter(
            account=request.account,
            service_id=obj.id,
        ).exists()
