# ADR 0003：领域异常只保留一份构造

日期：2026-12-08
状态：已采纳

## 背景

仓库里有十几个域内异常，形状几乎一样：

```python
class SetupError(ValueError):
    def __init__(self, message, status=409, code='SETUP_UNAVAILABLE'):
        super().__init__(message)
        self.status, self.code = status, code
```

只有默认值和基类不同，于是被复制成十几个类：`SetupError`、`ClosureError`、
`GuaranteeError`、`RepaymentError`、`ClosureReturnError`、`AccountChangeError`、
`OrderQueryError`、`AddonSelectionError`、`AdminLoginError`、`PlatformAuthError`、
`CapacityConfigError`、`DepositConfigError`、`GrabConfigError`、`PointsConfigError`、
`PointsUsageChangeError`、`ReservationDeadlineConfigError`、
`RoomConfirmationConfigError`、`ClockConfigError`。

复制带来的不是美观问题，是口径问题：`__init__` 里那一行 `self.status, self.code = status, code`
被写错一次（元组赋值写反、漏掉 `super().__init__`、`status` 忘了设），
表现是某个接口回了错误的状态码而测试照样绿。

## 决策

新增 `services/backend/common/errors.py::DomainError`，构造只有一份：

```python
class DomainError(Exception):
    status = 400                       # 类属性：默认值仍由每个域自己声明

    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code
```

各域异常改为继承它，只声明默认值：

```python
class SetupError(DomainError, ValueError):
    status = 409
    code = 'SETUP_UNAVAILABLE'
```

保留原基类（`class X(DomainError, ValueError)`）是为了不破坏既有的
`except ValueError` 分支——本仓库有不少地方按 `ValueError` 兜底。

**`code` 故意没有类级默认值**：只有 HTTP 状态、没有业务码的异常（如
`OrderQueryError`）历史上根本没有 `code` 属性，调用点用
`getattr(exc, 'code', 默认业务码)` 兜底。如果基类给个 `code = None`，
`getattr` 会拿到 `None` 而不是默认值，一批兜底分支会静默失守。

## 不迁移的异常（形状确实不同）

- `stores/h5_contracts.py::H5ContractError`：继承 DRF 的 `APIException`，字段是
  `status_code`/`default_code`，走 DRF 异常处理链。
- `orders/h5_order_admission.py::H5OrderAdmissionDenied`：参数顺序是
  `(status_code, error_code, message)`。
- `stores/platform_store_payroll.py::StorePayrollError`：自己保存 `message`。
- `users/password_login.py::PasswordSmsError`：字段名是 `error_code` 不是 `code`。
- `integrations/wechatpay_gateway.py::WeChatPayResponseError`：没有 message，
  异常文案由 `(status, code)` 拼出，`(status, code)` 是位置参数。

这些不是「懒得改」，是语义不同：合并只会让调用点各自加 `if`。

## 迁移方式

AST 逐类改写：识别「类体只有一个 `__init__`，且其体为 `super().__init__(message)` +
`self.status ...`」的形状，把默认值提成类属性、基类加 `DomainError`。
本轮实际转换 18 个类，脚本先干跑核对目标清单再落盘（第一版脚本漏了
`console/points_usage.py` 这种「没有默认值」的类，生成了空类体，已回退重做）。

`PlatformAuthError` 原签名的位置顺序是 `(message, code, status)`，与其它域相反；
转换时把 4 处按位置传 `code` 的调用点改成关键字形式，统一成 `(message, status, code)`。

## 后果

- 默认状态码/业务码写在各域类上，一眼可见；改一次默认值只改一处。
- 新增域异常只需 3 行声明，不会再复制 `__init__`。
- 位置传参顺序统一：`(message, status, code)`；继续用关键字更稳。
- 没有自动化守卫：这个模式靠「重复函数体」自查，不单独加 lint 规则——基类存在
  后，新写一份 `__init__` 没有收益，评审时容易看出。

## 一致性规则（后续轮次遵守）

- 新增「带 HTTP 状态 + 业务码」的异常，继承 `DomainError`，默认值写类属性。
- 参数顺序固定 `(message, status=None, code=None)`；调用点优先用关键字。
- 字段名确实不同（如 `status_code`/`error_code`）就不要强行合并。