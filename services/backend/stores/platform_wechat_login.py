"""Use a confirmed management H5 handoff to issue one platform session."""
import hashlib
import secrets
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .hosts import is_admin_host
from .models import AdminLoginHandoff, PlatformAccount, PlatformAuditEvent, PlatformWechatIdentity
from .platform_auth import PlatformAuthError, _active_grant, issue_tokens
from .platform_wechat import _management_request, _management_url, _result


LOGIN_PURPOSE = 'admin_h5_login'
# These handoffs only direct the original browser to the appropriate password flow.
PASSWORD_STEPS = {
    'choose_identity': (409, 'ADMIN_IDENTITY_AMBIGUOUS', '当前微信关联多个后台身份，请使用账号密码登录并选择身份'),
    'choose_store': (409, 'ADMIN_STORE_AMBIGUOUS', '当前微信关联多个门店，请使用“门店标识/账号”完成密码登录'),
    'password_login': (403, 'ACCOUNT_UNAVAILABLE', '当前微信未绑定可登录的后台账号，请先使用账号密码登录并绑定本人微信'),
}


def _origin(scheme, authority):
    authority = authority.lower().removesuffix(':443' if scheme == 'https' else ':80')
    return f'{scheme}://{authority}'


def _request_origin(request):
    return _origin(request.scheme, request.get_host())


def _check_request(request):
    _management_request(request)
    if any(key in request.query_params for key in ('store', 'store_slug', 'database_alias')):
        raise PlatformAuthError('平台微信登录不接受门店路由参数')


def start_state(request, origin):
    from users import h5_login

    if not settings.PLATFORM_IDENTITY_ENABLED or not is_admin_host(request.get_host()):
        return None
    _check_request(request)
    origin_header = request.headers.get('Origin')
    if not _management_url(origin) or (origin_header and origin_header != origin):
        raise PlatformAuthError('平台微信授权须返回统一管理后台', status=403)
    if any(key in request.data for key in ('store', 'store_slug', 'database_alias')):
        raise PlatformAuthError('平台微信登录不接受门店路由参数')
    callback = urlsplit(h5_login.callback_url(request, 'admin'))
    if not _management_url(callback.geturl()) or not _management_url(_request_origin(request)):
        raise PlatformAuthError('平台微信 H5 授权尚未配置', status=503, code='WECHAT_H5_NOT_CONFIGURED')
    return {'callback_origin': _origin(callback.scheme, callback.netloc), 'appid': settings.WECHAT_H5_APPID}


def validate_callback(request, state):
    from users import h5_login

    _check_request(request)
    origin = h5_login.allowed_origin(state['return_origin'], 'admin')
    channel = state.get('platform_login')
    if (not settings.PLATFORM_IDENTITY_ENABLED or not h5_login.configured()
            or state.get('store_slug') != '' or not _management_url(origin) or not isinstance(channel, dict)
            or channel.get('callback_origin') != _request_origin(request)
            or channel.get('appid') != settings.WECHAT_H5_APPID):
        raise ValueError('平台微信授权请求已变化，请重新发起')
    return channel['appid']


def browser_hash(request, secret, origin):
    context = f'{_request_origin(request)}\n{origin}\n{settings.WECHAT_H5_APPID}\n{secret}'
    return hashlib.sha256(context.encode()).hexdigest()


def _poll_hash(request):
    from users import h5_login

    _check_request(request)
    if not settings.PLATFORM_IDENTITY_ENABLED or not h5_login.configured():
        raise PlatformAuthError('平台微信登录暂不可用', status=503, code='WECHAT_H5_NOT_CONFIGURED')
    origin = request.headers.get('Origin') or _request_origin(request)
    return browser_hash(request, request.query_params.get('poll_token', ''), origin)


def check_poll(request, handoff):
    if not secrets.compare_digest(_poll_hash(request), handoff.poll_token_hash):
        raise PlatformAuthError('无法核对原平台微信登录请求，请重新授权', status=403)


def matching_identity(appid, openid):
    if appid != settings.WECHAT_H5_APPID:
        raise ValueError('平台微信授权渠道已变化，请重新发起')
    if not isinstance(openid, str) or not openid.strip() or len(openid) > 100:
        raise ValueError('微信授权凭证无效，请重新发起')
    identity = PlatformWechatIdentity.objects.select_related('account').filter(
        appid=appid, openid=openid, account__is_active=True).first()
    if identity and (identity.appid, identity.openid) == (appid, openid) and _active_grant(identity.account):
        return identity
    return None


def _confirmed_poll_hash(handoff, poll_hash, account, identity):
    # Bind the browser's challenge to the account and binding versions observed at confirmation.
    proof = f'{handoff.pk}:{poll_hash}:{account.pk}:{account.security_version}:{identity.version}'
    return hashlib.sha256(proof.encode()).hexdigest()


def _confirm_login(handoff, identity):
    if handoff.store_slug or handoff.expected_account_id is not None or not handoff.poll_token_hash:
        raise ValueError('平台微信授权请求已失效，请重新发起')
    account = PlatformAccount.objects.select_for_update().filter(pk=identity.account_id, is_active=True).first()
    if not account or account.security_version != identity.account.security_version or not _active_grant(account):
        raise ValueError('平台账号、授权或微信绑定已变化，请重新登录')
    binding = PlatformWechatIdentity.objects.select_for_update().filter(pk=identity.pk, account=account).first()
    if not binding or (binding.appid, binding.openid, binding.version) != (
            identity.appid, identity.openid, identity.version):
        raise ValueError('平台账号、授权或微信绑定已变化，请重新登录')
    now = timezone.now()
    if handoff.expires_at <= now:
        raise ValueError('平台微信授权请求已过期，请重新发起')
    handoff.platform_account = account
    handoff.wechat_openid = identity.openid
    handoff.confirmed_at = now
    handoff.poll_token_hash = _confirmed_poll_hash(handoff, handoff.poll_token_hash, account, identity)
    handoff.save(update_fields=['platform_account', 'wechat_openid', 'confirmed_at', 'poll_token_hash'])


def finish_callback(handoff, identity, store_count, origin):
    from users.h5_login import callback_page

    if handoff.expires_at <= timezone.now():
        raise ValueError('平台微信授权请求已过期，请重新发起')
    if identity and not store_count:
        _confirm_login(handoff, identity)
        return callback_page(origin, True, '')
    if not identity and store_count == 1:
        return None  # The existing store login completes this handoff.
    if identity:
        handoff.purpose = 'choose_identity'
    elif store_count:
        handoff.purpose = 'choose_store'
    else:
        handoff.purpose = 'password_login'
    handoff.save(update_fields=['purpose'])
    return callback_page(origin, False, PASSWORD_STEPS[handoff.purpose][2])


def consume_login(request, ticket):
    from .platform_views import profile

    poll_hash = _poll_hash(request)
    with transaction.atomic(using='default'):
        handoff = AdminLoginHandoff.objects.select_for_update().get(ticket=ticket)
        if (handoff.purpose != LOGIN_PURPOSE or not handoff.platform_account_id or not handoff.confirmed_at
                or handoff.store_slug or handoff.expected_account_id is not None
                or handoff.confirmed_account_id is not None or not handoff.poll_token_hash):
            raise PlatformAuthError('平台微信登录请求已失效，请重新授权')
        account = PlatformAccount.objects.select_for_update().filter(pk=handoff.platform_account_id, is_active=True).first()
        if not account:
            raise PlatformAuthError('平台账号不可用，请重新登录', status=403)
        identity = PlatformWechatIdentity.objects.select_for_update().filter(account=account).first()
        if not identity or (identity.appid, identity.openid) != (settings.WECHAT_H5_APPID, handoff.wechat_openid):
            raise PlatformAuthError('平台微信绑定已变化，请重新登录', status=403)
        digest = _confirmed_poll_hash(handoff, poll_hash, account, identity)
        if not secrets.compare_digest(handoff.poll_token_hash, digest):
            raise PlatformAuthError('无法核对原平台微信登录请求，请重新授权', status=403)
        if handoff.expires_at <= timezone.now():
            return _result({'status': 'EXPIRED'})
        token, refresh = issue_tokens(account, 'WECHAT', identity.version)
        data = {'status': 'CONFIRMED', 'token': token, 'refresh': refresh, 'profile': profile(account)}
        handoff.poll_token_hash = ''
        handoff.save(update_fields=['poll_token_hash'])
        PlatformAuditEvent.objects.create(account=account, action='auth.wechat_login',
            target_type='platform_account', target_id=str(account.pk), detail={'handoff_id': str(handoff.pk)})
    return _result(data)
