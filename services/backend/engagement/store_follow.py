"""Current-store follow state for one membership cycle."""
from django.db import DatabaseError, InterfaceError
from django.db.models import Count, F, Q
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from club_accounts.authentication import ClubAccountAuthentication, ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount
from club_accounts.tokens import account_for_claims
from console.pagination import ConsolePagination
from console.permissions import HasConsolePerm, IsConsoleUser
from stores.closure import closure_refusal_response
from stores.context import current_store
from stores.db import transaction
from wallet.models import IdempotencyKey
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id
from .db_conflict import api_lock_conflict
from .models import StoreFollow
from .views import IsBoss
from common.api_envelope import error_from_status


SCOPE = 'club.store-follow'


def _active_followers():
    return StoreFollow.objects.filter(
        unfollowed_at__isnull=True, account__account_type=ClubAccount.AccountType.BOSS,
        account__license_membership_active=True, account__business_cycle=F('business_cycle'),
    )


def _follow_status(account):
    counts = _active_followers().aggregate(
        followers_count=Count('pk'),
        personal_count=Count('pk', filter=Q(account_id=account.pk, business_cycle=account.business_cycle)),
    )
    return {'following': bool(counts['personal_count']), 'followers_count': counts['followers_count']}


def _store_for(request):
    store = current_store()
    if not store or request.account._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店账号')
    return store


def _result(data):
    return Response({'code': 0, 'data': data}, headers={'Cache-Control': 'no-store'})


def _conflict():
    return error_from_status(409, '请求编号已使用或老板账号周期已变化，请刷新后重试')


class BossStoreFollowView(APIView):
    permission_classes = [IsBoss]

    def get(self, request):
        _store_for(request)
        return _result(_follow_status(request.account))

    @api_lock_conflict
    @transaction.atomic
    def put(self, request):
        store = _store_for(request)
        if not isinstance(request.data, dict) or set(request.data) != {'following', 'client_request_id'}:
            raise ValidationError('请提交关注状态和请求编号')
        following, raw_key = request.data['following'], request.data['client_request_id']
        if type(following) is not bool:
            raise ValidationError('关注状态必须为布尔值')
        if not isinstance(raw_key, str) or not 1 <= len(raw_key.strip()) <= 64:
            raise ValidationError('请求编号须为 1 至 64 个字符')
        key = normalize_request_id(raw_key)
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')

        account = ClubAccount.objects.select_for_update().filter(pk=request.account.pk).first()
        if (not account or account.account_type != ClubAccount.AccountType.BOSS or not account.is_active
                or not account.can_login or not account.can_view):
            raise PermissionDenied('老板账号不可用')
        if not account.license_membership_active or account.business_cycle != request.account.business_cycle:
            return _conflict()
        # The login may have changed while this command waited for the account lock.
        if isinstance(request.successful_authenticator, ClubAccountAuthentication):
            try:
                account_for_claims(request.auth)
            except TokenError as exc:
                raise AuthenticationFailed(str(exc)) from exc
            except (DatabaseError, InterfaceError) as exc:
                raise ClubAccountAuthenticationUnavailable() from exc

        fingerprint = f'v1:{account.business_cycle}:{int(following)}'
        receipt = IdempotencyKey.objects.filter(account=account, request_id=key).first()
        if receipt:
            saved = receipt.response
            if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint
                    or not isinstance(saved, dict) or saved.get('following') is not following
                    or type(saved.get('followers_count')) is not int or saved['followers_count'] < 0):
                return _conflict()
            return _result({**saved, 'replayed': True})

        follow = StoreFollow.objects.filter(account=account, business_cycle=account.business_cycle).first()
        was_following = follow is not None and follow.unfollowed_at is None
        if following and not was_following:
            denied = closure_refusal_response(store)
            if denied is not None:
                if denied.status_code == 409:
                    denied.data['msg'] = '本店处于闭店公示或待结清阶段，暂不接受新增关注'
                return denied
        if not claim_idempotency_key(account=account, request_id=key, scope=SCOPE):
            return _conflict()
        if following and not was_following:
            now = timezone.now()
            if follow is None:
                StoreFollow.objects.create(account=account, business_cycle=account.business_cycle, followed_at=now)
            else:
                follow.followed_at, follow.unfollowed_at = now, None
                follow.save(update_fields=['followed_at', 'unfollowed_at'])
        if not following and was_following:
            follow.unfollowed_at = timezone.now()
            follow.save(update_fields=['unfollowed_at'])

        data = _follow_status(account)
        IdempotencyKey.objects.filter(account=account, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response=data,
        )
        return _result(data)


class StoreFollowersView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = 'store_follow:view'

    def get(self, request):
        _store_for(request)
        paginator = ConsolePagination()
        page = paginator.paginate_queryset(
            _active_followers().select_related('account').order_by('-followed_at', '-pk'), request, view=self,
        )
        response = paginator.get_paginated_response([
            {'account_id': row.account_id, 'account_no': row.account.account_no,
             'nickname': row.account.nickname, 'followed_at': row.followed_at.isoformat()}
            for row in page
        ])
        response['Cache-Control'] = 'no-store'
        return response
