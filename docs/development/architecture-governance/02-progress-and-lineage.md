# Batch 2+ 推进台账与双谱系分支谱图

> **台账元数据**
> - **父项 / 任务**：XA #52（父项 #29），承接 [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md)
> - **公共分叉基线**：`Ryuchen/xa-52-inventory @ 4265b51d70071344ae4feedaca34358d5f1d9bbe`
> - **当前文档槽位**：`Ryuchen/xa-52-governance-docs`（仅写入 `docs/development/architecture-governance/**`，本地提交，不跨线合并、不推送、不发 PR、不部署）
> - **关联文档**：[ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md) · [12 域剩余范围审计与合流验证方案](03-remaining-scope-and-combined-validation-plan.md)

> [!IMPORTANT]
> **双谱系隔离与合流门禁声明**：
> 1. 自 `4265b51d` 起，**后端候选谱系**与**前端候选谱系**在各自独立的本地分支串行推进，**尚未执行前后端合流（combined-branch）联调与联合验收**。
> 2. 任一分支上的**独立 QA 通过**仅证明该分支在其所属谱系基线上的局部正确性，**不等同于**前后端合流后的端到端验证通过。
> 3. 任何将双谱系合流、合并回基线、推送远端、提 PR 或部署的行为，均必须由 **Owner 单独审批** 后方可放行（隔离合流预演规程见 [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md)）。

---

## 1. 公共根基与基线锚点

| 节点 | 分支 / 标识 | 完整提交 SHA | 说明与状态 |
| --- | --- | --- | --- |
| **共享上游主开发根** | `develop` / `origin/develop` | `6f7337deaa1607e1cdc412416f9df27925b0993e` | 保持未改；`Ryuchen/develop @ 68d83cad` 未触碰；`#38` 维持 `Canceled` 状态。 |
| **#51 本地待合并候选** | `Ryuchen/xa-51-base` | `767fa7445e8d4a05bf61065a8edf138575788283` | 在 `6f7337de` 之上新增 2 项后端双店试用流程与幂等测试（`+2 backend dual-store trial & idempotency tests`）；Base / UI / QA / Release 本地均 PASS，尚未合入 `develop`。 |
| **#52 Batch 1 只读盘点** | `Ryuchen/xa-52-inventory` | `4265b51d70071344ae4feedaca34358d5f1d9bbe` | 新增 2 份治理文档（`README.md` 与 `01-baseline-inventory-and-task-pool.md`），零业务代码或配置改动；为后续双谱系及本文档槽位的共同父基线。 |
| **#52 文档治理槽位** | `Ryuchen/xa-52-governance-docs` | 基于 `4265b51d`（经 `34cd185e` 推进） | 仅更新 `docs/development/architecture-governance/**`，与全部代码切片 100% 目录互斥。 |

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
              ├─── 【后端候选谱系 — 已于 ba8a2961 全线 QA 闭环（日志审计零修改结单），独立于前端谱系，未合流联测】
              │      └── [Slice 1] Ryuchen/xa-52-slice1-ci @ 81a171cf1f8ec976a41758f352554fcdfe57a4a5
              │            └── [Slice 8] Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a
              │                  └── [Slice 5(BE)+6] Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c
              │                        └── [Slice 12] ba8a29614955d26df20bc22c5bef58f0df29b9e1 (后端末端 · Done+QA)
              │                              └── [Logging/Redaction Audit] xa-52-logging-audit @ ba8a2961 (dispatch:ctx_c49cacea9bbd · 0 代码改动，安全边界已记录并封板)
              │
              └─── 【前端候选谱系 — 已于 aa6548a4 完成本轮独立 QA 收官，独立于后端谱系（另已通过一次性导出合流预演）】
                     └── [Slice 2] Ryuchen/xa-52-slice2-shared @ 3d5d0018d7fb1cb7b0ca2f158a674f35331569b4
                           └── [Slice 3] Ryuchen/xa-52-slice3-ui-dedup @ 3be85ff66c6bf65021ab26c2328f12126c0156d0
                                 └── [Slice 4+5(FE)] 3e8f640ef642261f2564e2b57c1cec94a96297a4 (Done+QA)
                                       └── [Slice 7] 33f7f59bda7f6169ea58106a7485c0c367c8b8c2 (Done+QA · msg_6941b929d6bb)
                                             └── [Slice 10(boss+provider)] aa6548a48931aaf4731a552bb98bf8f50a2ab753 (前端末端 · Done+QA · msg_fe3c394f1934 §A)
```

| 谱系 | 完整祖先链（短 SHA） | 当前末端节点 | 是否合流联测 | 当前总体状态 |
| --- | --- | --- | --- | --- |
| **后端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 81a171cf → 50747124 → d79dd841 → ba8a2961` | `ba8a29614955d26df20bc22c5bef58f0df29b9e1`（Slice 12） | **未合并分支**（另已通过一次性导出合流预演） | **已于 `ba8a2961` 洁净收官**（Slice 1、8、5(BE)+6、12 均 `Done+QA`；日志/脱敏审计 `xa-52-logging-audit` 0 改动结单） |
| **前端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 3d5d0018 → 3be85ff6 → 3e8f640e → 33f7f59b → aa6548a4` | `aa6548a48931aaf4731a552bb98bf8f50a2ab753`（Slice 10 `boss`+`provider`） | **未合并分支**（另已通过一次性导出合流预演） | **已于 `aa6548a4` 完成本轮高价值低风险收官**（Slice 2、3、4+5(FE)、7、10(`boss`+`provider`) 均 `Done+QA`；Slice 9 与 Slice 11 保留在活跃待办中） |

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
| **精确验证命令与取舍** | 确切验证命令为：`python manage.py test config.test_architecture_baseline --settings=config.test_settings --noinput`。注意纯 `python -m unittest` 会因 Django 未初始化而报 **5 处 `AppRegistryNotReady` 错误**；同时 QA 实测耗时约 **15s（14.974s）**，因此本切片承诺为「~15s 快速阻断门禁」，而非「10s 内保证」。详见 [ADR 0001 §决策(a)](adr/0001-governance-guardrails-and-dual-lineage.md)。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_4e79f3914fb1`）：`actionlint` 1.7.12 检查无告警；`23/23` 项测试在 **14.974s** 内全部通过；网络与写操作均被隔离拒绝。 |
| **剩余风险与未验证边界** | 仅在本地隔离环境验证工作流语法与测试执行，**远端 GitHub Actions runner 尚未验证**；`known-failing-tests.txt` 与其余非阻断 job 仍留归 D-06。 |
| **Owner 合入门禁** | 已纳入后端完整谱系 `ba8a2961`；合流前需在远端 GitHub Actions PR runner 复核一次绿灯并经 Owner 批准。 |

#### Backend-2：Slice 8 — `site_messages/delivery.py` 通知投递深模块提取（零迁移）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a` |
| **父提交（Base SHA）** | `81a171cf1f8ec976a41758f352554fcdfe57a4a5`（`Ryuchen/xa-52-slice1-ci`） |
| **当前状态** | `Done+QA`（独立 QA PASS + 回环 LiveServer 补充复核 PASS） |
| **变更、调用方迁移与删减** | 合计改动 **42 个文件**（`+2721/-1623`，净计 `+1098 LOC`）：<br>1. 提取统一深模块 `services/backend/site_messages/delivery.py`（`276L`）及单元测试 `test_delivery.py`（`289L`）；<br>2. 新增 `38L` AST 守卫防止 `*_notice.py` 回退手写投递骨架；<br>3. 迁移 **39 个 `*_notice.py`**，**移除 39 份重复的 `transaction.atomic` + `notify` + `save` 投递骨架**，各模块仅保留来源校验与业务字段拼装；<br>4. **零数据库迁移**（保留 51 张通知表结构不变）。<br>*注*：总行数净增 `+1098` 来自新增 `276L` 深模块、`289L` 单测、`38L` AST 守卫以及 39 个 `*_notice.py` 的多行参数格式化（详见 [ADR 0001 §决策(c)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **备选方案与取舍** | 备选方案为同步合并 `site_messages/models.py` 的 51 张同构通知表及 27 条 Celery Beat 恢复任务，但涉及不可逆数据库迁移与全量恢复开关回归（已明确隔离为延后项 D-02）。选择零迁移深模块先统一行为与日志契约，风险可控。 |
| **验证与独立 QA 证据** | 1. 独立 QA **PASS**（`msg_555a9c050b07`，日志 `/tmp/xa-52-slice8-qa.JCcyYXhM`）：全量静态检查、零迁移校验与 `41+1` 项非 LiveServer 测试通过；<br>2. 补充仅限回环地址（loopback-only）的 LiveServer 重跑 **3/3 PASS**，耗时 **1.682s**（`msg_b6e854a2f8cb`，预绑定 `127.0.0.1:19178`，日志 `/tmp/xa-52-slice8-qa.JCcyYXhM/loopback.log:569-581`）。 |
| **剩余风险与未验证边界** | **SQLite 环境下未验证 MySQL 行级锁（`select_for_update`）与真实并发投递竞争**；51 张同构表与 27 条恢复任务仍按 D-02 保持现状。 |
| **Owner 合入门禁** | 合流前须补充 MySQL 行锁/并发投递专项回归（`TestMySQL`），并由 Owner 审批合入与发布。 |

#### Backend-3：Slice 5(BE)+6 — `COIN_UNIT` 收口与 AST 规范摘要守卫

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c` |
| **父提交（Base SHA）** | `5074712411ddb5cecd2cecff3af5928683d7668a`（`Ryuchen/xa-52-slice8-notices`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **34 个文件**（`+809/-142`）：<br>1. **Slice 5(BE)**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 中重复定义的 `COIN_UNIT` 统一收敛到 `wallet.money.LEGACY_COIN_UNITS`；<br>2. **Slice 6**：将 `scripts/check_canonical_digests.py` 从单行正则升级为 **AST 数据流守卫**，建立 **6 处显式例外棘轮**（对应 `DjangoJSONEncoder` 与腾讯云 TC3 线序等必须保留的专用编码）；<br>3. 将分布于 **28 个模块**的 **40 处**此前绕过单行守卫的拆行 `json.dumps` 摘要 / HMAC 调用迁移至 `common.canonical_json`（保持字节完全等价）；<br>4. 新增字节等价测试与 AST 守卫测试，**零数据库迁移**。 |
| **备选方案与取舍** | 备选方案包括：(1) 仅修补更复杂的正则（仍易被多行赋值或中间变量绕过）；(2) 强行把 6 处 `DjangoJSONEncoder` / TC3 线序一并改写为默认规范 JSON（会直接改变外部签名或历史凭证字节输出）。最终采纳 AST 流分析 + 6 处显式棘轮策略，并逐点以字节等价测试锁定历史指纹（详见 [ADR 0001 §决策(b)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_0794def5d477`，日志 `/tmp/xa-52-slice6-qa.jrSliMD0`）：<br>- 摘要守卫：**0 违例**（`40` 处迁移 + `6` 处棘轮）；<br>- 模块分层守卫：**127/127** 通过；<br>- `ruff` 检查：**34/34** 文件通过；<br>- 迁移检查：双端 `makemigrations --check --dry-run` 均干净；<br>- 定向单测：**63/63** 项在 **15.588s** 内通过（此前 Worker 侧自验 175/175 亦通过）。 |
| **剩余风险与未验证边界** | 6 处棘轮例外需在长期评审中守住只减不增边界；尚未在 MySQL 实库及与前端谱系合流分支下联测。 |
| **Owner 合入门禁** | 独立 QA 已结单 PASS；需随后端完整谱系 `ba8a2961` 进入隔离合流预演并由 Owner 审批。 |

#### Backend-4：Slice 12 — `config/*settings*.py` 测试配置继承链收口（后端谱系末端）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `ba8a29614955d26df20bc22c5bef58f0df29b9e1` |
| **父提交（Base SHA）** | `d79dd841fdf0ff85aab2cea3c661e35e54571a0c`（`Ryuchen/xa-52-slice6-canonical`） |
| **当前状态** | `Done+QA`（独立 QA PASS；后端候选谱系到此全部 QA 闭环） |
| **变更、调用方迁移与删减** | 合计改动 **27 个文件**（`+464/-204`）：将碎片化的 `*settings*.py` 测试配置继承链收敛为共享基类/参数化组合，同时完整保留 **39/39** 个历史 settings 模块导入路径兼容，并扩展守卫防止新增纯克隆微调配置文件；清理 3 个 beat settings 文件内部的临时变量 `PRODUCTION_SCHEDULE`（经全仓排查为 `0` 外部调用方）。 |
| **备选方案与取舍** | 备选方案为直接删除 39 个旧 `*settings*.py` 入口路径并强改所有测试脚本与命令；但那样会破坏现有测试命令和 CI/脚本引用。选择先收口共享基类与守卫、同时保持 39/39 旧模块名解析等价，实现零破坏平滑收敛。 |
| **验证与独立 QA 证据** | 1. 独立 QA **PASS**（`msg_a0124cf61795`，日志 `/tmp/xa-52-slice12-qa.910wD47W`）：<br>- 定向测试：**70/70** 项在 **22.712s** 内通过；<br>- 迁移检查：双端 `makemigrations` 均干净；<br>- 静态与守卫：`ruff` **27/27** 通过、分层守卫 **127/127** 通过、规范摘要守卫干净；<br>- 有效配置等价性核验：**39/39** 个历史 settings 模块全部解析成功，其中 **38/39** 与 `d79dd841` 相比**有效配置值为零差异**，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 存在预期路径差异。<br>2. **等价复核补充报告（`msg_6f731fcc4e06`）**：跨 **37 个模块**执行 **74 对**成对配置比对，**0 导入失败**，**100% 保留配置值与 `CELERY_BEAT_SCHEDULE` 完全等价**；确认 `PRODUCTION_SCHEDULE` 全仓 **0 外部调用方**（仅为 3 个 beat settings 文件内部临时变量，属于可接受的良性清理）。 |
| **剩余风险与未验证边界** | **实库 MySQL、Redis 及完整容器套件尚未在该分支上实测**；仍未与前端谱系合流联测。 |
| **Owner 合入门禁** | 后端候选谱系已于 `ba8a2961` 闭环；进入正式合流前须补齐合流预演、MySQL/Redis/容器验证并获 Owner 批准。 |

#### Backend-5（只读审计结单）：后端日志与敏感链接脱敏专项审计（零改动关闭）

| 台账项 | 记录内容 |
| --- | --- |
| **工作树 / 调度标识** | `xa-52-logging-audit @ ba8a2961`（`dispatch:ctx_c49cacea9bbd`，**0 代码改动**） |
| **审计范围** | `common/logging_utils.py`、`config/settings.py` `LOGGING` 配置、`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py`，以及全仓 `assertLogs` 测试与日志采集器契约。 |
| **核查结论** | **确认零代码改动洁净结单（Clean No-Edit Determination）**：<br>1. 涉事位置发出的是非资金（non-money）`WARNING`/`ERROR` 诊断日志，使用模块 `__name__` logger，且已被 `assertLogs` 单测与采集器 schema 契约严格锁定；<br>2. 全局 `PlainLogFormatter` 与 `JsonLogFormatter` 均已自动对输出应用 `redact_sensitive_urls` 脱敏。<br>因此，**在未定义新的非资金结构化日志契约并迁移 `assertLogs` 测试之前，不存在等价的安全收敛空间**；该项延后处理，后端谱系洁净停靠在 `ba8a29614955d26df20bc22c5bef58f0df29b9e1`。 |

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
| **变更、调用方迁移与删减** | 合计改动 **86 个文件**（`+201/-883`，实测净减 **-682 LOC**）：<br>1. 将三端 SHA-256 逐字节相同的 **8 个 UI 基础组件**（`avatar`、`card`、`dialog-layout`、`label`、`progress`、`scroll-area`、`separator`、`skeleton`）迁入 `fronted/shared/src/ui/`；<br>2. **删除三端 24 个重复副本文件**；<br>3. 迁移 **56 个调用方文件**改从共享入口导入；<br>4. 在 `fronted/admin/src/index.css` 补充 `@source ../../shared/src`，确保 Tailwind 扫描共享组件类名；<br>5. 在 `fronted/shared/tests/ui-dedup.test.ts` 新增 **4 项去重防回归守卫**；<br>6. 同步收紧 ESLint 基线 **704 → 702**。 |
| **备选方案与取舍** | 备选方案为连同 `boss`/`provider` 间同构但与 `admin` 密度不同的其余 14 个 UI 组件一并迁入 `shared`；但 Batch 1 已判定 `admin` 桌面密度属真实差异，且 `boss`/`provider` 是否长期同源待产品确认（归 D-08）。先收口 100% 字节同构的 8 个组件最安全（详见 [ADR 0001 §决策(d)](adr/0001-governance-guardrails-and-dual-lineage.md)）。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_fb68563a3f67`，日志 `/tmp/xa-52-slice3-qa.nGRQvqdF`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint：**702/702** 通过；<br>- 前端单测：**536/536** 通过（含新增 4 项 `ui-dedup` 守卫）；<br>- 构建：**3/3** 应用构建通过，且对三端构建产物 CSS 校验 **121/121 Tailwind utilities 全部存在**。 |
| **剩余风险与未验证边界** | **真实浏览器交互渲染与 Node 22 CI 环境尚未验证**；其余 14 个 C 端共享 UI 组件留待 D-08 拍板。 |
| **Owner 合入门禁** | 需待前端谱系收尾及浏览器端到端冒烟/Node 22 CI 验证后，经 Owner 审批合入。 |

#### Frontend-3：Slice 4+5(FE) — `admin` 核心类型收紧、`@xa/money` 常量与单实例客户端

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `3e8f640ef642261f2564e2b57c1cec94a96297a4` |
| **父提交（Base SHA）** | `3be85ff66c6bf65021ab26c2328f12126c0156d0`（`Ryuchen/xa-52-slice3-ui-dedup`） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更、调用方迁移与删减** | 合计改动 **46 个文件**（`+292/-178`）：<br>1. **Slice 4**：收紧 `fronted/admin/src/lib/auth.ts`、`format.ts`、`api/request.ts` 的 `any` 逃逸；<br>2. **Slice 5(FE)**：将 `LEGACY_AMOUNT_LIMIT` 统一收敛至 `@xa/money`（附 8 项边界校验），并将 `boss`（`4→1`）与 `provider`（`3→1`）内的多点 `createApiClient` 实例化收敛为单端单实例（附单实例守卫测试）。 |
| **备选方案与取舍** | 备选方案为同步强改全仓 `admin` 其余 118 处 `any` 与 6 处专用原生 `fetch()`（如 CSV 导出流与签名媒体）；但专用流/域隔离属真实差异，一次性清零全仓 `any` 改动面过大。先切断核心 `auth`/`format`/`request` 传染源与客户端多实例分散最稳妥。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_9e7f08cc6e98`，日志 `/tmp/xa-52-slice45fe-qa.tp45gyvt`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint 基线收紧 **702 → 692**（其中 `admin` `no-explicit-any` **128 → 118**）；<br>- 前端单测：**539/539** 通过（含 `boss` `4→1` 与 `provider` `3→1` 单例守卫、`LEGACY_AMOUNT_LIMIT` 与 8 项边界校验）；<br>- 构建：**3/3** 应用构建通过。 |
| **剩余风险与未验证边界** | **真实浏览器与 Node 22 CI 尚未验证**；`admin` 仍余 `118` 处 `no-explicit-any` 与待清理的 `no-floating-promises`。 |
| **Owner 合入门禁** | 需与后续 `Slice 7` / `Slice 10` 及合流预演一并复核，由 Owner 批准合入。 |

#### Frontend-4：Slice 7 — `boss`/`provider` 双份加购退款范围与提议组件收敛

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `xa-52-slice7-addon-refund @ 33f7f59bda7f6169ea58106a7485c0c367c8b8c2`（基于初版 `820eaf88` 跟进收口完成） |
| **父提交（Base SHA）** | `3e8f640ef642261f2564e2b57c1cec94a96297a4`（Slice 4+5(FE)） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 相比基线累计净减 **-566 LOC**：<br>1. 正式退役被替代的 `fronted/shared/src/addon-refund-decision.ts`；<br>2. 将 **12 条**原 `addon-refund-decision.test.ts` 测试迁移至权威实现 `addon-refund-scope.ts` 并附删除防回退守卫；<br>3. ESLint 基线由 `692` 压至 `662`。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_6941b929d6bb`，日志 `/tmp/xa-52-slice7-qa.guMMWJf0`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint：**662/662** 通过（`692 → 662`）；<br>- 前端单测：**543/543** 通过（其中 **87/87** 定向测试含 `12` 条迁移用例 + `60` 项范围测试 + `15` 项组件测试）；<br>- 构建：**3/3** 应用构建通过；<br>- 角色差分校验：**12/12** 场景（`6 boss + 6 provider`）与原实现输出一致，且确认 `addon-refund-decision.ts` 退役并受删除守卫保护。 |
| **剩余风险与未验证边界** | **真实浏览器与 Node 22 CI 尚未验证**。 |
| **Owner 合入门禁** | 已随前端完整谱系 `aa6548a4` 通过独立 QA 及一次性导出合流预演，待 Owner 审批合并与推送。 |

#### Frontend-5：Slice 10 — `boss` + `provider` `no-floating-promises` 清零（前端谱系末端）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `aa6548a48931aaf4731a552bb98bf8f50a2ab753` |
| **父提交（Base SHA）** | `33f7f59bda7f6169ea58106a7485c0c367c8b8c2`（Slice 7） |
| **当前状态** | `Done+QA`（独立 QA PASS；前端候选谱系本轮收官末端） |
| **变更与收敛范围** | 合计改动 **11 个文件**（`+27/-29`）：<br>1. `boss` 存量 `no-floating-promises` **23 → 0**；<br>2. `provider` 存量 `no-floating-promises` **4 → 0**；<br>3. 同步收紧全仓 ESLint 基线 **662 → 635**，**0 处新增 `eslint-disable`**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_fe3c394f1934` Section A，日志 `/tmp/xa-52-slice10-qa.zpKxxBir`）：<br>- Typecheck：**4/4** 通过；<br>- ESLint：**635/635** 通过（`662 → 635`，`0 eslint-disable`）；<br>- 前端单测：**543/543** 通过；<br>- 构建：**3/3** 应用构建通过。 |
| **剩余风险与未验证边界** | **真实浏览器与 Node 22 CI 尚未验证**；`admin`（237 条 `no-floating-promises`）以及 **Slice 9**（前端订单状态枚举联合类型）、**Slice 11**（高价值页面拆 Tab）保留在活跃待办队列，待后续排期批次推进。 |
| **Owner 合入门禁** | 前端谱系已于 `aa6548a4` 闭环并完成一次性导出合流预演，待补齐真实浏览器/Node 22 CI 及 Owner 审批后方可合并与推送。 |

---

## 4. 一次性零引用变更合流预演实证（与第 3 节单分支 QA 严格分列）

> [!NOTE]
> 本节记录的是在**临时导出目录**上对「后端谱系末端 + 前端谱系末端」进行的**合流预演验证**（`msg_fe3c394f1934` Section B），与第 3 节各自独立分支 QA 严格分开记账；预演未修改任何仓库分支或 Git 引用。

| 核查维度 | 实测结果与完整证据（`msg_fe3c394f1934` Section B · `/tmp/xa-52-combined-evidence.ZLLJXw`） |
| --- | --- |
| **合流锚点** | `BASE_SHA = 4265b51d70071344ae4feedaca34358d5f1d9bbe`；`BACKEND_TIP = ba8a29614955d26df20bc22c5bef58f0df29b9e1`；`FRONTEND_TIP = aa6548a48931aaf4731a552bb98bf8f50a2ab753`。 |
| **路径互斥与快照一致性** | `comm -12` 比对返回 **0 个重叠路径**（后端改动 101 路径、前端改动 131 路径，含重命名两侧均无重叠）；临时目录内 **5,044/5,044** 个受控 blob 与文件权限模式与源树完全一致。 |
| **后端合并检查（全部 PASS，exit 0）** | - 规范摘要守卫：**0 违例**（保留 6 处显式棘轮例外）；<br>- 模块分层守卫：**127/127** 通过；<br>- `ruff` 检查：**0 告警**；<br>- 迁移检查：双端 `makemigrations --dry-run` **0 新增变更**；<br>- 定向后端治理单测：**115/115** 项在 **16.246s** 内通过。 |
| **前端合并检查（全部 PASS，exit 0）** | - Typecheck：**4/4** 通过；<br>- ESLint：**635/635** 通过；<br>- 前端单测：**543/543** 通过；<br>- 生产构建：**3/3** 应用构建通过，且每端构建产物 CSS 均包含全部 **121/121** 个共享 UI Tailwind 选择器；<br>- *跳过项明确标注*：**33 项**依赖实库夹具的 `scripts/fronted-*-contracts.test.mjs` 因未注入 live fixtures 而跳过。 |
| **现场清理与零引用污染确认** | 临时快照目录已删除；前后核对仓库全部 **48 个 Git 引用（refs）**、**16 个工作树（worktree）注册项**及干净的源工作树均**零变更**。 |
| **仍未验证的边界（显式保留）** | 1. MySQL / Redis / 容器套件与 MySQL 行级锁（`select_for_update`）并发投递；<br>2. **33 项**依赖实时夹具的 `scripts/fronted-*-contracts.test.mjs`；<br>3. 真实浏览器运行与交互；<br>4. 远端 GitHub Actions runner 与 Node 22 CI 环境；<br>5. Owner 合流、推送与发布审批门禁。 |

---

## 5. 本轮收官收敛总结与 Owner 合入门禁（Owner Merge Gate）

- **本轮（#52）收敛结论**：本轮本地 #52 治理周期已在所有高价值低风险且配守卫的切片上完成收敛——包含 **Slice 1、2、3、4+5(FE)、5(BE)+6、7、8、10(`boss`+`provider`)、12** 以及 **logging/redaction 零改动审计结单**；**Slice 9** 与 **Slice 11** 保留在活跃待办队列供后续排期批次推进，**D-01..D-09** 保持按责任人延后拍板（见 [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md)）。
- **合并、推送与发布门禁**：在未满足下列条件前，**禁止**跨谱系执行 `git merge`、`git push`、提 PR 或部署：
  1. **补齐未覆盖的真实环境边界**：按需补跑 MySQL 行锁/并发（`TestMySQL` / `TestMulti`）、Redis/容器套件、33 项带实库夹具的契约测试、真实浏览器冒烟以及远端 GitHub Actions / Node 22 CI 验证；
  2. **Owner 显式授权**：由仓库 Owner 复核本台账（含第 3 节独立 QA 与第 4 节一次性合流预演双份实证）并明确批准后，再按 [AGENTS.md](../../../AGENTS.md#分支与合并) 流程执行合并与推送。
