"""带 HTTP 状态与业务码的领域错误。

仓库里有十几个域内异常，构造方式一模一样：

    class SetupError(ValueError):
        def __init__(self, message, status=409, code='SETUP_UNAVAILABLE'):
            super().__init__(message)
            self.status, self.code = status, code

差别只在默认值和基类，于是被复制成十几个类。改一次默认口径要改十几处，多一处
漏改就是某个接口回了别的状态码。

这里把构造收成一处，默认值改成类属性——**仍然是每个域自己声明**，只是不再重复
写 `__init__`：

    class SetupError(DomainError, ValueError):
        status = 409
        code = 'SETUP_UNAVAILABLE'

注意 `code` 只在传了才落到实例上。只有 status、没有业务码的异常（例如
`OrderQueryError`）不要声明 `code`，这样 `getattr(exc, 'code', 默认值)` 的老写法
仍然拿得到默认值——给它们加一个 `code = None` 会静默改掉一批兜底分支。
"""


class DomainError(Exception):
    """领域异常的公共构造：消息 + 可选 HTTP 状态 + 可选业务码。"""

    status = 400

    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code