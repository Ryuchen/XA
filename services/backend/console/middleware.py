"""后台操作审计中间件：自动记录管理员对后台的写操作。

采集范围：路径以 API_ADMIN_PREFIX 开头、方法为写操作(POST/PUT/PATCH/DELETE)、
且响应状态 < 400 的请求。请求体中的敏感字段会被脱敏，合规正文只保留内容摘要后落库。
"""
import hashlib
import json

from .models import AdminAuditLog
from .permissions import is_console_account

WRITE_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}
API_ADMIN_PREFIX = '/api/admin/'
STORE_ADMIN_PREFIX = '/api/stores/manage/'
SENSITIVE_KEYS = {'license_code', 'licensecode', 'id_number', 'id_number_ciphertext', 'id_number_hash', 'id_front', 'id_back', 'deposit_proof', 'password', 'admin_password', 'adminpassword', 'old_password', 'new_password', 'token', 'refresh', 'secret',
                  'bot_token', 'bot_token_ciphertext', 'kook_bot_token', 'webhook', 'webhook_ciphertext','otpcode','otpchallenge','otpsecret','otpuri','otpqr','recoverycodes','otprecoverycodes'}
CONTENT_KEYS = {
    'name', 'display_name', 'introduction', 'rules', 'details_html',
}
MAX_BODY_CHARS = 4000


def _content_sha256(value):
    content = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
    )
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def _mask(value):
    if isinstance(value, dict):
        return {
            k: (
                '***' if k.lower() in SENSITIVE_KEYS
                else {'sha256': _content_sha256(v)} if k.lower() in CONTENT_KEYS
                else _mask(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_mask(v) for v in value]
    return value


def masked_audit_body(parsed):
    body = _mask(parsed) if isinstance(parsed, (dict, list)) else {}
    return {'_truncated': True} if len(json.dumps(body, ensure_ascii=False)) > MAX_BODY_CHARS else body


def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def _parse_resource(path):
    """从 /api/admin/orders/12/refund/ 解析出 resource=orders、object_id=12。"""
    if path.startswith(STORE_ADMIN_PREFIX):
        tail = path[len(STORE_ADMIN_PREFIX):].strip('/')
        return 'stores', tail[:64] if tail.isdigit() else ''
    tail = path[len(API_ADMIN_PREFIX):].strip('/')
    parts = tail.split('/') if tail else []
    resource = parts[0] if parts else ''
    object_id = parts[1] if len(parts) > 1 and parts[1].isdigit() else ''
    return resource[:100], object_id[:64]


class AdminAuditMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        method = request.method
        need_audit = (
            method in WRITE_METHODS
            and path.startswith((API_ADMIN_PREFIX, STORE_ADMIN_PREFIX))
        )
        # 在视图消费请求流之前缓存 body，避免响应阶段无法再读取
        raw_body = b''
        if need_audit:
            try:
                raw_body = request.body
            except Exception:
                raw_body = b''

        response = self.get_response(request)

        if need_audit and getattr(response, 'status_code', 500) < 400 and not getattr(request, '_business_audit_recorded', False):
            self._record(request, response, path, method, raw_body)
        return response

    @staticmethod
    def _record(request, response, path, method, raw_body):
        account = getattr(request, 'account', None)
        if not is_console_account(account):
            return
        body = {}
        if raw_body:
            try:
                parsed = json.loads(raw_body.decode('utf-8'))
                body = masked_audit_body(parsed)
            except (ValueError, UnicodeDecodeError):
                body = {}
        resource, object_id = _parse_resource(path)
        try:
            AdminAuditLog.objects.create(
                operator=getattr(request, 'legacy_user', None),
                operator_account=account,
                operator_name=(account.nickname or account.username)[:150],
                method=method,
                path=path[:255],
                resource=resource,
                object_id=object_id,
                request_body=body,
                status_code=response.status_code,
                ip=_client_ip(request),
            )
        except Exception:
            # 审计失败绝不阻断主流程
            pass
