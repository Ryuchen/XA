# ADR 0007：后台视图按领域分模块，`console/views.py` 只做 re-export

- 状态：已采纳（2026-12-08，第 11-12 轮）
- 影响面：`console/views*.py`、`console/*.py` 里 `from console.views import ...` 的调用方、相关测试打桩目标

## 背景

`console/views.py` 装着后台全部接口：38 个类、7190 行，其中 `OrderViewSet` 单类 2676 行，
同时覆盖状态机、资金核对、转单、加购、售后。改一处后台逻辑，要在一个七千行文件里定位，
而且所有人都会改到这个文件，冲突和认知成本都高。

## 决策

1. **一个领域一个模块**：`views_orders.py`（订单）、`views_people.py`（账号/陪玩/封禁/评价/角色/审计）、
   `views_wallet.py`（钱包/报单/流水/提现）、`views_catalog.py`（服务项目与配置字典）、
   `views_growth.py`（券/公告/横幅/成就/签到）、`views_engagement.py`（试音/消息/会话）、
   `views_dashboard.py`（首页汇总）。
2. **`console/views.py` 保留为门面**：只有 `from .views_x import X` 的 re-export。原因不是审美，
   是仓库里 `views.py` 的 import 路径被十几个 app 的 `urls.py` 和测试引用；一次性改所有调用方
   的收益不抵风险。门面是「兼容层」，守卫限制它只能变短（≤120 行、不得出现类定义）。
3. **帮手跟随使用者**：只被一个模块用的模块级函数/常量放进那个模块；跨模块的才考虑公共模块。
   本轮没有出现跨模块帮手，所以没有新建 `view_helpers.py`。
4. **新增视图直接进领域模块**，不再加回 `views.py`；守卫会失败。

## 守卫

`config/test_architecture_baseline.py::TestConsoleViewsSplit`：

- `console/views.py` 不得包含 `class` 定义；
- 7 个领域模块里的每个类必须在 `console.views` 上重新导出（`getattr(facade, name) is 原对象`）；
- `console/views.py` ≤ 120 行。

## 后果与代价

- 好处：改某个领域只动一个文件；`views.py` 冲突降到接近零；每类行数从 7190 的巨型文件
  变成 200-1500 行的领域文件。
- 代价：多了一层 `views.py` re-export；测试里 `patch('console.views.<名字>')` 的要按「谁调用
  谁定义」改到领域模块，否则打桩静默失效。第 11-12 轮已把仓库里这类引用清零。
- 未做：`console/serializers.py`（2684 行）同样的问题还没拆，见任务池 A-05 的后续项。
