"""后端 JSON 响应外壳：错误体与「不回缓存」的响应，全后端只在这里定义。

为什么单独成模块：`{'code', 'errorCode', 'msg'}` 这个错误外壳在迁移前被手写了
326 处，「Content-Type/缓存头」也在 4 个文件里各抄了一份。外壳是**对外契约**，
前端按它解包；分散实现时，加一个字段或改一次头就得全仓库搜索，且容易漏。

约定（改动前先看 `test_api_envelope.py`）：

- 错误体固定是 `code`（HTTP 状态码）+ `errorCode`（大写下划线业务码）+ `msg`
  （给人看的中文提示），三者在字典里的顺序不影响前端，但不要改键名。
- 敏感接口一律 `Cache-Control: no-store` + `Pragma: no-cache`，由
  `json_response()` 统一设置，不要在视图里各写一遍。
"""
from rest_framework.response import Response

#: 错误体固定键。新增字段走 `error_payload(..., **extra)`，不要另起外壳。
ERROR_KEYS = ('code', 'errorCode', 'msg')


def error_payload(status, error_code, message, **extra):
    """错误体字典。`extra` 用于个别接口的附加字段（如 `data`、`receipt_id`）。"""
    payload = {'code': status, 'errorCode': error_code, 'msg': message}
    payload.update(extra)
    return payload


def error_response(status, error_code, message, **extra):
    """错误响应，自带不回缓存头。"""
    return json_response(error_payload(status, error_code, message, **extra), status)


def json_response(payload, status=200):
    """普通 JSON 响应：统一加不回缓存头。"""
    response = Response(payload, status=status)
    response['Cache-Control'] = 'no-store'
    response['Pragma'] = 'no-cache'
    return response


def fail(message, status=400, *, code):
    """业务失败响应。`code` 必须显式给出，避免抄错到别的模块的默认业务码。"""
    return Response(error_payload(status, code, message), status=status)

class NoStoreCacheMixin:
    """敏感视图统一不回缓存。

    以前有 7 个类各自重写一遍 `finalize_response`，只为加一行
    `Cache-Control: no-store`；少写一个就是从浏览器缓存里读到别人的数据。
    统一成混入后，`class Foo(NoStoreCacheMixin, APIView):` 即可。
    """

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response
