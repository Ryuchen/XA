"""Provider pass purchase history for the authenticated store membership."""

from django.db.models import Q
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.exceptions import AuthenticationFailed, NotAuthenticated, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units

from .models import EscortProfile, ProviderPassPurchase


PAGE_SIZE = 20


def pass_purchase_data(purchase, *, now, units):
    redemption = getattr(purchase, 'point_redemption', None)
    refund = getattr(purchase, 'refund', None)
    return {
        'id': purchase.pk,
        'tier': purchase.tier,
        'tier_display': purchase.get_tier_display(),
        'days': purchase.days,
        'paid_amount': convert_coin_units(purchase.paid_amount, LEGACY_COIN_UNITS, units),
        'starts_at': purchase.starts_at,
        'point_discount_amount': convert_coin_units(purchase.point_discount_amount, LEGACY_COIN_UNITS, units),
        'points_hundredths': redemption.points_hundredths if redemption else 0,
        'points_returned': refund.points_returned if refund else 0,
        'expires_at': purchase.expires_at,
        'created_at': purchase.created_at,
        'refunded': refund is not None,
        'refundable': refund is None and purchase.starts_at > now,
    }


def _purchase_page(purchases, before_id):
    if before_id is not None:
        if (len(before_id) > 19 or not before_id.isascii() or not before_id.isdigit()
                or not 1 <= int(before_id) < 2**63):
            raise ValidationError({'before_id': '分页编号无效'})
        cursor_id = int(before_id)
        cursor = purchases.filter(pk=cursor_id).values_list('created_at', flat=True).first()
        if cursor is None:
            raise ValidationError({'before_id': '分页编号无效'})
        purchases = purchases.filter(Q(created_at__lt=cursor) | Q(created_at=cursor, pk__lt=cursor_id))
    rows = list(purchases.order_by('-created_at', '-pk')[:PAGE_SIZE + 1])
    next_before_id = rows[PAGE_SIZE - 1].pk if len(rows) > PAGE_SIZE else None
    return rows[:PAGE_SIZE], next_before_id


@method_decorator(never_cache, name='dispatch')
class ProviderPassHistoryView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request):
        if not isinstance(request.auth, AccessToken):
            raise NotAuthenticated('请使用本店陪玩身份登录')
        account = request.account
        if account.account_type != ClubAccount.AccountType.PROVIDER:
            raise PermissionDenied('仅陪玩本人可查看通行证购买记录')

        profiles = EscortProfile.objects.filter(account=account)
        profile = profiles.only('user').first()
        if profile is None:
            raise PermissionDenied('陪玩资料不完整，请联系客服核对')

        legacy_user_id = getattr(request.legacy_user, 'pk', None)
        owner = Q(account=account)
        if legacy_user_id == profile.user_id:
            owner |= Q(account__isnull=True)
        purchases = ProviderPassPurchase.objects.filter(
            owner, provider_id=profile.user_id, business_cycle=account.business_cycle,
        ).select_related('transaction', 'refund', 'point_redemption')
        rows, next_before_id = _purchase_page(purchases, request.query_params.get('before_id'))
        now = timezone.now()
        items = []
        for row in rows:
            units = row.transaction.coin_units_per_coin
            items.append({**pass_purchase_data(row, now=now, units=units), 'coin_units_per_coin': units})

        # Recheck the original login and profile after materializing the page.
        if (not profiles.filter(pk=profile.pk, user_id=profile.user_id).exists()
                or ClubAccountAuthentication().authenticate(request) is None
                or request.account.pk != account.pk or request.account.business_cycle != account.business_cycle
                or getattr(request.legacy_user, 'pk', None) != legacy_user_id):
            raise AuthenticationFailed('陪玩账号已变化，请重新登录')
        return Response({'code': 0, 'data': {'items': items, 'next_before_id': next_before_id}})
