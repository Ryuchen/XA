"""Platform-account WeChat binding uses only the control database."""
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings
from django.db import DatabaseError, IntegrityError, InterfaceError, transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from .context import current_store
from .hosts import is_admin_host
from .models import (
    AdminLoginHandoff, PlatformAccount, PlatformAuditEvent, PlatformOtpCredential,
    PlatformWechatBindingIntent, PlatformWechatIdentity,
)
from .platform_auth import (
    IsPlatformAuthenticated, PlatformAuthentication, PlatformAuthError, _active_grant, account_for_token,
)
from common.api_envelope import error_from_status

BIND_PURPOSE = 'platform_bind'


class PlatformWechatBindingView(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [IsPlatformAuthenticated]
    throttle_scope = 'login'

    def get(self, request):
        if not is_admin_host(request.get_host()):
            return error_from_status(403, '请从统一管理后台访问')
        bound = PlatformWechatIdentity.objects.filter(account=request.platform_account).exists()
        return _result({'isWechatBound': bound})


def _result(data):
    response = Response({'code': 0, 'data': data})
    response['Cache-Control'] = 'no-store'
    return response


def _management_request(request):
    if not is_admin_host(request.get_host()) or current_store() is not None:
        raise PlatformAuthError('请从统一管理后台访问', status=403)


def _management_url(url):
    parts = urlsplit(url)
    return (is_admin_host(parts.netloc) and parts.username is None and parts.password is None
            and (parts.scheme == 'https' or (parts.scheme == 'http'
                 and (settings.DEBUG or parts.hostname in ('localhost', '127.0.0.1')))))


def _platform_session(request):
    _management_request(request)
    try:
        authentication = PlatformAuthentication().authenticate(request)
        if authentication is None:
            raise AuthenticationFailed()
        token = authentication[1]
        return token, UUID(str(token.get('session_id')))
    except (AuthenticationFailed, ValueError):
        raise PlatformAuthError('平台登录已失效，请重新登录', status=401) from None


def _poll_hash(session_id, secret):
    return hashlib.sha256(f'{session_id}:{secret}'.encode()).hexdigest()


def start_binding(request):
    from users import h5_login

    try:
        token, session_id = _platform_session(request)
        if any(key in request.data for key in ('store', 'store_slug', 'database_alias')):
            return h5_login.fail('平台微信绑定不接受门店路由参数')
        if not h5_login.configured() or not _management_url(h5_login.callback_url(request, 'admin')):
            return h5_login.fail('平台微信 H5 授权尚未配置', 503, 'WECHAT_H5_NOT_CONFIGURED')
        origin_header = request.headers.get('Origin')
        origin = h5_login.allowed_origin(request.data.get('return_origin') or origin_header, 'admin')
        if not _management_url(origin) or (origin_header and origin_header != origin):
            return h5_login.fail('平台微信授权须返回统一管理后台', 403)
        secret = secrets.token_urlsafe(32)
        with transaction.atomic(using='default'):
            account = PlatformAccount.objects.select_for_update().get(pk=request.platform_account.pk)
            account_for_token(token)
            if PlatformWechatIdentity.objects.filter(account=account).exists():
                return h5_login.fail('平台账号已有微信绑定', 409, 'ACCOUNT_CONFLICT')
            now = timezone.now()
            expires_at = min(now + timedelta(minutes=5), datetime.fromtimestamp(token['exp'], UTC))
            if expires_at <= now:
                return h5_login.fail('平台登录已失效，请重新登录', 401)
            handoff = AdminLoginHandoff.objects.create(purpose=BIND_PURPOSE, platform_account=account,
                poll_token_hash=_poll_hash(session_id, secret), expires_at=expires_at)
            PlatformWechatBindingIntent.objects.create(handoff=handoff, account=account,
                security_version=account.security_version)
        state_data = {'appid': settings.WECHAT_H5_APPID, 'auth_method': token['auth_method'],
                      'otp_version': token.get('otp_version')}
        payload = h5_login.start_payload(handoff, secret, request, 'admin', BIND_PURPOSE, origin, state_data=state_data)
        payload['expires_in'] = int((expires_at - now).total_seconds())
        return _result(payload)
    except PlatformAuthError as error:
        return h5_login.fail(str(error), error.status, error.code)
    except (TokenError, PlatformAccount.DoesNotExist):
        return h5_login.fail('平台登录已失效，请重新登录', 401)
    except ValueError as error:
        return h5_login.fail(str(error))
    except (DatabaseError, InterfaceError):
        return h5_login.fail('平台微信绑定暂不可用', 503)


def _binding_intent(handoff):
    if (handoff.purpose != BIND_PURPOSE or not handoff.platform_account_id or handoff.store_slug
            or handoff.expected_account_id is not None or handoff.confirmed_account_id is not None):
        raise ValueError('平台微信授权请求无效，请重新发起')
    return PlatformWechatBindingIntent.objects.select_related('account').get(
        handoff=handoff, account_id=handoff.platform_account_id)


def _check_binding_authority(account, intent, state_data):
    if not account.is_active or account.security_version != intent.security_version or not _active_grant(account):
        raise ValueError('平台账号或授权已变化，请重新登录')
    if state_data['auth_method'] == 'OTP':
        if not PlatformOtpCredential.objects.filter(account=account, version=state_data['otp_version']).exists():
            raise ValueError('平台验证器绑定已变化，请重新登录')
    elif state_data['auth_method'] != 'SMS' or not account.is_phone_verified:
        raise ValueError('平台登录已失效，请重新登录')


def _confirmed_binding(handoff):
    return PlatformWechatIdentity.objects.filter(account_id=handoff.platform_account_id,
        appid=settings.WECHAT_H5_APPID, openid=handoff.wechat_openid).exists()


def confirm_binding(request, state):
    from users import h5_login

    origin = ''
    try:
        _management_request(request)
        if state.get('audience') != 'admin' or state.get('store_slug') != '':
            raise ValueError('平台微信授权请求无效，请重新发起')
        return_origin = h5_login.allowed_origin(state['return_origin'], 'admin')
        if not _management_url(return_origin):
            raise ValueError('平台微信授权须返回统一管理后台')
        origin = return_origin
        state_data = state['platform_binding']
        if (not settings.PLATFORM_IDENTITY_ENABLED or not h5_login.configured()
                or state_data['appid'] != settings.WECHAT_H5_APPID):
            raise ValueError('平台微信授权渠道已变化或不可用，请重新发起')
        with transaction.atomic(using='default'):
            handoff = AdminLoginHandoff.objects.select_for_update().get(ticket=state['ticket'])
            intent = _binding_intent(handoff)
            if handoff.expires_at <= timezone.now():
                raise ValueError('平台微信授权请求已过期，请重新发起')
            _check_binding_authority(intent.account, intent, state_data)
            if handoff.confirmed_at:
                if not _confirmed_binding(handoff):
                    raise ValueError('平台微信绑定已变化，请重新登录')
                return h5_login.callback_page(origin, True, '')
            openid = h5_login.exchange_code(request.GET.get('code'))['openid']
            if not isinstance(openid, str) or not openid.strip() or len(openid) > 100:
                raise ValueError('微信授权凭证无效，请重新发起')
            # Only the handoff is locked during the remote exchange.
            account = PlatformAccount.objects.select_for_update().get(pk=intent.account_id)
            _check_binding_authority(account, intent, state_data)
            now = timezone.now()
            if handoff.expires_at <= now:
                raise ValueError('平台微信授权请求已过期，请重新发起')
            if PlatformWechatIdentity.objects.filter(account=account).exists():
                raise ValueError('平台账号已有微信绑定')
            PlatformWechatIdentity.objects.create(account=account, appid=state_data['appid'], openid=openid)
            handoff.wechat_openid = openid
            handoff.confirmed_at = now
            handoff.save(update_fields=['wechat_openid', 'confirmed_at'])
            PlatformAuditEvent.objects.create(account=account, action='auth.wechat_bound',
                target_type='platform_account', target_id=str(account.pk), detail={'handoff_id': str(handoff.pk)})
        return h5_login.callback_page(origin, True, '')
    except IntegrityError:
        return h5_login.callback_page(origin, False, '平台账号或此微信已有绑定')
    except (DatabaseError, InterfaceError, OSError):
        return h5_login.callback_page(origin, False, '平台微信绑定暂不可用，请稍后重试')
    except (KeyError, TypeError, AdminLoginHandoff.DoesNotExist, PlatformWechatBindingIntent.DoesNotExist,
            PlatformAccount.DoesNotExist):
        return h5_login.callback_page(origin, False, '平台微信授权请求无效，请重新发起')
    except ValueError as error:
        return h5_login.callback_page(origin, False, str(error))


def binding_status(request, handoff):
    from users import h5_login

    try:
        _, session_id = _platform_session(request)
        intent = _binding_intent(handoff)
        account = request.platform_account
        digest = _poll_hash(session_id, request.query_params.get('poll_token', ''))
        if (intent.account_id != account.pk or intent.security_version != account.security_version
                or not secrets.compare_digest(handoff.poll_token_hash, digest)):
            return h5_login.fail('无法核对原平台微信绑定请求', 403)
        if handoff.expires_at <= timezone.now():
            return _result({'status': 'EXPIRED'})
        if not handoff.confirmed_at:
            return _result({'status': 'PENDING'})
        if not _confirmed_binding(handoff):
            return h5_login.fail('平台微信绑定已变化', 409, 'ACCOUNT_CONFLICT')
        return _result({'status': 'CONFIRMED', 'isWechatBound': True})
    except PlatformAuthError as error:
        return h5_login.fail(str(error), error.status, error.code)
    except (ValueError, PlatformWechatBindingIntent.DoesNotExist):
        return h5_login.fail('平台微信授权请求无效，请重新发起')
    except (DatabaseError, InterfaceError):
        return h5_login.fail('平台微信绑定暂不可用', 503)
