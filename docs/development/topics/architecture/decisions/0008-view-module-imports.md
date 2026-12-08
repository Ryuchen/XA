# ADR 0008：视图模块在顶层导入，测试打桩打在消费方

- 状态：已采用
- 日期：2026-12-08
- 关联：A-09、第 15 轮

## 背景

`console/views.py`（拆分后是 `console/views_*.py`）和 `users/views.py` 里有大量函数内
`import`：拆开前 `console/views.py` 有 422 处，拆分后这些 import 跟着类散到各领域模块。
函数内导入的原始动机是避开跨 app 的循环导入，但它有代价：

- 依赖关系只在运行时才成立，`grep`、静态检查和阅读都看不出这个模块到底依赖谁；
- 同一个名字在多个方法里各导入一次，出现同名不同源时很难发现；
- 多了 300 多处 import，模块头部失去了「这个文件依赖什么」的概览。

## 决策

1. 视图领域模块（`console/views_*.py`、`users/views_*.py`）的依赖写在文件顶部；确需延后
   导入的（循环导入、可选依赖、测试专用替身）保留在函数内，但新写的导入必须放顶部。
2. 测试打桩打在**消费方**模块，即 `patch('console.views_wallet.post_recharge_assets')`，
   不再打源模块 `patch('wallet.recharge_posting.post_recharge_assets')`。顶层导入之后，
   源模块上的替身不会影响已经绑定的引用；打消费方才是「查名处」。
3. 打桩打源模块是「延迟绑定」的产物；它让测试替身能穿透所有调用方，但也让代码必须保持
   函数内导入。这个便利不值得留着。

## 取舍

- 好处：依赖一眼可见；同名不同源会立刻被 `ruff`（F811/F823）或导入检查抓出来；模块头部
  恢复成依赖清单。
- 代价：跨 app 的循环导入会更早暴露，需要在模块边界上解决，而不是靠延迟导入绕开；打桩
  要写清消费方，测试替身不再「全局生效」。
- `console/views_orders.py` 已从 258 处降到 15 处（第 16 轮）。剩下的 15 处集中在 6 个函数里，
  都是同一函数内同名不同源的 import：函数内 import 在运行时才绑定，静态分析判断不出实际
  走哪个分支，硬提会改变语义，所以保留在原处（详见第 16 轮记录）。
- `console/views_people.py`（47 处）保持原样：`console/test_closure_new_activity.py` 打的是源
  模块 `console.closure_recharge_accounts.account_create_closure_refusal`，靠延迟绑定生效。
  要清掉得先按本 ADR 把测试打桩改到消费方，属于下一轮的事。
