# Batch 2+ 推进台账与双谱系分支谱图

> **台账元数据**
> - **父项 / 任务**：XA #52（父项 #29），承接 [01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md)
> - **公共分叉基线**：`Ryuchen/xa-52-inventory @ 4265b51d70071344ae4feedaca34358d5f1d9bbe`
> - **当前文档槽位**：`Ryuchen/xa-52-governance-docs`（仅写入 `docs/development/architecture-governance/**`，本地提交，不跨线合并、不推送、不发 PR、不部署）
> - **关联文档**：[ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md) · [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) · [12 域剩余范围审计与合流验证方案](03-remaining-scope-and-combined-validation-plan.md)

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
              ├─── 【后端候选谱系 — 最终已验末端：Ryuchen/xa-52-contract-fixtures @ 45fad905（独立于前端谱系）】
              │      └── [Slice 1] Ryuchen/xa-52-slice1-ci @ 81a171cf1f8ec976a41758f352554fcdfe57a4a5
              │            └── [Slice 8] Ryuchen/xa-52-slice8-notices @ 5074712411ddb5cecd2cecff3af5928683d7668a (+loopback 3/3)
              │                  └── [Slice 5(BE)+6] Ryuchen/xa-52-slice6-canonical @ d79dd841fdf0ff85aab2cea3c661e35e54571a0c
              │                        └── [Slice 12] ba8a29614955d26df20bc22c5bef58f0df29b9e1 (含日志审计零改动结单)
              │                              └── [契约夹具 #1] fe6e8f9992c164f5c4aeb7736d28fe69709d5bfa (XA_TRANSFERRED_ORDER_JSON +140L · Done+QA msg_7d5571040447)
              │                                    └── [契约夹具 #2] Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9 (recording_id +31/-7 · 最终后端末端 Done+QA msg_970bf03364f8)
              │
              └─── 【前端候选谱系 — 最终已验末端：Ryuchen/xa-52-loading-lifecycle @ f13bd87c（独立于后端谱系）】
                     └── [Slice 2] Ryuchen/xa-52-slice2-shared @ 3d5d0018d7fb1cb7b0ca2f158a674f35331569b4
                           └── [Slice 3] Ryuchen/xa-52-slice3-ui-dedup @ 3be85ff66c6bf65021ab26c2328f12126c0156d0
                                 └── [Slice 4+5(FE)] 3e8f640ef642261f2564e2b57c1cec94a96297a4 (Done+QA)
                                       └── [Slice 7] 820eaf88 -> 33f7f59bda7f6169ea58106a7485c0c367c8b8c2 (Done+QA · msg_6941b929d6bb)
                                             └── [Slice 10A] aa6548a48931aaf4731a552bb98bf8f50a2ab753 (boss/provider · Done+QA · msg_fe3c394f1934 §A)
                                                   └── [Slice 9] 4fca868a70719d66f502928c5a1a5c94d84a788f (order-lifecycle · Done+QA · msg_1f25a38c7c10)
                                                         └── [Slice 11A] 8118b2502c76f10c8c62dde1856975ac91ae7b02 (Support.tsx · Done+QA · msg_85265e9673aa)
                                                               └── [Slice 10B] 7bf4a523c405bb1cc1fa27adc6edb51ad9f34897 (admin 237->0 · Done+QA · msg_919cd0bc31e3)
                                                                     └── [Slice 11B] b959df060accdf01f56c470d7f119a8b0c0e0e72 (Financials.tsx · Done+QA · msg_9f5538e9c680)
                                                                           └── [Loading Lifecycle] Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662 (useLoad 自稳态 · 最终前端末端 Done+QA msg_589c7af1548d §A)
```

| 谱系 | 完整祖先链（短 SHA） | 最终已验末端节点 | 是否合流联测 | 当前总体状态 |
| --- | --- | --- | --- | --- |
| **后端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 81a171cf → 50747124 → d79dd841 → ba8a2961 → fe6e8f99 → 45fad905` | `Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9` | **未合并分支**（已通过最新一次性导出合流预演 `msg_589c7af1548d` §B） | **全线 `Done+QA` 收官**（仅测试与契约夹具扩展，未改生产代码与迁移） |
| **前端候选谱系** | `6f7337de → 767fa744 → 4265b51d → 3d5d0018 → 3be85ff6 → 3e8f640e → 820eaf88 → 33f7f59b → aa6548a4 → 4fca868a → 8118b250 → 7bf4a523 → b959df06 → f13bd87c` | `Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662` | **未合并分支**（已通过最新一次性导出合流预演 `msg_589c7af1548d` §B） | **全线 `Done+QA` 收官**（全仓 `no-floating-promises` = 0，ESLint `398`，`572/572` 单测通过） |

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
| **核查结论** | **确认零代码改动洁净结单（Clean No-Edit Determination）**：<br>1. 涉事位置发出的是非资金（non-money）`WARNING`/`ERROR` 诊断日志，使用模块 `__name__` logger，且已被 `assertLogs` 单测与采集器 schema 契约严格锁定；<br>2. 全局 `PlainLogFormatter` 与 `JsonLogFormatter` 均已自动对输出应用 `redact_sensitive_urls` 脱敏。<br>因此，**在未定义新的非资金结构化日志契约并迁移 `assertLogs` 测试之前，不存在等价的安全收敛空间**；该项延后处理。 |

#### Backend-6：契约夹具补齐 #1 — `XA_TRANSFERRED_ORDER_JSON` 实库夹具生成

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `fe6e8f9992c164f5c4aeb7736d28fe69709d5bfa` |
| **父提交（Base SHA）** | `ba8a29614955d26df20bc22c5bef58f0df29b9e1`（Slice 12） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 纯测试与夹具生成改动（`+140L`）：新增 `test_transferred_order_contract.py` 以生成并注入 `XA_TRANSFERRED_ORDER_JSON` 实时契约夹具，零生产代码、零数据库迁移。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_7d5571040447`）：在 **3 组前后端配对**（`fe6e8f99+aa6548a4`、`ba8a2961+aa6548a4`、`fe6e8f99+b959df06`）上全部验证通过。 |
| **Owner 合入门禁** | 需随后端最新末端 `45fad905` 一并重跑最新版隔离合流预演，并待 Owner 审批合入。 |

#### Backend-7：契约夹具补齐 #2 — `recording_id` 夹具生产者更新（最终已验后端末端）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9` |
| **父提交（Base SHA）** | `fe6e8f9992c164f5c4aeb7736d28fe69709d5bfa`（`XA_TRANSFERRED_ORDER_JSON`） |
| **当前状态** | `Done+QA`（独立 QA PASS；最终后端候选谱系末端） |
| **变更与收敛范围** | 仅在 `scripts/fronted-provider-contracts.mjs` 与 `test_provider_flow_response_lost.py` 更新夹具生产者的 `recording_id`（`+31/-7`），打通 `XA_TEAM_APPLICATION_LOST_HTTP` 与 `XA_TEAM_DETAIL_LOST_HTTP`；**零生产代码、零断言放宽、零数据库迁移**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_970bf03364f8`）：**3/3** Django 测试通过 + **4/4** 定向 Node 契约断言通过（对照其父提交 `fe6e8f99` 在该两项 team 用例上为 `0/2` 失败）。 |
| **剩余风险与未验证边界** | 仍余 5 项遗留政策假设待拍板（见第 4 节）；未涵盖 MySQL 锁/并发、Redis/容器全量套件、远端 GitHub Actions。 |
| **Owner 合入门禁** | 已与前端最终末端 `f13bd87c` 通过最新一次性隔离合流预演 PASS（第 5.1 节），待 Owner 审批合并与推送。 |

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

#### Frontend-5：Slice 10A — `boss` + `provider` `no-floating-promises` 清零

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `aa6548a48931aaf4731a552bb98bf8f50a2ab753` |
| **父提交（Base SHA）** | `33f7f59bda7f6169ea58106a7485c0c367c8b8c2`（Slice 7） |
| **当前状态** | `Done+QA`（独立 QA PASS；中期合流检查点前端锚点） |
| **变更与收敛范围** | 合计改动 **11 个文件**（`+27/-29`）：`boss` 存量 `no-floating-promises` **23 → 0**、`provider` **4 → 0**，ESLint 基线 **662 → 635**，**0 处新增 `eslint-disable`**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_fe3c394f1934` Section A，日志 `/tmp/xa-52-slice10-qa.zpKxxBir`）：`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建通过；浏览器与 Node 22 CI 未验。 |

#### Frontend-6：Slice 9 — 订单状态单一权威收口至 `shared/order-lifecycle.ts`

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `4fca868a70719d66f502928c5a1a5c94d84a788f` |
| **父提交（Base SHA）** | `aa6548a48931aaf4731a552bb98bf8f50a2ab753`（Slice 10A） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 合计改动 **18 个文件**（`+664/-112`）：将分散于多端的订单状态字典与标签映射收敛至 `fronted/shared/src/order-lifecycle.ts` 权威模块。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_1f25a38c7c10`）：全端 **558/558** 前端单测及 typecheck/lint/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-7：Slice 11A — 拆分 `admin/src/pages/Support.tsx`

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `8118b2502c76f10c8c62dde1856975ac91ae7b02` |
| **父提交（Base SHA）** | `4fca868a70719d66f502928c5a1a5c94d84a788f`（Slice 9） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 将 `Support.tsx` 从 **2,021L 拆瘦为 5L** 入口壳，拆出 **9 个子模块**并新增 **82L 结构防回退守卫**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_85265e9673aa`，日志 `/tmp/xa-52-slice11a-qa.UDmAoWa4`）：**561/561** 前端单测及 typecheck/lint/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-8：Slice 10B — `admin` `no-floating-promises` 全量清零（全仓前端清零）

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `7bf4a523c405bb1cc1fa27adc6edb51ad9f34897` |
| **父提交（Base SHA）** | `8118b2502c76f10c8c62dde1856975ac91ae7b02`（Slice 11A） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 将 `admin` 存量 `no-floating-promises` 从 **237 → 0**（含 **9 处生产代码 + 228 处测试代码**），至此**全仓前端 `no-floating-promises` = 0**，ESLint 总基线由 **635 压降至 398**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_919cd0bc31e3`，日志 `/tmp/xa-52-slice10b-qa.31Vbq6It`）：ESLint `398/398`、**561/561** 单测及 typecheck/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-9：Slice 11B — 拆分 `admin/src/pages/Financials.tsx`

| 台账项 | 记录内容 |
| --- | --- |
| **提交 SHA** | `b959df060accdf01f56c470d7f119a8b0c0e0e72` |
| **父提交（Base SHA）** | `7bf4a523c405bb1cc1fa27adc6edb51ad9f34897`（Slice 10B） |
| **当前状态** | `Done+QA`（独立 QA PASS） |
| **变更与收敛范围** | 将 `Financials.tsx` 从 **1,834L 拆瘦为 7L** 入口壳，拆出 **13 个子模块**并新增 **176L 结构防回退守卫**。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_9f5538e9c680`）：**565/565** 前端单测通过、**398/398** ESLint 通过、typecheck/build 通过；真实浏览器与 Node 22 CI 未验。 |

#### Frontend-10：`loading-lifecycle` — `useLoad` 自稳态修复（最终已验前端末端）

| 台账项 | 记录内容 |
| --- | --- |
| **分支与提交 SHA** | `Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662` |
| **父提交（Base SHA）** | `b959df060accdf01f56c470d7f119a8b0c0e0e72`（Slice 11B） |
| **当前状态** | `Done+QA`（独立 QA PASS；最终前端候选谱系末端 · 详见 [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md)） |
| **变更与收敛范围** | 合计改动 **6 个文件**（`+1594/-62`）：<br>1. 采纳方案 B，在 `admin/src/components/business.tsx` 与 `boss/src/business/ui.tsx` 的 `useLoad` 内实现自稳态生命周期所有权：对 `loader`、`scopeKey` 与 `reload`/`setData` 身份进行 ref 稳定化（effect-committed ref sync + 世代计数与挂载守卫）；<br>2. 修复 `boss` 侧 `reload()` 遗漏 `setVersion` 触发；<br>3. 在 `boss` `OrdersPage` 对 `visible` 派生物执行 memo 稳定化；<br>4. 新增 **7 项**跨端（`admin`/`boss`/`shared+provider`）生命周期测试。 |
| **验证与独立 QA 证据** | 独立 QA **PASS**（`msg_589c7af1548d` Section A）：<br>- 生命周期专项测试：**7/7** 通过，覆盖有界读取次数、渲染收敛完成、显式 `reload()`、门店/会话切换、错误态与文案保持、过期结果丢弃（stale-result rejection）；<br>- 前端全套门禁：**572/572** 单测通过、**398/398** ESLint 通过、**4/4** typecheck 通过、**3/3** 应用构建通过。 |
| **剩余风险与未验证边界** | **真实浏览器端到端运行与 Node 22 CI 环境尚未验证**。 |
| **Owner 合入门禁** | 已与后端最终末端 `45fad905` 通过最新一次性隔离合流预演 PASS（第 5.1 节），待补齐未验证边界并获 Owner 批准后合入。 |

---

## 4. 前端契约覆盖清单（28/33 已覆盖 vs 5 项遗留政策假设）

在后端夹具补齐提交 `fe6e8f99`、`45fad905` 及专项契约验证完成后，`scripts/fronted-*-contracts.test.mjs` 的 **33 项**契约用例实测盘点如下：

| 类别 | 数量 | 覆盖 / 阻塞明细与证据 |
| --- | --- | --- |
| **已实库夹具验证覆盖** | **28 / 33** | 1. **初始实测覆盖（25/33）**：`msg_ff260b9bfb94`（日志 `/tmp/xa-52-contract-qa.2S92PA64`）；<br>2. **补齐转单订单夹具（+1 → 26/33）**：`XA_TRANSFERRED_ORDER_JSON`（`fe6e8f99`，独立 QA PASS `msg_7d5571040447`）；<br>3. **补齐团队申请/详情失效响应夹具（+2 → 28/33）**：`XA_TEAM_APPLICATION_LOST_HTTP` 与 `XA_TEAM_DETAIL_LOST_HTTP`（`45fad905`，独立 QA PASS `msg_970bf03364f8`）。 |
| **剩余遗留政策假设（延后）** | **5 / 33** | **以下 5 项均属旧业务口径/生产策略假设，需产品或业务政策拍板（而非单纯测试夹具问题），不在本轮治理内强改**：<br>1. **3 项旧即时抢单 503 假设**：`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`；<br>2. **2 项旧钱包推广收益预期**：`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`。 |

---

## 5. 合流预演实证、阶段附证与浏览器对比锚点（严格区分单分支 QA）

> [!IMPORTANT]
> 本节将 **最新双最终末端合流预演（`45fad905 + f13bd87c`）** 与 **早期中期检查点（`ba8a2961 + aa6548a4`）** 及 **第 3 节单分支独立 QA** 严格分列记录；全部临时导出验证均未触碰任何仓库分支或 Git 引用。

### 5.1 最新一次性零引用变更合流预演 PASS（`45fad905 + f13bd87c` · `msg_589c7af1548d` §B）

| 核查维度 | 实测结果与完整证据（`msg_589c7af1548d` Section B） |
| --- | --- |
| **最终合流锚点** | `BASE_SHA = 4265b51d70071344ae4feedaca34358d5f1d9bbe`；<br>`BACKEND_TIP = 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9`（`Ryuchen/xa-52-contract-fixtures`）；<br>`FRONTEND_TIP = f13bd87c01671bace4ee77ab0d09b832100b9662`（`Ryuchen/xa-52-loading-lifecycle`）。 |
| **路径互斥与导出一致性** | `comm -12` 显式路径交集 = **0**（后端改动 **104** 路径、前端改动 **205** 路径，含重命名两侧均计数无重叠）；**309/309** 个改动路径字节与文件权限模式与两源分支完全一致。 |
| **后端检查（全部 PASS）** | - 规范摘要守卫：**0 违例**（保留 6 处显式棘轮例外）；<br>- 模块分层守卫：**127/127** 通过；<br>- `node --check`：PASS；<br>- 迁移检查：**2/2** `makemigrations` 试跑 **0 变更**；<br>- Ruff 静态检查：本次改动的 **102** 个 Python 文件 **0 告警**（全仓存量 Ruff 为 `315` vs 基线 `317`：`0` 新增、净减 `2`）；<br>- 后端治理与夹具单测：**116/116** PASS；<br>- `#51` 双店结账冒烟：**5/5** PASS。 |
| **前端检查（全部 PASS）** | - Typecheck：**4/4** 通过；<br>- ESLint：**398/398** 通过（全仓 `no-floating-promises = 0`）；<br>- 前端单测：**572/572** 通过；<br>- 生产构建：**3/3** 应用构建通过，共校验 **363/363**（每端 **121/121**）共享 UI Tailwind 选择器完整；<br>- 定向实库夹具 Node 契约断言：**4/4** PASS。 |
| **现场清理与零污染确认** | 临时导出目录已删除；全部 **65 个 Git 引用（refs）**、**22 个 worktree 注册项**及干净源工作树前后核对零变化。 |
| **显式保留的未验证边界** | 1. 4 项新鲜合流契约用例之外的其余 **29 项**契约注册项（其中 `28/33` 已在第 4 节累计实库单独验证，`5` 项为遗留政策延后项）；<br>2. 真实浏览器端到端（live browser E2E）；<br>3. MySQL 实库锁与并发、Redis/容器套件；<br>4. 远端 GitHub Actions 与 Node 22 CI；<br>5. Owner 合并、推送与发布审批门禁。 |

### 5.2 早期中期检查点（`ba8a2961 + aa6548a4` · 仅供历史追溯）

| 证据项 | 标识符 / 锚点 | 核心实测记录与边界说明 |
| --- | --- | --- |
| **早期中期合流预演** | `msg_fe3c394f1934` §B · `/tmp/xa-52-combined-evidence.ZLLJXw` | 基于中期锚点 `ba8a2961 + aa6548a4`：`comm -12` `0` 重叠（101 后端 / 131 前端），`5,044/5,044` blob 一致，`115/115` 后端治理单测（16.246s）、`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建均 PASS（**已被第 5.1 节最新 `45fad905 + f13bd87c` 预演接替**）。 |
| **早期中期 Release 预检** | `msg_c7f239ebd430` | 基于中期检查点 `ba8a2961 + aa6548a4` 通过 Release 预检；正式发布前需基于最新双端末端重新复核。 |
| **`#52` 阶段实库附证** | 阶段附证 `e585` | 附挂在 `#52` 下的临时隔离（disposable）MySQL / Redis 检查与同 ID 跨店隔离（same-ID）/ 结算（settlement）专项用例实测记录。 |
| **真实浏览器对比锚点** | `msg_f65a40bfac28` | 在真实浏览器回放真实 Django 响应外壳进行对照：`provider` 对照组通过；在治理前 `767fa744` 与当时候选变体均复现 `admin` profile 与 `boss` 订单列表重载循环，已由 `f13bd87c`（[ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md)）完成架构修复与 7/7 生命周期单测锁定。 |

---

## 6. 本轮收官状态与 Owner 合入门禁（Owner Merge Gate）

- **最终收敛结论**：后端候选谱系已以 `Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9` 收官，前端候选谱系已以 `Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662` 收官，且双端末端已通过最新零引用变更隔离合流预演 PASS（`msg_589c7af1548d` §B）；Slice 11 剩余大页（按耦合度重排）及 `D-01`..`D-09`、5 项遗留政策假设见 [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md)。
- **合并、推送与发布门禁**：在未满足下列条件前，**禁止**跨谱系执行 `git merge`、`git push`、提 PR 或部署：
  1. **补齐未覆盖环境**：按需补跑真实浏览器端到端复核、MySQL 行锁/并发（`TestMySQL` / `TestMulti`）、Redis/容器套件及远端 GitHub Actions / Node 22 CI 验证，并确认其余 29 项契约注册项（已单独累计覆盖 28/33）及 5 项遗留政策假设的业务口径；
  2. **Owner 显式授权**：由仓库 Owner 复核本台账（第 3 节独立 QA 与第 5.1 节最新合流预演双份实证）并明确批准后，再按 [AGENTS.md](../../../AGENTS.md#分支与合并) 流程执行合并与推送。
