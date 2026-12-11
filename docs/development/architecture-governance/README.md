# 架构治理基线与任务池

本目录存放 **XA #52（父项 #29）** 的仓库级只读架构盘点、任务池排序及后续按切片（Slice）收敛的治理台账。

> 口径说明：本目录仅用于工程结构治理与去重收敛规划，**不重定义业务规则，不另立产品或项目总进度口径**。业务与验收口径以 [PRD 总纲](../../prd/README.md)、[16-开发进度](../16-开发进度.md) 与 [32-业务开发与验收清单](../32-业务开发与验收清单.md) 为准；前期第 1–21 轮后端结构收口记录见 [topics/architecture/README.md](../topics/architecture/README.md) 与 [rounds-log.md](../topics/architecture/rounds-log.md)。

## 文档索引

| 文档 | 内容 | 基线 / 状态 |
| --- | --- | --- |
| [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) | **Batch 1 全仓只读架构盘点与优先任务池**：真实业务/数据/生产约束、架构与依赖地图、状态与数据所有权、重复实现与真实调用方盘点、技术选型与偏离清单、按「价值 × 安全性」排序的可独立验证切片任务池及待拍板项 | 基线 `767fa744`（相对 `develop@6f7337de`）· 已同步 Slice 1–12 及 `loading-lifecycle` 最终收官状态 |
| [02-progress-and-lineage.md](02-progress-and-lineage.md) | **Batch 2+ 推进台账与双谱系分支谱图**：明确隔离后端最终候选谱系（`Ryuchen/xa-52-contract-fixtures @ 45fad905`）与前端最终候选谱系（`Ryuchen/xa-52-loading-lifecycle @ f13bd87c`），记录精确提交 SHA、28/33 契约覆盖、阶段附证 `e585`、最新一次性合流预演 PASS（`msg_589c7af1548d`）、未验证边界及 Owner 合入门禁 | 基于 `4265b51d` · 双谱系最终末端均 `Done+QA`，最新合流预演 PASS（未合并/未推送） |
| [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md) | **12 域剩余范围审计与一次性隔离合流验证方案**：逐域盘点 #52 已收敛成果、守卫锁定、按耦合度/变更频率重排的剩余大页拆分顺序、28/33 契约与 5 项遗留政策假设、延后决策项（`D-01`..`D-09`）及最新 `45fad905 + f13bd87c` 合流预演实证 | 后端 `45fad905` + 前端 `f13bd87c` · 最终双末端合流预演 PASS |
| [adr/0001-governance-guardrails-and-dual-lineage.md](adr/0001-governance-guardrails-and-dual-lineage.md) | **ADR 0001：架构治理快速守卫、字节兼容棘轮、零迁移深模块与双谱系隔离策略** | 2026-12-11 · 已采纳（本地候选谱系约束） |
| [adr/0002-frontend-loading-lifecycle-ownership.md](adr/0002-frontend-loading-lifecycle-ownership.md) | **ADR 0002：前端异步加载生命周期所有权下沉（`useLoad` 自稳态设计）** | 2026-12-11 · 已采纳（`f13bd87c` 独立 QA PASS） |

## 关联参考

- [目标架构设计](../../architecture/SAAS_TARGET_ARCHITECTURE.md) · [重构实施计划](../../architecture/REFACTORING_PLAN.md)
- [代码瘦身与类型收紧方案](../40-代码瘦身与类型收紧方案.md) · [试用主流程最小接口契约（v2）](../33-试用主流程最小接口契约.md)
- [后端模块分层守卫](../../../scripts/check_backend_layering.py) · [前端 Lint 基线脚本](../../../fronted/eslint-baseline.mjs)
