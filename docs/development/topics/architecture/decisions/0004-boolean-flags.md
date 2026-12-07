# ADR 0004：开关（布尔）写法的唯一口径

- 状态：已采纳（2026-12-08，第 8 轮）
- 影响面：所有读查询串/请求体布尔开关的接口；`config/settings.py` 的环境变量布尔解析

## 背景

同一个开关，前端可能传 `1`、`'true'`、`'True'`、`true`（真布尔）甚至 `yes`。迁移前各视图
自己判，认的字面量互不相同：

- `console/views.py::_truthy`：`'1' / 'true' / 'yes'`（先 `str().lower()`）；
- `coupons/views.py`、`console/views.py` 三处：`('1', 'true', 'True')` 三个字面量，`'TRUE'` 都不认；
- `console/options.py`：`str(v).lower() in ('true', '1')`；
- `console/dictionaries.py`：只认 `('true','false','1','0')`，其余报「启用状态无效」；
- `config/settings.py::env_bool`：`strip().lower() in {'1','true','yes','on'}`，且**认不出时返回 False**，
  不管 `default` 是什么；
- `console/payroll_calculation.py::refund_accounting_enabled`：settings → 进程环境变量 →
  `..._INTERNAL_TESTING` 三层兜底，中间还有一份手写布尔解析。

后果：前端换个大小写筛选结果就变；同一类开关在「传错了要不要报错」上也各行其是。
外部只能看到结果，看不出哪套口径在生效。

## 决策

1. **字面量只在一处定义**：`services/backend/common/booleans.py` 的 `TRUE_TOKENS`
   (`1/true/yes/on`) 与 `FALSE_TOKENS` (`0/false/no/off`)，大小写不敏感。
2. **两档判断口径**（`common/params.py`）：
   - `truthy(value, default=False)`：宽松，认不出返回 `default`。用于「不传就是关」的开关。
   - `parse_flag(value)`：严格但**不抛错**，认不出返回 `None`，由调用方按自己的错误体形状报错。
3. **环境变量走同一份字面量**：`config/settings.py::env_bool` 调 `parse_token()`；变量没设置才用
   `default`，设置了但认不出（含空串）按「关」处理（与迁移前一致，避免拼错变量名把闸门打开）。
   布尔型配置项必须在 `config/settings.py` 显式定义，运行期只读 settings。
4. **禁新**：除 `common/booleans.py` 外，源码不许再出现 `in {'1'...`/`in ('1','true'...)` 对照表；
   不许再定义本地 `_truthy`/`_is_truthy`。由 `config/test_architecture_baseline.py` 双向看守。

## 被否决的方案

- **所有严格档统一抛一种错误体**：`console/dictionaries.py` 的非字段错误 `['启用状态无效']` 与
  `console/views.py::low_rating` 的字段错误 `{'low_rating': ...}` 都是既有契约，统一会改对外行为。
- **放宽/收紧字面量以「兼容全部门」**：`yes`/`on` 保留是因为前端与脚本里确实有用；但不再新增写法，
  新增必须先改 `common/booleans.py` 与本 ADR。
- **`env_bool` 认不出时用 `default`**：对默认开的闸门（如 `ORDER_TRAFFIC_ENABLED`）来说，把变量拼错
  会悄悄打开，语义比「按关处理」危险。

## 一致性规则

- 新接口若需要布尔开关：用 `truthy()`；需要「传错就报错」的用 `parse_flag()` 再用本接口的错误体报错。
- 新配置项若是布尔：在 `config/settings.py` 用 `env_bool()` 定义，业务代码只读 settings。
- 测试里打开闸门用 `override_settings(...)`，不要再引入 `*_INTERNAL_TESTING` 这类第二来源。
- 改字面量口径必须同时改 `common/test_params.py` 与本 ADR。