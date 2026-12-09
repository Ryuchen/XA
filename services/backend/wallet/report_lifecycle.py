"""Serialize provider report mutations with store-account retirement."""
from functools import wraps

from django.conf import settings

from club_accounts.models import ClubAccount
from stores.db import transaction
from common.api_envelope import error_from_status


def report_order_cycle_matches(order, account):
    """Check persisted service ownership while the order and lifecycle are locked."""
    if not getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False) or order.is_gift_snapshot:
        return True
    from orders.models import OrderParticipationSegment, OrderProvider
    seats = list(OrderProvider.objects.filter(order=order, provider_account_id=account.pk)
        .values_list('provider_business_cycle', flat=True))
    segments = list(OrderParticipationSegment.objects.filter(attribution__order=order,
        provider_account_id=account.pk).values_list('provider_business_cycle', flat=True))
    cycles = seats + segments
    return bool(cycles) and all(cycle == account.business_cycle for cycle in cycles)


def provider_report_operation(method, *, before_lock=None):
    """Hold the provider lifecycle lock before any report or order row lock."""
    @wraps(method)
    def wrapped(self, request, *args, **kwargs):
        if not getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            if before_lock is not None:
                with transaction.atomic():
                    before_lock()
                    return method(self, request, *args, **kwargs)
            return method(self, request, *args, **kwargs)
        account = getattr(request, 'account', None)
        if not account or account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, '仅陪玩可操作本人报单')
        from club_accounts.provider_lifecycle import (ProviderLifecycleError,
            ensure_provider_lifecycle, lock_provider_operation)
        try:
            ensure_provider_lifecycle(account)
        except ProviderLifecycleError:
            return error_from_status(503, '陪玩账号状态暂不可核验，请稍后重试')
        with transaction.atomic():
            if before_lock is not None:
                before_lock()
            try:
                lock_provider_operation(account)
            except ProviderLifecycleError:
                return error_from_status(503, '陪玩账号状态暂不可核验，请稍后重试')
            if not ClubAccount.objects.filter(pk=account.pk, account_type=ClubAccount.AccountType.PROVIDER,
                    business_cycle=account.business_cycle, license_membership_active=True).exists():
                return error_from_status(409, '陪玩门店身份已变化，请重新登录')
            return method(self, request, *args, **kwargs)
    return wrapped
