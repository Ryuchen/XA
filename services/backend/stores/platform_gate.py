"""平台后台的管理口子：谁能进、被拒时回什么。

平台后台有一批只有「独立授权的平台超管」能用的接口（门店管理、License、
合规、工资……）。它们的判定条件本来一模一样，却在 6 个文件里各写了一遍：

    return is_admin_host(request.get_host()) and platform_may(request.platform_account, 'stores:manage')

一旦判定要加一条（比如再校验一次在线授权快照），就得记住去改 6 处；漏一处
就是某个入口还能被旧口径进。这里收成唯一实现。

用法两种：

- 视图类：`class FooView(PlatformAdminGateMixin, APIView)`，默认要 `stores:manage`；
  需要别的权限就用类属性 `gate_action = 'license:manage'`。被拒时 `self.denied()`
  给统一的 403 响应。
- 函数里临时判定：`can_access(request, 'salary:manage')`。

`denied_response()` 用带 `errorCode` 的三件套。仍在用两键 `{'code','msg'}` 的老接口
（门店域名、门店媒体）保持原样，只把判定换成 `can_access`：换响应体是改对外契约，
要单独确认，不在这一步顺手做。
"""
from common.api_envelope import error_response

from .hosts import is_admin_host
from .platform_permissions import platform_may

ADMIN_STORES_PERMISSION = 'stores:manage'
FORBIDDEN_MESSAGE = '需要平台超级管理员权限'


def allowed_for(account, request, action=ADMIN_STORES_PERMISSION):
    """账号已单独解析出来的场合（例如从 token 换出的 actor）用这个。"""
    return is_admin_host(request.get_host()) and platform_may(account, action)


def can_access(request, action=ADMIN_STORES_PERMISSION):
    """请求方是不是本域的独立授权平台超管，且具备 `action` 权限。"""
    return allowed_for(request.platform_account, request, action)


def denied_response():
    return error_response(403, 'PLATFORM_FORBIDDEN', FORBIDDEN_MESSAGE)


class PlatformAdminGateMixin:
    """平台后台视图的统一准入。子类可用 `gate_action` 换所需权限。"""

    gate_action = ADMIN_STORES_PERMISSION

    def allowed(self, request):
        return can_access(request, self.gate_action)

    def denied(self):
        return denied_response()