# 架构治理基线与任务池

本目录存放 **XA #52（父项 #29）** 的仓库级只读架构盘点、任务池排序及后续按切片（Slice）收敛的治理台账。

> 口径说明：本目录仅用于工程结构治理与去重收敛规划，**不重定义业务规则，不另立产品或项目总进度口径**。业务与验收口径以 [PRD 总纲](../../prd/README.md)、[16-开发进度](../16-开发进度.md) 与 [32-业务开发与验收清单](../32-业务开发与验收清单.md) 为准；前期第 1–21 轮后端结构收口记录见 [topics/architecture/README.md](../topics/architecture/README.md) 与 [rounds-log.md](../topics/architecture/rounds-log.md)。

## 文档索引

| 文档 | 内容 | 基线 / 状态 |
| --- | --- | --- |
| [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) | **Batch 1 全仓只读架构盘点与优先任务池**：真实业务/数据/生产约束、架构与依赖地图、状态与数据所有权、重复实现与真实调用方盘点、技术选型与偏离清单、按「价值 × 安全性」排序的可独立验证切片任务池及待拍板项 | 基线 `767fa744`（相对 `develop@6f7337de`）· 已同步 Slice 1–12、`a1f288b8`（`#52 e738`）/ P1 `271d2331` / P2 预填 `d09360eb` / **P2 `Operations.tsx` `0ff70ecd`（`msg_96b51fe64bff` / `#52 e783` + 独立 `#52 e776` `25/25`）QA PASS**、已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767-e768`，保留原始严格离线全量 SQLite 失败明细及与 `msg_ab8950b0be64` 对比）、活跃 Slot 2 `xa-52-member-settings-draft`（`ctx_3cef51443ac2`，`#52 e769/e770/e780`）、P3 `Catalog.tsx`（`#52 e773`/`e775`、`16` 调用方、`/promotions`）+ 独立玩法筛选积压（`#52 e774`）及 P4 抽奖实证（`#52 e762` 单抽与独立 `#52 e781` 十连抽） |
| [02-progress-and-lineage.md](02-progress-and-lineage.md) | **Batch 2+ 推进台账与双谱系分支谱图**：严格区分**已通过独立 QA** 提交（后端至 `a1f288b8` + `#52 e738`/`e684`、前端至 **`0ff70ecd`** + `msg_96b51fe64bff` / `#52 e783` + 独立 `#52 e776`）与**在途/排队**项（活跃 Slot 2 `xa-52-member-settings-draft` `ctx_3cef51443ac2` `#52 e769/e770/e780`、P3 `Catalog` `#52 e773-e775`、P4 `#52 e762` & 独立 `#52 e781`），单列已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767-e768`，对比前轮 `msg_ab8950b0be64` / `#52 e751`）及 Owner 合入门禁 | 基于 `4265b51d` · 后端已验 `a1f288b8` / 前端已验 **`0ff70ecd`**；`a1f288b8 + 271d2331` 合流 QA 已结单（`msg_5e06516a7c03` / `#52 e767-e768`，保留原始严格离线全量 SQLite FAIL）；Slot 2 `xa-52-member-settings-draft`（`ctx_3cef51443ac2`）活跃中 |
| [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md) | **12 域剩余范围审计与一次性隔离合流验证方案**：逐域盘点 #52 已验收敛成果（含 `a1f288b8` ASGI Redis 驱动、P1 `271d2331`、P2 预填 `d09360eb` 与 **P2 `Operations.tsx` `0ff70ecd` `msg_96b51fe64bff` / `#52 e783` + `#52 e776`**）、已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767-e768`，对比 `msg_ab8950b0be64`）、活跃 Slot 2 成员设置窄修（`xa-52-member-settings-draft` `ctx_3cef51443ac2`，`#52 e769/e770/e780`）、P3 `Catalog.tsx`（`#52 e773`/`e775`、`16` 调用方、`/promotions`）+ 独立玩法筛选积压（`#52 e774`）、P4 抽奖实证（`#52 e762` 单抽与独立 `#52 e781` 十连抽）与延后决策项 | `a1f288b8 + 271d2331` 合流终审 `msg_5e06516a7c03` / `#52 e767-e768`（含原始 SQLite FAIL）；P2 `0ff70ecd` 已 QA PASS；活跃 Slot 2 `xa-52-member-settings-draft` → 下轮合流（`a1f288b8` + 窄修后 FE 末端）；排队 P3（`#52 e773-e775`）→ P4（`#52 e762`/`e781`） |
| [adr/0001-governance-guardrails-and-dual-lineage.md](adr/0001-governance-guardrails-and-dual-lineage.md) | **ADR 0001：架构治理快速守卫、字节兼容棘轮、零迁移深模块与双谱系隔离策略** | 2026-12-11 · 已采纳（本地候选谱系约束） |
| [adr/0002-frontend-loading-lifecycle-ownership.md](adr/0002-frontend-loading-lifecycle-ownership.md) | **ADR 0002：前端异步加载生命周期所有权下沉（`useLoad` 自稳态设计）** | 2026-12-11 · 已采纳（`f13bd87c` 独立 QA PASS） |
| [adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md) | **ADR 0003：管理端派单通知生命周期收窄策略与运行时循环依赖边界** | 2026-12-11 · 已采纳（`d2d13c81` 与 `4309c3b8` 均已独立 QA PASS） |

## 关联参考

- [目标架构设计](../../architecture/SAAS_TARGET_ARCHITECTURE.md) · [重构实施计划](../../architecture/REFACTORING_PLAN.md)
- [代码瘦身与类型收紧方案](../40-代码瘦身与类型收紧方案.md) · [试用主流程最小接口契约（v2）](../33-试用主流程最小接口契约.md)
- [后端模块分层守卫](../../../scripts/check_backend_layering.py) · [前端 Lint 基线脚本](../../../fronted/eslint-baseline.mjs)
