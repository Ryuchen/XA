from rest_framework import serializers
from rest_framework.exceptions import APIException
from identifiers.serializers import EntityNumberModelSerializer, EntityNumberListSerializer
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units, submitted_coin_units

from .models import Coupon, UserCoupon


COUPON_AMOUNT_FIELDS = ('threshold', 'amount', 'max_discount')


class CouponUnitChanged(APIException):
    status_code = 409
    default_code = 'WALLET_UNIT_CHANGED'
    default_detail = '店币金额单位已变化，请刷新优惠券配置后重试'


class CouponAmountsMixin:
    def amount_units(self):
        from orders.amount_contract import order_amount_units

        return order_amount_units(self.context)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        units = self.amount_units()
        if units != LEGACY_COIN_UNITS:
            for field in COUPON_AMOUNT_FIELDS:
                data[field] = convert_coin_units(data[field], LEGACY_COIN_UNITS, units)
            data['coin_units_per_coin'] = units
        return data


class EditableCouponAmountsMixin(CouponAmountsMixin):
    def to_internal_value(self, data):
        if not isinstance(data, dict):
            return super().to_internal_value(data)
        fields = [field for field in COUPON_AMOUNT_FIELDS if field in data]
        if not fields:
            return super().to_internal_value(data)
        try:
            units = submitted_coin_units(data.get('coin_units_per_coin', LEGACY_COIN_UNITS))
        except ValueError as exc:
            raise CouponUnitChanged() from exc
        if units != self.amount_units():
            raise CouponUnitChanged()
        if units == LEGACY_COIN_UNITS:
            return super().to_internal_value(data)
        normalized = data.copy()
        for field in fields:
            try:
                value = serializers.IntegerField(min_value=0).run_validation(data.get(field))
                normalized[field] = convert_coin_units(value, units, LEGACY_COIN_UNITS)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({field: exc.detail}) from exc
            except ValueError as exc:
                raise serializers.ValidationError({field: '优惠券规则无法准确保存该店币金额'}) from exc
        return super().to_internal_value(normalized)


class CouponSerializer(CouponAmountsMixin, EntityNumberModelSerializer):
    is_claimed = serializers.SerializerMethodField()
    claimable = serializers.SerializerMethodField()
    claim_status = serializers.SerializerMethodField()

    class Meta:
        model = Coupon
        fields = [
            'id',
            'name',
            'discount_type',
            'discount_rate', 'scope', 'scope_variant', 'limit_units', 'service_ids', 'max_discount', 'experience_kind', 'platform',
            'threshold',
            'amount',
            'valid_to',
            'is_claimed',
            'claimable',
            'claim_status',
        ]

    def get_is_claimed(self, obj):
        claimed_ids = self.context.get('claimed_ids', set())
        return obj.id in claimed_ids

    def get_claimable(self, obj):
        # Use the account's current claim and qualification state as well as
        # the template and License, just like the displayed claim status.
        return self.get_claim_status(obj) == 'AVAILABLE'

    def get_claim_status(self, obj):
        if obj.id in self.context.get('used_qualification_ids', set()):
            return 'USED'
        if self.get_is_claimed(obj):
            return 'CLAIMED'
        if self.context.get('license_admission') == 'UNKNOWN':
            return 'LICENSE_UNKNOWN'
        if self.context.get('license_admission') == 'DENY':
            return 'UNAVAILABLE'
        if obj.discount_type == Coupon.DiscountType.QUALIFICATION and not obj.service_ids:
            return 'UNAVAILABLE'
        if obj.total_qty and obj.claimed_qty >= obj.total_qty:
            return 'SOLD_OUT'
        return 'AVAILABLE' if obj.is_claimable else 'UNAVAILABLE'


class UserCouponSerializer(CouponAmountsMixin, EntityNumberModelSerializer):
    name = serializers.CharField(source='coupon.name', read_only=True)
    discount_type = serializers.CharField(source='coupon.discount_type', read_only=True)
    discount_rate = serializers.IntegerField(source='coupon.discount_rate', read_only=True)
    scope = serializers.CharField(source='coupon.scope', read_only=True)
    scope_variant = serializers.CharField(source='coupon.scope_variant', read_only=True)
    service_ids = serializers.JSONField(source='coupon.service_ids', read_only=True)
    limit_units = serializers.IntegerField(source='coupon.limit_units', read_only=True)
    threshold = serializers.IntegerField(source='coupon.threshold', read_only=True)
    amount = serializers.IntegerField(source='coupon.amount', read_only=True)
    max_discount = serializers.IntegerField(source='coupon.max_discount', read_only=True)
    experience_kind = serializers.CharField(source='coupon.experience_kind', read_only=True)
    platform = serializers.CharField(source='coupon.platform', read_only=True)
    valid_to = serializers.DateTimeField(read_only=True)
    availability_status = serializers.CharField(read_only=True)

    class Meta:
        model = UserCoupon
        fields = [
            'id',
            'name',
            'discount_type',
            'discount_rate', 'scope', 'scope_variant', 'limit_units', 'service_ids', 'max_discount', 'experience_kind', 'platform',
            'threshold',
            'amount',
            'valid_to',
            'status',
            'availability_status',
            'claimed_at',
            'used_at',
        ]
