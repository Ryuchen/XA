"""后台服务项目、分类、等级与促销配置。

从 console/views.py 按领域切出（第 12 轮）；import 路径由 console/views.py 保持不变。
"""

from .catalog_write_lock import CatalogMutationMixin
from .mixins import EnvelopeViewSetMixin
from .serializers import AdminBossTypeSerializer, AdminEscortLevelSerializer, AdminGameCategorySerializer, AdminPromotionSerializer, AdminServiceCategorySerializer, AdminServiceItemSerializer, AdminSupportCardSerializer
from collections.abc import Mapping
from common.params import truthy
from django.db.models import Case, CharField, Count, Q, Value, When
from django.utils import timezone
from orders.models import GameCategory, ServiceCategory, ServiceItem
from promotions.models import Promotion
from rest_framework import serializers as rest_serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet
from stores.db import transaction
from support.models import SupportContactCard
from users.models import BossType, EscortLevel, EscortProfile, ProviderRegistration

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
        from .serializer_content import _record_content_field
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
