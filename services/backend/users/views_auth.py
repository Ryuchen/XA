"""账号登录与刷新（用户名密码 / 微信授权），旧域模型直接映射。

从 users/views.py 按领域切出（第 14 轮）；import 路径由 users/views.py 保持不变。
"""

import json, urllib.request
from club_accounts.authentication import ClubAccountAuthenticationUnavailable
from club_accounts.tokens import refresh_account_access_token
from django.db import DatabaseError, InterfaceError
from .models import WechatPhoneLock
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

WECHAT_API_TIMEOUT = 5


class WechatLoginError(ValueError):
    def __init__(self, message, error_code='WECHAT_UNAVAILABLE', code=400):
        super().__init__(message)
        self.error_code = error_code
        self.code = code


def _lock_wechat_phone(phone):
    # Account rows cannot lock an as-yet-unowned phone. Both entry points must
    # acquire this stable row BEFORE account locks and hold it until commit.
    if phone:
        WechatPhoneLock.objects.get_or_create(phone=phone)
        WechatPhoneLock.objects.select_for_update().get(phone=phone)


def _wechat_http_get(url):
    with urllib.request.urlopen(url, timeout=WECHAT_API_TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8'))


class AccountLoginView(APIView):
    """陪玩端账号密码登录：仅服务 PROVIDER 角色。

    陪玩账号由客服在后台开户（见 console 的创建陪玩账号接口），此端点只负责校验登录，
    不再接收 role / bindCode，也不会改写既有账号角色。
    开发期 WECHAT_MOCK_LOGIN=True 时按用户名自动创建陪玩账号、不强校验密码；
    生产环境用 ClubAccount 密码哈希校验真实密码。
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    # 口令登录：爆破的首选目标，限流优先级最高。
    throttle_scope = 'login'

    def post(self, request):
        # Keep the old URL, but require the same password+SMS proof as the new flow.
        from .password_login import PasswordLoginView
        return PasswordLoginView().post(request)


class AccountRefreshView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        raw_refresh_token = request.data.get('refresh')
        if not raw_refresh_token:
            return Response({'code': 400, 'msg': '缺少 refresh token'})
        try:
            access_token = refresh_account_access_token(raw_refresh_token)
        except (DatabaseError, InterfaceError) as exc:
            raise ClubAccountAuthenticationUnavailable() from exc
        except TokenError:
            return Response(
                {'code': 401, 'msg': '登录已过期，请重新登录'},
                status=401,
            )
        return Response({'code': 0, 'data': {'token': access_token}})
