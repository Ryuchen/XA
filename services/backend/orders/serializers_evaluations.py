from rest_framework import serializers
from identifiers.serializers import EntityNumberModelSerializer

from .models import Evaluation, Order


class EvaluationSerializer(EntityNumberModelSerializer):
    customer_name = serializers.SerializerMethodField()
    customer_avatar = serializers.SerializerMethodField()
    provider_name = serializers.SerializerMethodField()
    provider_display_name = serializers.SerializerMethodField()
    service_name = serializers.SerializerMethodField()
    order_no = serializers.CharField(source="order.order_no", read_only=True)
    avg_score = serializers.FloatField(read_only=True)

    class Meta:
        model = Evaluation
        fields = [
            "id",
            "order",
            "order_no",
            "score",
            "skill_score",
            "attitude_score",
            "communication_score",
            "avg_score",
            "content",
            "is_anonymous",
            "customer_name",
            "customer_avatar",
            "provider_name",
            "provider_display_name",
            "service_name",
            "reply_content",
            "reply_author",
            "replied_at",
            "reply_version",
            "created_at",
        ]

    def get_customer_name(self, obj):
        if obj.is_anonymous:
            return "匿名用户"
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return customer.nickname or customer.username

    def get_customer_avatar(self, obj):
        if obj.is_anonymous:
            return ""
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return customer.avatar_url or ""

    def get_provider_name(self, obj):
        from .evaluation_targets import evaluation_provider_name

        return evaluation_provider_name(obj)

    def get_provider_display_name(self, obj):
        from stores.display import provider_display_name

        return provider_display_name(self.get_provider_name(obj))

    def get_service_name(self, obj):
        return obj.order.service_name_snapshot


class CreateEvaluationSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(required=True)
    provider_account_id = serializers.IntegerField(required=False, min_value=1)
    provider_legacy_id = serializers.IntegerField(required=False, min_value=1)
    score = serializers.IntegerField(min_value=1, max_value=5)
    skill_score = serializers.IntegerField(min_value=1, max_value=5)
    attitude_score = serializers.IntegerField(min_value=1, max_value=5)
    communication_score = serializers.IntegerField(min_value=1, max_value=5)
    content = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    is_anonymous = serializers.BooleanField(default=False)

    def validate(self, attrs):
        from .evaluation_targets import evaluation_targets

        targets = evaluation_targets(self.context["order"])
        account_id = attrs.get("provider_account_id")
        legacy_id = attrs.get("provider_legacy_id")
        if account_id and legacy_id:
            raise serializers.ValidationError("请选择一位陪玩")
        if account_id:
            matches = [item for item in targets if item["provider_account_id"] == account_id]
        elif legacy_id:
            matches = [
                item for item in targets if item["provider_legacy_id"] == legacy_id and not item["provider_account_id"]
            ]
        else:
            matches = targets if len(targets) == 1 else []
        if len(matches) != 1:
            raise serializers.ValidationError("请选择本单需要评价的陪玩")
        target = matches[0]
        if Evaluation.objects.filter(order=self.context["order"], provider_id=target["provider_legacy_id"]).exists():
            raise serializers.ValidationError("该陪玩已评价，请查看订单详情")
        attrs["evaluation_target"] = target
        return attrs

    def validate_order_id(self, value):
        request = self.context["request"]
        try:
            order = Order.objects.get(id=value)
        except Order.DoesNotExist as exc:
            raise serializers.ValidationError("订单不存在") from exc

        if order.status != Order.Status.COMPLETED:
            raise serializers.ValidationError("仅已完成订单可评价")
        if order.customer_account_id:
            owner = order.customer_account_id == request.account.pk
        else:
            owner = request.legacy_user is not None and order.customer_id == request.legacy_user.pk
        if not owner:
            raise serializers.ValidationError("仅订单所属玩家可评价")
        self.context["order"] = order
        return value
