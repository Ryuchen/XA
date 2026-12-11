# 架构治理基线与任务池

本目录存放 **XA #52（父项 #29）** 的仓库级只读架构盘点、任务池排序及后续按切片（Slice）收敛的治理台账。

> 口径说明：本目录仅用于工程结构治理与去重收敛规划，**不重定义业务规则，不另立产品或项目总进度口径**。业务与验收口径以 [PRD 总纲](../../prd/README.md)、[16-开发进度](../16-开发进度.md) 与 [32-业务开发与验收清单](../32-业务开发与验收清单.md) 为准；前期第 1–21 轮后端结构收口记录见 [topics/architecture/README.md](../topics/architecture/README.md) 与 [rounds-log.md](../topics/architecture/rounds-log.md)。

## 文档索引

| 文档 | 内容 | 基线 / 状态 |
| --- | --- | --- |
| [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) | **Batch 1 全仓只读架构盘点与优先任务池**：真实业务/数据/生产约束、架构与依赖地图、状态与数据所有权、重复实现与真实调用方盘点、技术选型与偏离清单、按「价值 × 安全性」排序的可独立验证切片任务池及待拍板项 | 基线 `767fa744`（相对 `develop@6f7337de`）· 已同步 Slice 1–12、`a1f288b8`（`#52 e738`）/ P1 `271d2331` / P2 预填 `d09360eb` / P2 `Operations.tsx` `0ff70ecd`（`msg_96b51fe64bff` / `#52 e783` + Chrome/Django `25/25` `#52 e776`）/ **成员设置 `#operation-birthday` 草稿窄修 `0605aa5d`（`msg_9799f5ff0603`，仅离线 DOM/Mock API 套件，另具 Chrome/Django `#52 e770`/`e780`）QA PASS**；已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / **`#52 e767`**，保留原始严格离线全量 SQLite FAIL 及与 `msg_ab8950b0be64` 对比；另与两对组合上独立预绑定补充 **`#52 e768`** 严格分列）；**在途合流 QA `a1f288b8 + 0605aa5d`（基于 `4265b51d`，已派发 `bot:共享研发·校验`，待最终回执）**；活跃 Slot 2 `xa-52-p3-catalog`（基于 `0605aa5d`，P3 `Catalog.tsx` 保持行为不变拆分：10 值 + 2 类型导出、`#52 e776` `16` 调用方、`/promotions` 与 `/service-items`，分离 `#52 e774` 玩法筛选缺陷）+ `#52 e775`（可丢弃玩法行为实证）、P4（`#52 e762` 单抽与独立 `#52 e781` 十连抽〔第十抽非积分保底，明确区分于累计保底〕）及 `#52 e784`（临时 VIP 预览测试，精确候选重跑仍待执行） |
| [02-progress-and-lineage.md](02-progress-and-lineage.md) | **Batch 2+ 推进台账与双谱系分支谱图**：严格区分**已通过独立 QA** 提交（后端至 `a1f288b8` + `#52 e738`/`e684`、前端至 **`0605aa5d`** + `msg_9799f5ff0603` + `#52 e770`/`e780`）与**在途/排队**项（在途合流 `a1f288b8 + 0605aa5d` @ `bot:共享研发·校验` 待终审回执、活跃 Slot 2 `xa-52-p3-catalog` 基于 `0605aa5d`、独立 `#52 e774` 玩法筛选缺陷、P4 `#52 e762` & 独立 `#52 e781` 十连抽〔第十抽非积分保底，明确区分于累计保底〕、临时 VIP 预览 `#52 e784`），单列已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`，对比 `msg_ab8950b0be64` / `#52 e751`，并与独立预绑定补充 `#52 e768` 严格分列）及 Owner 合入门禁 | 基于 `4265b51d` · 后端已验 `a1f288b8` / 前端已验 **`0605aa5d`**；`a1f288b8 + 271d2331` 合流已结单（`msg_5e06516a7c03` / `#52 e767`，`#52 e768` 预绑定补充独立分列）；`a1f288b8 + 0605aa5d` 已派发 `bot:共享研发·校验`（待最终回执）；Slot 2 `xa-52-p3-catalog` 活跃中 |
| [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md) | **12 域剩余范围审计与一次性隔离合流验证方案**：逐域盘点 #52 已验收敛成果（含 `a1f288b8`、P1 `271d2331`、P2 预填 `d09360eb`、P2 `Operations.tsx` `0ff70ecd` 与 **成员设置窄修 `0605aa5d` `msg_9799f5ff0603`**）、已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`，与 `#52 e768` 严格分列）、在途合流 `a1f288b8 + 0605aa5d`（`bot:共享研发·校验` 待最终回执）、活跃 Slot 2 `xa-52-p3-catalog`（保留 10 值 + 2 类型、`#52 e776` `16` 调用方、`/promotions` 与 `/service-items`，分离 `#52 e774`）、`#52 e775` 可丢弃玩法行为实证、P4（`#52 e762` 单抽与独立 `#52 e781` 十连抽〔第十抽非积分保底，明确区分于累计保底〕）、`#52 e784`（临时 VIP 预览测试，待精确候选重跑）与延后决策项 | `a1f288b8 + 271d2331` 终审 `msg_5e06516a7c03` / `#52 e767`（`#52 e768` 预绑定补充分列，原始全量门禁仍 FAIL）；`0605aa5d` 已 QA PASS；`a1f288b8 + 0605aa5d` 在途待回执（`bot:共享研发·校验`）；活跃 Slot 2 `xa-52-p3-catalog` → 排队 `#52 e774` / P4（`#52 e762`/`e781`） |
| [adr/0001-governance-guardrails-and-dual-lineage.md](adr/0001-governance-guardrails-and-dual-lineage.md) | **ADR 0001：架构治理快速守卫、字节兼容棘轮、零迁移深模块与双谱系隔离策略** | 2026-12-11 · 已采纳（本地候选谱系约束） |
| [adr/0002-frontend-loading-lifecycle-ownership.md](adr/0002-frontend-loading-lifecycle-ownership.md) | **ADR 0002：前端异步加载生命周期所有权下沉（`useLoad` 自稳态设计）** | 2026-12-11 · 已采纳（`f13bd87c` 独立 QA PASS） |
| [adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md) | **ADR 0003：管理端派单通知生命周期收窄策略与运行时循环依赖边界** | 2026-12-11 · 已采纳（`d2d13c81` 与 `4309c3b8` 均已独立 QA PASS） |

## 关联参考

- [目标架构设计](../../architecture/SAAS_TARGET_ARCHITECTURE.md) · [重构实施计划](../../architecture/REFACTORING_PLAN.md)
- [代码瘦身与类型收紧方案](../40-代码瘦身与类型收紧方案.md) · [试用主流程最小接口契约（v2）](../33-试用主流程最小接口契约.md)
- [后端模块分层守卫](../../../scripts/check_backend_layering.py) · [前端 Lint 基线脚本](../../../fronted/eslint-baseline.mjs)
