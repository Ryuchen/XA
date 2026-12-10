# Batch 2+ 推进台账与双谱系分支谱图

> **台账元数据**
> - **父项 / 任务**：XA #52（父项 #29），承接 [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md)
> - **公共分叉基线**：`Ryuchen/xa-52-inventory @ 4265b51d70071344ae4feedaca34358d5f1d9bbe`
> - **当前文档槽位**：`Ryuchen/xa-52-governance-docs`（仅写入 `docs/development/architecture-governance/**`，本地提交，不跨线合并、不推送、不发 PR、不部署）
> - **关联决策**：[ADR 0001：架构治理快速守卫、字节兼容棘轮、零迁移深模块与双谱系隔离策略](adr/0001-governance-guardrails-and-dual-lineage.md)

> [!IMPORTANT]
> **双谱系隔离与合流门禁声明**：
> 1. 自 `4265b51d` 起，**后端候选谱系**与**前端候选谱系**在各自独立的本地分支串行推进，**尚未执行前后端合流（combined-branch）联调与联合验收**。
> 2. 任一分支上的**独立 QA 通过**仅证明该分支在其所属谱系基线上的局部正确性，**不等同于**前后端合流后的端到端验证通过。
> 3. 任何将双谱系合流、合并回基线、推送远端、提 PR 或部署的行为，均必须由 **Owner 单独审批** 后方可放行。

---

## 1. 公共根基与基线锚点

| 节点 | 分支 / 标识 | 完整提交 SHA | 说明与状态 |
| --- | --- | --- | --- |
| **共享上游主开发根** | `develop` / `origin/develop` | `6f7337deaa1607e1cdc412416f9df27925b0993e` | 保持未改；`Ryuchen/develop @ 68d83cad` 未触碰；`#38` 维持 `Canceled` 状态。 |
| **#51 本地待合并候选** | `Ryuchen/xa-51-base` | `767fa7445e8d4a05bf61065a8edf138575788283` | 在 `6f7337de` 之上新增 2 项后端双店试用流程与幂等测试（`+2 backend dual-store trial & idempotency tests`）；Base / UI / QA / Release 本地均 PASS，尚未合入 `develop`。 |
| **#52 Batch 1 只读盘点** | `Ryuchen/xa-52-inventory` | `4265b51d70071344ae4feedaca34358d5f1d9bbe` | 新增 2 份治理文档（`README.md` 与 `01-baseline-inventory-and-task-pool.md`），零业务代码或配置改动；为后续双谱系及本文档槽位的共同父基线。 |
| **#52 文档治理槽位** | `Ryuchen/xa-52-governance-docs` | 基于 `4265b51d` | 仅更新 `docs/development/architecture-governance/**`，与前端 `Slice 4+5(FE)` 及所有代码切片 100% 目录互斥。 |

---

## 2. 双谱系分支祖先图（Backend vs Frontend）

两条候选谱系共享同一上游祖先链 `6f7337de → 767fa744 → 4265b51d`，其后完全分叉、各自串行演进、互不包含对方提交：

```text
develop / origin/develop @ 6f7337deaa1607e1cdc412416f9df27925b0993e
  └── [xa-51-base] Ryuchen/xa-51-base @ 767fa7445e8d4a05bf61065a8edf138575788283
        └── [Batch 1] Ryuchen/xa-52-inventory @ 4265b51d70071344ae4feedaca34358d5f1d9bbe
              │
              ├─── [文档槽位] Ryuchen/xa-52-governance-docs (仅 docs/development/architecture-governance/**)
              │
              ├─── 【后端候选谱系 — 独立于前端谱系，未合流联测】
              │      └── [Slice 1] Ryuchen/xa-52-slice1-ci @ 81a171cf1f8ec976a41758f352554fcdfe57a4a5
              │            └── [Slice 8] Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a
              │                  └── [Slice 5(BE)+6] Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c
              │
              └─── 【前端候选谱系 — 独立于后端谱系，未合流联测】
                     └── [Slice 2] Ryuchen/xa-52-slice2-shared @ 3d5d0018d7fb1cb7b0ca2f158a674f35331569b4
                           └── [Slice 3] Ryuchen/xa-52-slice3-ui-dedup @ 3be85ff66c6bf65021ab26c2328f12126c0156d0
                                 └── [Slice 4+5(FE)] xa-52-slice4-5fe (进行中 · dispatch:ctx_9aff0d52544a)
```

| 谱系 | 完整祖先链（短 SHA） | 当前末端节点 | 是否合流联测 | 当前总体状态 |
| --- | --- | --- | --- | --- |
| **后端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 81a171cf → 50747124 → d79dd841` | `Ryuchen/xa-52-slice6-canonical @ d79dd841` | **否**（独立于前端谱系） | Slice 1、Slice 8 独立 QA PASS；Slice 5(BE)+6 Worker 自验通过，独立 QA 进行中 |
| **前端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 3d5d0018 → 3be85ff6 → Slice 4+5(FE)` | `xa-52-slice4-5fe`（基于 `3be85ff6`） | **否**（独立于后端谱系） | Slice 2、Slice 3 独立 QA PASS；Slice 4+5(FE) 进行中 |

---

## 3. 分切片详细台账（Slice Ledger）

### 3.1 后端候选谱系（Backend Candidate Lineage）

#### Backend-1：Slice 1 — CI 快速架构守卫门禁

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice1-ci @ 81a171cf1f8ec976a41758f352554fcdfe57a4a5` |
| **父提交（Base SHA）** | `4265b51d70071344ae4feedaca34358d5f1d9bbe`（`Ryuchen/xa-52-inventory`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与调用方处理** | `.github/workflows/ci.yml` 仅增加 `+4L` 阻断式步骤，将 `config.test_architecture_baseline` 纳入快速 `backend` job（无生产代码、无调用方迁移、无删除项、零迁移）。 |
| **备选方案与取舍** | 曾考虑直接清理 `scripts/known-failing-tests.txt`（1,053 条）后再放开 `backend-suite` 阻断，或继续把架构基线测试留在慢套件内；但慢套件耗时且带豁免基线，无法提供快速反馈。先以 4 行阻断步骤把结构守卫前移，风险最低且可立即生效（详见 [ADR 0001 §决策(a)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_4e79f3914fb1`）：`actionlint` 1.7.12 检查无告警；`23/23` 项测试在 **14.974s** 内全部通过；网络与写操作均被隔离拒绝。 |
| **剩余风险与未验证边界** | 仅在本地隔离环境验证工作流语法与测试执行，**远端 GitHub Actions runner 尚未验证**；`known-failing-tests.txt` 与其余非阻断 job 仍留归 D-06。 |
| **Owner 合入门禁** | 需与其余后端切片整体复核；若按单切片合入或随谱系合流，须在 GitHub Actions 真实 PR runner 上复核一次绿灯且经 Owner 批准。 |

#### Backend-2：Slice 8 — `site_messages/delivery.py` 通知投递深模块提取（零迁移）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a` |
| **父提交（Base SHA）** | `81a171cf1f8ec976a41758f352554fcdfe57a4a5`（`Ryuchen/xa-52-slice1-ci`） |
| **当前状态** | `Done+QA`（独立 QA PASS + 回环 LiveServer 补充复核 PASS） |
| **变更、调用方迁移与删减** | 合计改动 **42 个文件**（`+2721/-1623`，净计 `+1098 LOC`）：<br>1. 提取统一深模块 `services/backend/site_messages/delivery.py`（`276L`）及单元测试 `test_delivery.py`（`289L`）；<br>2. 新增 `38L` AST 守卫防止 `*_notice.py` 回退手写投递骨架；<br>3. 迁移 **39 个 `*_notice.py`**，**移除 39 份重复的 `transaction.atomic` + `notify` + `save` 投递骨架**，各模块仅保留来源校验与业务字段拼装；<br>4. **零数据库迁移**（保留 51 张通知表结构不变）。<br>*注*：总行数净增 `+1098` 来自新增 `276L` 深模块、`289L` 单测、`38L` AST 守卫以及 39 个 `*_notice.py` 的多行参数格式化（详见 [ADR 0001 §决策(c)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **备选方案与取舍** | 备选方案为同步合并 `site_messages/models.py` 的 51 张同构通知表及 27 条 Celery Beat 恢复任务，但涉及不可逆数据库迁移与全量恢复开关回归（已明确隔离为延后项 D-02）。选择零迁移深模块先统一行为与日志契约，风险可控。 |
| **验证与独立 QA 证据** | 1. 独立 QA **PASS**（`msg_555a9c050b07`，日志 `/tmp/xa-52-slice8-qa.JCcyYXhM`）：全量静态检查、零迁移校验与 `41+1` 项非 LiveServer 测试通过；<br>2. 补充仅限回环地址（loopback-only）的 LiveServer 重跑 **3/3 PASS**，耗时 **1.682s**（`msg_b6e854a2f8cb`，预绑定 `127.0.0.1:19178`，见 `loopback.log:569-581`）。 |
| **剩余风险与未验证边界** | **SQLite 环境下未验证 MySQL 行级锁（`select_for_update`）与真实并发投递竞争**；51 张同构表与 27 条恢复任务仍按 D-02 保持现状。 |
| **Owner 合入门禁** | 合流前须补充 MySQL 行锁/并发投递专项回归（`TestMySQL`），并由 Owner 审批合入与发布。 |

#### Backend-3：Slice 5(BE)+6 — `COIN_UNIT` 收口与 AST 规范摘要守卫

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c` |
| **父提交（Base SHA）** | `5074712411ddb5cecd2cecff3af5928683d7668a`（`Ryuchen/xa-52-slice8-notices`） |
| **当前状态** | `Done-QA-Pending`（Worker 自验通过，独立 QA 进行中） |
| **变更、调用方迁移与删减** | 合计改动 **34 个文件**（`+809/-142`）：<br>1. **Slice 5(BE)**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 中重复定义的 `COIN_UNIT` 统一收敛到 `wallet.money.LEGACY_COIN_UNITS`；<br>2. **Slice 6**：将 `scripts/check_canonical_digests.py` 从单行正则升级为 **AST 数据流守卫**，建立 **6 处显式例外棘轮**（对应 `DjangoJSONEncoder` 与腾讯云 TC3 线序等必须保留的专用编码）；<br>3. 将分布于 **28 个模块**的 **40 处**此前绕过单行守卫的拆行 `json.dumps` 摘要 / HMAC 调用迁移至 `common.canonical_json`（保持字节完全等价）；<br>4. 新增字节等价测试与 AST 守卫测试，**零数据库迁移**。 |
| **备选方案与取舍** | 备选方案包括：(1) 仅修补更复杂的正则（仍易被多行赋值或中间变量绕过）；(2) 强行把 6 处 `DjangoJSONEncoder` / TC3 线序一并改写为默认规范 JSON（会直接改变外部签名或历史凭证字节输出）。最终采纳 AST 流分析 + 6 处显式棘轮策略，并逐点以字节等价测试锁定历史指纹（详见 [ADR 0001 §决策(b)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | Worker 已执行自验：**175/175** 项测试通过、`ruff` 静态检查通过、各守卫脚本通过、零迁移确认；**独立 QA 尚在进行中（Pending）**。 |
| **剩余风险与未验证边界** | **独立 QA 尚未结单**；6 处棘轮例外需在后续长期评审中逐一核验不可误扩；同样未在 MySQL 实库与前端合流分支下联测。 |
| **Owner 合入门禁** | **硬阻塞**：必须等待独立 QA 明确给出 PASS 结论，再随后端谱系进入合流与 Owner 审批流程。 |

---

### 3.2 前端候选谱系（Frontend Candidate Lineage）

#### Frontend-1：Slice 2 — `fronted/shared` 纳入 TypeScript 与 ESLint 基线覆盖

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice2-shared @ 3d5d0018d7fb1cb7b0ca2f158a674f35331569b4` |
| **父提交（Base SHA）** | `4265b51d70071344ae4feedaca34358d5f1d9bbe`（`Ryuchen/xa-52-inventory`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **11 个文件**（`+93/-28`）：<br>1. 为 `fronted/shared` 补齐 `tsconfig.json`、`eslint.config.js` 与 `typecheck` 脚本；<br>2. 将 `'shared'` 纳入 `fronted/eslint-baseline.mjs` 与 `fronted/eslint-baseline.json` 基线覆盖范围；<br>3. 将 `shared` 内的 `no-explicit-any` 存量从 **20 收紧至 4**。 |
| **备选方案与取舍** | 备选方案为一次性清零全仓 `shared` 与三端全部 700+ 条 ESLint 存量问题；但一次性清零会跨端大面积触碰业务文件并混合大量异步行为改动。先补齐 `shared` 工具链盲区并将棘轮接入 `eslint-baseline`，保证后续切片可受控收敛。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_0ed5818cae3a`，日志 `/tmp/xa-52-slice2-qa.BlORfFPd`）：<br>- Typecheck：**4/4**（`admin`/`boss`/`provider`/`shared`）全部通过；<br>- ESLint：**702/704**（`admin`/`boss`/`provider` 存量未放松，基线严格受控）；<br>- 前端单测：**532/532** 通过；<br>- 构建：**3/3** 应用构建通过。 |
| **剩余风险与未验证边界** | **Node 22 CI 环境与真实浏览器运行尚未验证**；`shared` 仍留有 4 处受控 `any` 基线及三端存量 `no-floating-promises`。 |
| **Owner 合入门禁** | 需与后续前端切片一起通过合并后浏览器/CI 复核，并由 Owner 批准合流与推送。 |

#### Frontend-2：Slice 3 — 8 个同构 UI 基础组件收敛至 `fronted/shared/src/ui/`

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice3-ui-dedup @ 3be85ff66c6bf65021ab26c2328f12126c0156d0` |
| **父提交（Base SHA）** | `3d5d0018d7fb1cb7b0ca2f158a674f35331569b4`（`Ryuchen/xa-52-slice2-shared`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **86 个文件**（`+201/-883`，净减 **-682 LOC**）：<br>1. 将三端 SHA-256 逐字节相同的 **8 个 UI 基础组件**（`avatar`、`card`、`dialog-layout`、`label`、`progress`、`scroll-area`、`separator`、`skeleton`）迁入 `fronted/shared/src/ui/`；<br>2. **删除三端 24 个重复副本文件**；<br>3. 迁移 **56 个调用方文件**改从共享入口导入；<br>4. 在 `fronted/admin/src/index.css` 补充 `@source ../../shared/src`，确保 Tailwind 扫描共享组件类名；<br>5. 在 `fronted/shared/tests/ui-dedup.test.ts` 新增 **4 项去重防回归守卫**；<br>6. 同步收紧 ESLint 基线 **704 → 702**。 |
| **备选方案与取舍** | 备选方案为连同 `boss`/`provider` 间同构但与 `admin` 密度不同的其余 14 个 UI 组件一并迁入 `shared`；但 Batch 1 已判定 `admin` 桌面密度属真实差异，且 `boss`/`provider` 是否长期同源待产品确认（归 D-08）。先收口 100% 字节同构的 8 个组件最安全（详见 [ADR 0001 §决策(d)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_fb68563a3f67`，日志 `/tmp/xa-52-slice3-qa.nGRQvqdF`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint：**702/702** 通过；<br>- 前端单测：**536/536** 通过（含新增 4 项 `ui-dedup` 守卫）；<br>- 构建：**3/3** 应用构建通过，且对三端构建产物 CSS 校验 **121/121 Tailwind utilities 全部存在**。 |
| **剩余风险与未验证边界** | **真实浏览器交互渲染与 Node 22 CI 环境尚未验证**；其余 14 个 C 端共享 UI 组件留待 D-08 拍板。 |
| **Owner 合入门禁** | 需待 `Slice 4+5(FE)` 收尾及浏览器端到端冒烟/Node 22 CI 验证后，经 Owner 审批合入。 |

#### Frontend-3：Slice 4+5(FE) — `admin` 核心类型收紧、`@xa/money` 常量与单实例客户端（进行中）

| 台账项 | 记录内容 |
| --- | --- |
| **工作树 / 调度标识** | `xa-52-slice4-5fe`（`dispatch:ctx_9aff0d52544a`） |
| **父提交（Base SHA）** | `3be85ff66c6bf65021ab26c2328f12126c0156d0`（`Ryuchen/xa-52-slice3-ui-dedup`） |
| **当前状态** | `In-Progress`（与本文档槽位目录 100% 隔离并行中） |
| **规划改动范围** | 1. **Slice 4**：收紧 `fronted/admin/src/lib/auth.ts`、`format.ts`、`api/request.ts` 的 `any` 逃逸；<br>2. **Slice 5(FE)**：将 `LEGACY_AMOUNT_LIMIT` 收敛至 `@xa/money`，并将 `boss`、`provider` 内的多点 `createApiClient` 实例化收敛为单端单实例。 |
| **验证与未验证边界** | 尚在开发中，尚未提交与送审独立 QA；完成后需执行独立 QA、浏览器冒烟及与后端候选谱系的合流验证。 |
| **Owner 合入门禁** | 必须完成本地实现 + 独立 QA PASS + 前后端合流联测与 Owner 明确批准后才可合入/推送。 |

---

## 4. 合流、推送与发布总门禁清单（Owner Merge Gate）

在未满足下列全部条件前，**禁止**跨谱系合流、`git merge`、`git push`、提 PR 或执行部署：

1. **在途切片收尾与独立 QA 闭环**：
   - 后端 `Slice 5(BE)+6`（`d79dd841`）完成独立 QA 且结果为 PASS；
   - 前端 `Slice 4+5(FE)`（`xa-52-slice4-5fe`）完成本地提交并通过独立 QA。
2. **补齐当前未覆盖的验证边界**：
   - 后端补充 MySQL 实库行锁与并发投递回归（`TestMySQL` / `TestMulti`）及远端 GitHub Actions runner 复核；
   - 前端补充 Node 22 CI 环境跑通与三端真实浏览器冒烟检查。
3. **双谱系合流与联合验证（Combined-Branch Validation）**：
   - 将后端候选谱系、前端候选谱系以及本治理文档槽位在受控合流分支上对齐后，重跑全套后端（含 `test_architecture_baseline` / `check_canonical_digests.py` / `makemigrations --check --dry-run`）与全套前端（`verify:frontend` + 契约测试）联合验证。
4. **Owner 显式授权**：
   - 由仓库 Owner 复核台账与验证证据并明确批准后，再按 [AGENTS.md](../../../AGENTS.md#分支与合并) 流程执行合并与推送。
