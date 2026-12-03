"""Read the current store member's pass purchases and original fund receipts."""

from contextlib import contextmanager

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
from wallet.models import IdempotencyKey
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from wallet.receipts import fingerprint_for
from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id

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
        'refunded_amount': convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units) if refund else None,
        'expires_at': purchase.expires_at,
        'created_at': purchase.created_at,
        'refunded': refund is not None,
        'refundable': refund is None and purchase.starts_at > now,
        'status': ('REFUNDED' if refund else 'PENDING' if purchase.starts_at > now
                   else 'ACTIVE' if purchase.expires_at > now else 'EXPIRED'),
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
class ProviderPassReadView(APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]

    @contextmanager
    def owner_purchases(self, request):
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
        yield ProviderPassPurchase.objects.filter(
            owner, provider_id=profile.user_id, business_cycle=account.business_cycle,
        )

        # Recheck the original login and profile after materializing the result.
        if (not profiles.filter(pk=profile.pk, user_id=profile.user_id).exists()
                or ClubAccountAuthentication().authenticate(request) is None
                or request.account.pk != account.pk or request.account.business_cycle != account.business_cycle
                or getattr(request.legacy_user, 'pk', None) != legacy_user_id):
            raise AuthenticationFailed('陪玩账号已变化，请重新登录')


class ProviderPassHistoryView(ProviderPassReadView):
    def get(self, request):
        with self.owner_purchases(request) as purchases:
            rows, next_before_id = _purchase_page(
                purchases.select_related('transaction', 'refund', 'point_redemption'), request.query_params.get('before_id'),
            )
            now = timezone.now()
            items = []
            for row in rows:
                units = row.transaction.coin_units_per_coin
                items.append({**pass_purchase_data(row, now=now, units=units), 'coin_units_per_coin': units})
        return Response({'code': 0, 'data': {'items': items, 'next_before_id': next_before_id}})


def _receipt_purchase(receipt, purchases, purchase_id, payload, account):
    body = receipt.response
    if not isinstance(body, dict) or type(body.get('code')) is not int or body['code'] != 0:
        return None
    data = body.get('data')
    if not isinstance(data, dict):
        return None
    if purchase_id is not None:
        refund_id = data.get('refund_id')
        if type(data.get('purchase_id')) is not int or data['purchase_id'] != purchase_id or type(refund_id) is not int:
            return None
        return purchases.filter(pk=purchase_id, refund__pk=refund_id, refund__account=account).values_list('pk', flat=True).first()

    # The original purchase receipt holds the then-active pass in its history.
    # Use its recorded purchase ID; never return that historical wallet or history as current.
    history = data.get('history')
    tier = data.get('active_tier')
    if (not isinstance(history, list) or not data.get('expires_at')
            or not isinstance(tier, str) or tier != str(payload.get('tier', '')).upper()):
        return None
    ids = [row['id'] for row in history if isinstance(row, dict) and type(row.get('id')) is int
           and row.get('tier') == tier and row.get('expires_at') == data['expires_at']
           and row.get('refunded', False) is False]  # Older purchase snapshots predate the refund field.
    if len(ids) != 1:
        return None
    return purchases.filter(pk=ids[0], tier=tier).values_list('pk', flat=True).first()


class ProviderPassReceiptView(ProviderPassReadView):
    def post(self, request):
        with self.owner_purchases(request) as purchases:
            original = request.data
            if not isinstance(original, dict):
                raise ValidationError('请提供原通行证请求')
            request_id = original.get('client_request_id')
            payload = original.get('payload')
            operation = original.get('operation')
            purchase_id = original.get('purchase_id')
            if (not isinstance(request_id, str) or not request_id or normalize_request_id(request_id) != request_id
                    or request_id.startswith(DERIVED_KEY_PREFIX) or not isinstance(payload, dict)
                    or payload.get('client_request_id') != request_id):
                raise ValidationError('请提供有效原请求号及完整原内容')
            path = request.path.removesuffix('resolve/')
            if operation == 'purchase' and 'purchase_id' not in original:
                scope = 'provider.pass'
            elif operation == 'refund' and type(purchase_id) is int and 0 < purchase_id < 2**63:
                scope = 'provider.pass.refund'
                path += f'{purchase_id}/refund/'
            else:
                raise ValidationError('请提供原操作及对应的通行证购买编号')

            receipt = IdempotencyKey.objects.filter(account=request.account, request_id=request_id).first()
            result = {'status': 'UNKNOWN', 'operation': operation, 'client_request_id': request_id}
            # A store database collation can match a differently cased request number.
            if receipt is not None and receipt.request_id == request_id:
                if ((receipt.scope and receipt.scope != scope) or
                        (receipt.request_fingerprint and receipt.request_fingerprint != fingerprint_for(path, payload))):
                    return Response({'code': 409, 'errorCode': 'REQUEST_ID_CONFLICT',
                                     'msg': '请求号与原操作或原内容不符，请核对原记录'}, status=409)
                if receipt.scope == scope and receipt.request_fingerprint:
                    owned_id = _receipt_purchase(receipt, purchases, purchase_id, payload, request.account)
                    if owned_id is not None:
                        result.update(status='COMMITTED', purchase_id=owned_id)
        return Response({'code': 0, 'data': result})
