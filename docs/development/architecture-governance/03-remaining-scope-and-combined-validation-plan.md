# 12 域剩余范围审计与一次性隔离合流验证方案

> **审计基准与适用边界（严格区分已 QA、已结单合流终审回执、活跃切片与排队积压）**
> - **后端已通过独立 QA 末端**：`Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba`（Slice 1 → 8 → 5(BE)+6 → 12 `ba8a2961` + 日志零改动审计 → `fe6e8f99` → `45fad905` → `a3cbeb7d` `msg_8990735a7967` `#52 e657` + `#52 e684` API 契约基线 → **`a1f288b8`** `msg_9861a972e804` `#52 e738`；**WSL/Docker 容器启动器在 macOS 本地无 `wsl.exe` 显式标注为 UNVERIFIED**）
> - **前端已通过独立 QA 末端**：**`0605aa5d34fd0d66257105c837acfe1d88daf6c2`**（`Ryuchen/xa-52-member-settings-draft`，父提交 `0ff70ecdb657e5de0a4b630cce544e057e7a70aa`；Slice 2 → ... → `f13bd87c` → **11C** `7abe1201` → **11D** `11b2ed8f` → `b99a2760` → **Boss 结账去环** `d2d13c81` → **Admin 收窄** `4309c3b8` → **路由边界守卫精炼** `27072a2d` → **测试 DOM-Fixture 去重** `9dfa869e` → **People 弹窗重连** `7ca00d05` `msg_2491e6797f81` `#52 e723` → **P1 People 边界拆分 `271d2331` `msg_f7e87769a9c4`**〔仅单测/DOM 套件，无独立 Chrome/Django〕+ `#52 e742` → **P2 预填 `d09360eb` `msg_6dcfbe2df2a8` / `#52 e760`** + `#52 e753` → **P2 `Operations.tsx` 边界拆分 `0ff70ecd` `msg_96b51fe64bff` / `#52 e783`**〔`19` 文件 `+5594/-3929`，`Operations.tsx` `3,924 -> 3 LOC` 桶入口 + `16` 子模块 `<= 465 LOC`，`4/4` typecheck、`383` lint、`619/619` 单测、`3/3` 构建；另附 Chrome/Django `25/25` 实证 `#52 e776`，原样保留 `#52 e769` 既有缺陷〕→ **成员设置 `#operation-birthday` 草稿窄修 `0605aa5d` `msg_9799f5ff0603`**〔`2` 文件 `+262/-15`：`OperationConfigPage.tsx` `+20/-11`、`operations-decomposition.test.ts` `+242/-4`，零重复测试文件；`4/4` typecheck、`383` lint `0` 新增/`0` `no-floating-promises`、`622/622` 单测含 `8/8` `operations-decomposition`、`3/3` 构建、父提交 `0ff70ecd` `4/8` 负对照；**仅离线 DOM/Mock API 测试套**，Chrome/Django 实证另记于 `#52 e770`/`e780`〕）；**当前活跃 Slot 2**：`xa-52-p3-catalog`（基于 `0605aa5d`，P3 `Catalog.tsx` 保持行为不变拆分：10 值 + 2 类型导出、`#52 e776` `16` 调用方、`/promotions` 与 `/service-items`，分离 `#52 e774` 玩法筛选缺陷）
> - **合流验证终审回执与在途合流 QA（严格分列）**：**在途合流 QA `a1f288b8 + 0605aa5d`（基于 `4265b51d`）已派发至 `bot:共享研发·校验`（待最终回执，Pending Final Receipt）**；**最新已结单检查点 `a1f288b8 + 271d2331`** 已收终审回执 **`msg_5e06516a7c03` / `#52 e767`**（接替原 `msg_a1935216a396` / `#52 e743` 派单：`107 BE + 266 FE = 373` 条不相交路径、`5,137` 文件，组装/静态/定向 BE `128/130`/FE `609/609`、`393` lint、`3/3` 构建/精确冻结 `28/33` 契约全 PASS，**显式保留原始严格离线全量 SQLite FAIL 及与前轮 `msg_ab8950b0be64` / `#52 e751` 计数对比 `949->949` / `0->0` / `89->89` / 原始 run 内 `165` 未执行 `UNVERIFIED`**），并与 **`#52 e768`**（两对组合上独立配置的预绑定补充：`165` 收集/运行含 `35` 跳过、`42` 通过、`86` 失败、`2` 错误，全部 `88` 失败 ID 冻结，**原始全量门禁仍 FAIL**）严格分列
> - **前置台账**：[01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) · [02-progress-and-lineage.md](02-progress-and-lineage.md) · [ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md) · [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) · [ADR 0003](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md)

---

## 1. 原 #52 十二个覆盖域逐域审计

下表逐一盘点原 XA #52 治理盘点覆盖的 **12 个工程域**，明确区分三件事：**① #52 已经通过切片与守卫锁住的部分**、**② 不触发库表迁移与业务改口前提下仍可考虑的可逆安全切片（按证据优先级排序）**、**③ 必须交由 Owner / 架构拍板而严禁擅自推进的延后项（`D-01`..`D-09`）**。

| 序号 | 覆盖域 | #52 已收敛内容与自动化守卫 | 剩余可逆安全切片（按证据排序） | 显式延后与需拍板项（含决策 Owner） |
| --- | --- | --- | --- | --- |
| **1** | **UI 与设计系统**<br>*(UI & design system)* | **Slice 3 / 7 / 11A / 11B / 11C（`7abe1201`）/ 11D（`11b2ed8f`）**：均 `Done+QA`。<br>**Boss 结账去环（`d2d13c81` · QA PASS `msg_9160e94eeb1e`）**：`boss/App.tsx` 与 `commerce.tsx` 去环（Chrome 158 + Django `45fad905` 冒烟 PASS）。<br>**路由边界守卫精炼（`27072a2d` · QA PASS `msg_f29bc09e9377`）**：8 个测试文件（`+1260/-631`），抽取共享 TS AST 图引擎 `ts-module-graph.ts`，与 `runtime-dependency-cycles.test.ts` 协同取代脆弱 `readdirSync`/`deepEqual` 清单断言；**`#52 e686`** 核实 `People`/`Operations`/`Catalog` 精确公开导出边界；**`#52 e725`** 补记 Catalog `/promotions` 路由与审核状态所有权基线；**`#52 e728`** 补记 9 条 Boss 社区路由读取。<br>**People 弹窗重连（`7ca00d05` · QA PASS `msg_2491e6797f81` · `#52 e723`）**：`People.tsx`（`+7/-3`）+ `people-deposit-dialog.test.ts` 将 `CashDepositTopup` 接回 `EscortsPage`。<br>**P1 `People.tsx` 边界拆分（`271d2331` · QA PASS `msg_f7e87769a9c4` + `#52 e742`）**：`21` 文件（`+4560/-3014`），`People.tsx` `3,012 -> 4 LOC` 薄入口导出壳 + `18` 个子模块 `<= 384 LOC`，ESLint `396 -> 393`，`609/609` 单测、共享 `page-boundary-helper` 守卫、`UsersPage`/`EscortsPage`/`RegistrationsPage` 导出（仅单测/DOM 套件；`#52 e742` 另行绑定浏览器实证）。<br>**P2 `ClaimsPage` 筛选预填（`d09360eb` · QA PASS `msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`）**：`Operations.tsx` `+2/-2` + `operations-claims-prefill.test.ts` `+337`，`614/614` 单测、`393` lint、`3/3` 构建、负对照 `2/5` 失败 + `#52 e753`。<br>**P2 `Operations.tsx` 边界拆分（`0ff70ecd` · QA PASS `msg_96b51fe64bff` / `#52 e783` + `#52 e776`）**：`19` 文件（`+5594/-3929`），`Operations.tsx` `3,924 -> 3 LOC` 桶入口 + `16` 子模块 `<= 465 LOC`，ESLint `393 -> 383`，`4/4` typecheck、`619/619` 单测、`3/3` 构建，并附 Chrome/Django `25/25` 零写入重放与快照匹配 **`#52 e776`**。<br>**成员设置 `#operation-birthday` 草稿窄修（`0605aa5d` · QA PASS `msg_9799f5ff0603`）**：`2` 文件（`+262/-15`：`OperationConfigPage.tsx` `+20/-11`、`operations-decomposition.test.ts` `+242/-4`，零重复测试文件），`4/4` typecheck、`383` lint（`0` 新增/`0` `no-floating-promises`）、`622/622` 单测含 `8/8` `operations-decomposition`、`3/3` 构建、父提交 `0ff70ecd` `4/8` 负对照（仅离线 DOM/Mock API 套件；Chrome/Django 实证另记于 `#52 e770`/`e780`）。 | 1. **活跃 Slot 2（`xa-52-p3-catalog`）**：基于已验末端 `0605aa5d` 实施 P3 `Catalog.tsx` 保持行为不变拆分（保留 `10` 值 + `2` 类型导出、`#52 e776` `16` 调用方文件、`/promotions` 与 `/service-items`，附 `#52 e725`/`e773` 及 `#52 e775` 可丢弃玩法行为实证；**`#52 e774` 玩法筛选选中遮蔽独立分离**）。<br>2. **排队 — 独立积压、P4 大页与临时实证（第 3 节）**：`#52 e774`（玩法筛选缺陷）、P4 `boss/community.tsx`（含 `#52 e728`/`e762`/`e781`〔第十抽非积分保底，明确区分于累计保底〕及独立 `#52 e732`）、`#52 e784`（临时 VIP 预览测试，精确候选重跑仍待执行）。 | **D-08**：`boss` 与 `provider` 间其余 14 个同构但与 `admin` 桌面密度不同的 UI 组件是否收口共享。<br>**决策 Owner**：前端团队负责人 + 产品负责人。 |
| **2** | **领域模型**<br>*(Domain models)* | **Slice 8（`50747124`）**：在**零迁移**前提下提取 `site_messages/delivery.py` 深模块，清理 39 个 `*_notice.py` 重复投递骨架并加 AST 守卫。<br>**Slice 5(BE)（`d79dd841`）**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 的 `COIN_UNIT` 收敛至 `wallet.money.LEGACY_COIN_UNITS`。 | **无剩余低风险安全切片**。剩余领域重复均紧贴核心资金口径、三轨契约或大规模表合并，无法在不做迁移或长篇特性测试前提下安全合并。 | **D-02**：合并 `site_messages/models.py` 51 张同构表；<br>**D-04**：抽取 `common/money_kernel/` 并解除 `orders↔wallet`（923+275 边）双向耦合；<br>**D-09**：`orders/` 三轨实现（83/155/20 文件）与零调用契约函数（已拍板冻结保留）。<br>**决策 Owner**：仓库 Owner + 后端负责人（D-04 资金口径需产品复核）。 |
| **3** | **API 契约**<br>*(API contracts)* | **Slice 4+5(FE)（`3e8f640e`）**：`LEGACY_AMOUNT_LIMIT` 收敛至 `@xa/money`，`boss`/`provider` 单例 `createApiClient`。<br>**Slice 1（`81a171cf`）**：响应外壳/错误体守卫纳入 CI。<br>**后端契约夹具（`fe6e8f99` / `45fad905`）**：覆盖率提升至 **28/33**（初始 25/33 `msg_ff260b9bfb94` + `XA_TRANSFERRED_ORDER_JSON` + `XA_TEAM_APPLICATION_LOST_HTTP` & `XA_TEAM_DETAIL_LOST_HTTP`）。 | **无剩余安全契约/夹具切片**。其余 5 项均属遗留业务口径假设，不能靠修改夹具绕过。 | **D-08**：`/api/v1/` 前缀切换。<br>**5 项遗留政策假设（需业务/产品决定）**：3 项旧即时抢单 503（`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`）+ 2 项旧钱包推广收益预期（`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`）。<br>**决策 Owner**：产品负责人 + 前后端负责人 + 仓库 Owner。 |
| **4** | **状态与数据流**<br>*(State & data flow)* | **Slice 4 / 7 / 9 / 10A / 10B / `loading-lifecycle`（`f13bd87c`）/ `b99a2760`**：均 `Done+QA`。<br>**Boss 结账去环（`d2d13c81` 历史静态结果，已于 `27072a2d` 取代）**：`d2d13c81` 阶段曾保留“仅检查静态依赖边（3 处字面量 `import()` 单独扫描 0 循环）”的历史局限；**该局限已于 `27072a2d`（QA PASS `msg_f29bc09e9377`）被明确取代**——借助共享 `ts-module-graph.ts`，**页面边界守卫与工作区依赖守卫现双双拦截可解析字符串字面量 `import()` 调用产生的运行时循环**，仅**计算型 / 非字面量动态 `import(expr)`** 留在静态图之外；`admin` 2 处 `SearchableSelect/business` 与 `PlatformPassRepaymentActions/PlatformPassRepaymentRead` 仍记为非运行时 `type-only-return` 环。<br>**Admin 收窄（`4309c3b8` · QA PASS `msg_c5f3758a612c`）**：`auth.ts` 与 `11b2ed8f` 一致、`Notifications.tsx` 与 `b99a2760` 一致、592/592 单测含 6/6 派单行为检查。<br>**People 弹窗重连（`7ca00d05` · `#52 e723`）与 P1 `People.tsx` 边界拆分（`271d2331` · QA PASS `msg_f7e87769a9c4` + `#52 e742`）**：验证 `CashDepositTopup`、`Store-key` 回落与活跃草稿隔离在 `3,012 -> 4 LOC` 拆后完整保留。<br>**P2 `ClaimsPage` 预填（`d09360eb` · QA PASS `msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`）**与 **P2 `Operations.tsx` 拆分（`0ff70ecd` · QA PASS `msg_96b51fe64bff` / `#52 e783` + `#52 e776`）**：覆盖 `#52 e721`/`e722` `ClaimsPage` 筛选与独立 feed 授权边界、`#52 e752`（`ClaimsPage` 查询/详情/草稿、process 上的 `expected_details`/`expected_status`/`expected_terms` 与 tag 动作上的 `expected_tag`〔无 `expected_version`〕及 3 处 `MutationInline` 调用方）与 `#52 e755` 草稿持久化。<br>**成员设置 `#operation-birthday` 草稿窄修（`0605aa5d` · QA PASS `msg_9799f5ff0603`）**：修复 `#52 e769` 既有缺陷（编辑/保存 `2->3` 与未变 8 字段 `PUT` 载荷、零写入重置 `6/S2->2/S1`、提交后 `503` 草稿与锁定保留、失败重读保留、成功重读采纳快照 `4` 并保留共享待审区、显式 `核对后解除` 解锁且 `PUT` 计数=`1`；父提交 `0ff70ecd` `4/8` 负对照；仅离线 DOM/Mock API 套件，Chrome/Django 实证另记于 `#52 e770`/`e780`）。 | 1. **活跃 Slot 2（`xa-52-p3-catalog`）**：基于 `0605aa5d` 实施 P3 `Catalog.tsx` 保持行为不变拆分（保留 `#52 e725` 审核状态所有权、`/promotions` 与 `/service-items`、`#52 e776` `16` 调用方、`#52 e773` 与 `#52 e775` 可丢弃玩法行为实证，分离 `#52 e774`）。<br>2. **排队（第 3 节）**：独立 `#52 e774` 玩法筛选选中遮蔽、P4 `boss/community.tsx`（`#52 e728`、`#52 e762` 单抽、独立 `#52 e781` 十连抽〔第十抽非积分保底，明确区分于累计保底〕与独立 `#52 e732`）、`#52 e784` 临时 VIP 预览测试（待精确候选重跑）。 | **D-01**：拆分 `orders/views.py`（3,878L / 28 类）；<br>前端 113 处 `localStorage`/`sessionStorage` 与主题键跨版本用户态治理；<br>**`admin/Orders.tsx` 状态日志 `enumLabel` 文案复核**与状态展示口径。<br>**决策 Owner**：仓库 Owner + 产品/前后端负责人。 |
| **5** | **数据访问与缓存**<br>*(Data access & caching)* | **Slice 5(BE)+6（`d79dd841`）**：40 处分步 `json.dumps` 指纹/HMAC（28 模块）迁移至 `common.canonical_json`，`check_canonical_digests.py` 升级 AST 守卫与 6 处棘轮并附字节等价测试；<br>**Slice 8（`50747124`）**：统一 `site_messages` 事务锁与提交后推送入口。 | **无剩余零迁移安全切片**。数据库路由、控制库故障降级快照与行锁并发均强依赖真实 MySQL/Redis 环境。 | **D-03**：打通 `stores/context.py` 无上下文 fail-fast（移除静默回落 `'default'`）与生产常开 `ISOLATED_CONTROL_PLANE`；<br>**未验证边界补课**：Slice 8 在 MySQL 实库下的行锁与并发投递回归（`TestMySQL`）。<br>**决策 Owner**：后端架构负责人 + 仓库 Owner。 |
| **6** | **配置**<br>*(Config)* | **Slice 12（`ba8a2961`）**：收敛碎片化 `*settings*.py` 继承链，保留 39/39 旧模块导入等价（38/39 零有效配置差异，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 预期不同），且 `msg_6f731fcc4e06` 复核 37 模块 74 对成对配置 0 导入失败、100% 保留值与 `CELERY_BEAT_SCHEDULE` 等价（`PRODUCTION_SCHEDULE` 全仓 0 外部调用方），并新增守卫禁止新增 5 行以内克隆文件。 | **无剩余安全切片**。其余配置复杂度主要来自运行期功能开关与 License 权益裁决耦合。 | **D-05**：治理 `config/settings.py` 中 143 处 `env_bool()`（含 47 个 `*RECOVERY*` 开关），建立 `stores/entitlements` 统一权益裁决与三层开关体系。<br>**决策 Owner**：产品/架构负责人 + 仓库 Owner（对应 R3 / M5）。 |
| **7** | **错误与重试**<br>*(Errors & retries)* | **Slice 1（`81a171cf`）**：旧错误体/布尔判定基线测试转为 CI 快速阻断。<br>**Slice 8（`50747124`）**：集中收口 39 个站内通知投递异常封装。<br>**Slice 10A（`aa6548a4`）+ 10B（`7bf4a523`）**：**三端 `no-floating-promises` 全量清零**（`boss` 23→0、`provider` 4→0、`admin` 237→0）。<br>**`loading-lifecycle`（`f13bd87c`）**：`useLoad` 世代守卫与错误态/错误文案保持已获 7/7 生命周期单测锁定。 | **无剩余安全切片**（前端 `no-floating-promises` 已全仓归零，`useLoad` 重载循环与过期结果回写已收口）。 | **D-02**：收口 `CELERY_BEAT_SCHEDULE` 中 27 条 `site_messages.tasks.recover_*` 定时恢复扫描为统一 outbox 调度。<br>**决策 Owner**：后端负责人 + 运维/仓库 Owner。 |
| **8** | **日志与可观测性**<br>*(Logging & observability)* | **Slice 8（`50747124`）**：`site_messages/delivery.py` 已在统一深模块内收敛了 39 个通知路径的投递日志与脱敏异常处理。<br>**只读专项审计（`xa-52-logging-audit @ ba8a2961` · `dispatch:ctx_c49cacea9bbd` · 0 代码改动）**：全面核查 `common/logging_utils.py`、`config/settings.py` `LOGGING`、`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py` 及全部 `assertLogs` / 采集器契约。实证表明：全局 `PlainLogFormatter` 与 `JsonLogFormatter` 已自动执行 `redact_sensitive_urls` 脱敏，而涉事点发出的是非资金 `WARNING`/`ERROR` 诊断日志，其模块 `__name__` logger 受 `assertLogs` 测试与采集器 schema 契约严格锁定。 | **无安全等价收敛切片（审计零改动关闭）**。在未定义新的非资金结构化日志契约并迁移对应 `assertLogs` 测试之前，直接替换 logger 名称或格式会破坏测试与采集器契约，因此不再强行拆片，后端谱系洁净封板于 `ba8a2961`。 | 定义新的非资金结构化日志契约（含 `assertLogs` 测试体系同步迁移与 `trace_id`/`request_id`/`store_slug` 规范）。<br>**决策 Owner**：后端与运维负责人。 |
| **9** | **认证与权限**<br>*(Auth & permissions)* | **Slice 4（`3e8f640e`）**：将 `admin/src/lib/auth.ts` 从 `any` 收紧为强类型会话模型，避免权限字段拼写错误静默传播至 37 个后台页面。 | **无剩余低风险安全切片**。鉴权兼容桥接与跨层权限下沉均会大面积牵动测试基座和领域边界。 | **D-07**：退役 `LEGACY_FORCE_AUTH_COMPAT`（涉及 758 个后端文件与 24 个生产/基类文件），并将 `console/permissions.py` 权限表下沉至 L0/L1 以解除 `orders->console` 反向依赖。<br>**决策 Owner**：安全/后端负责人 + 仓库 Owner。 |
| **10** | **命名与目录结构**<br>*(Naming & directory structure)* | **Slice 3 / 7 / 11A–11D / 12 / `d2d13c81` / `4309c3b8` / `27072a2d` / `9dfa869e` / `7ca00d05` / `a1f288b8` / `271d2331` / `d09360eb` / `0ff70ecd` / `0605aa5d`**：已完成 6 个超大页拆解（含 `People.tsx` `3,012 -> 4 LOC` + `18` 子模块、P2 `ClaimsPage` 预填 `d09360eb`、`Operations.tsx` `3,924 -> 3 LOC` + `16` 子模块 `<= 465 LOC` 与成员设置 `#operation-birthday` 草稿窄修 `0605aa5d` `2` 文件 `+262/-15` 零重复测试文件）、路由边界守卫、测试 DOM-Fixture、People 弹窗重连及单文件 ASGI Redis 驱动测试更新（`scripts/asgi-chat-network.cjs`）。 | **活跃 Slot 2**：`xa-52-p3-catalog`（基于 `0605aa5d`，P3 `Catalog.tsx` 保持行为不变拆分：10 值+2 类型、`#52 e776` `16` 个实际调用方文件、`/promotions` 与 `/service-items`，分离 `#52 e774`）；**排队**：`#52 e774` 玩法筛选、`boss/community.tsx`（含第 3 节独立修补候选 `e732` 及分列矩阵 `e762`/`e781`）。 | **保留不动（第 20 轮已拍板）**：`common/` 内惰性逆向依赖、`common/` 根目录既有测试文件与 `admin/boss/provider` 三端不对称目录格局不作无 Deletion Test 支撑的强行搬迁。<br>**决策 Owner**：仓库 Owner。 |
| **11** | **共享基础设施**<br>*(Shared infrastructure)* | **Slice 2 / 3 / 4+5(FE) / 5(BE)+6 / 7 / 9 / `d2d13c81` / `27072a2d` / `9dfa869e` / `271d2331`**：权威共享设施、共享 TS AST 图引擎 `ts-module-graph.ts` 守卫（静态边与可解析字符串字面量 `import()` 均拦截）、**共享 `page-boundary-helper` 守卫（`271d2331` 验证通过）**，以及共享 **`dom-fixture.ts` 测试基础设施**已收敛落定（`9dfa869e` `msg_464941b8ed17`，第 5 份套组 `fronted/boss/tests/addon-refund-proposals.test.ts` 显式保留独立）。 | **无剩余安全基础设施重构项**（后续 P2–P4 拆分继续复用共享 `ts-module-graph.ts` / `page-boundary-helper` / `dom-fixture.ts`）。 | **D-04**（`common/money_kernel/`）与 **D-08**（仓库根 `pnpm@9` vs `fronted/` `npm` 双包管理器统一）；以及 `admin` 2 处非运行时 `type-only-return` 循环单独评估。<br>**决策 Owner**：前端/工具链负责人 + 仓库 Owner。 |
| **12** | **测试与构建工具链**<br>*(Test / build toolchain)* | **Slice 1 / 2 → `0605aa5d`**：ESLint 基线收紧至 **`383`**（`0` 新增、`0` `no-floating-promises`），前端单测达 **`622/622`**（**`0605aa5d` 独立 QA PASS `msg_9799f5ff0603`**：`4/4` typecheck、`383` lint、`622/622` 单测含 `8/8` `operations-decomposition`、`3/3` 构建、父提交 `0ff70ecd` `4/8` 负对照，**仅离线 DOM/Mock API 套件**，Chrome/Django 实证另见 **`#52 e770`/`e780`**；紧接其前 `0ff70ecd` `msg_96b51fe64bff` / `#52 e783` + `#52 e776` `25/25`、`d09360eb` `msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`、`271d2331` `msg_f7e87769a9c4` + `#52 e742`）；<br>**后端末端 `a1f288b8`（QA PASS `msg_9861a972e804` · `#52 e738`）**：`scripts/asgi-chat-network.cjs`（`+108/-22`）在 file-backed SQLite `config.asgi_network_test_settings` 全量 827 迁移 + 本地 Redis 8.12.2 + 双 Daphne 4.2.3 下 `1/1 PASS`、`node --check` 0、`chat.test_reception` `7/7`；<br>**合流实证（严格分列）**：**最新已结单 `a1f288b8 + 271d2331`**（**`msg_5e06516a7c03` / `#52 e767`**，接替 `msg_a1935216a396` / `#52 e743`：`107 BE + 266 FE = 373` 条不相交路径、`5,137` 文件，组装/静态/定向 BE `128/130`/FE `609/609`/`393` lint/`3/3` 构建/精确冻结 `28/33` 契约 `22/22` 生产者/`30` 断言 ALL PASS；**显式保留原始严格离线全量 SQLite FAIL**：`7,512` 发现 / `7,347` 执行 / `677` 失败 / `417` 错误 / `2,005` 跳过，与前轮 **`msg_ab8950b0be64` / `#52 e751`** 仅作计数对比 `949->949` 冻结、`0->0` 非冻结业务失败、`89->89` 沙箱 `LiveServer` `PermissionError`、原始 run 内 `165` 未执行 `UNVERIFIED`），并与 **`#52 e768`**（两对组合上独立配置的预绑定补充：`165` 收集/运行含 `35` 跳过、`42` 通过、`86` 失败、`2` 错误，全部 `88` 失败 ID 冻结，**原始全量门禁仍 FAIL**）严格分列。 | 1. **在途合流 QA（待最终回执）**：`a1f288b8 + 0605aa5d`（基于 `4265b51d`）已派发至 **`bot:共享研发·校验`**。<br>2. **活跃 Slot 2**：`xa-52-p3-catalog`（基于 `0605aa5d`，保留 `10` 值+`2` 类型、`#52 e776` `16` 调用方、`/promotions` 与 `/service-items`，`#52 e773`/`e775` 可丢弃玩法行为实证，分离 `#52 e774`）。<br>3. **排队与临时实证**：`#52 e774` 玩法筛选缺陷、P4（`#52 e762` 单抽 + 独立 `#52 e781` 十连抽〔第十抽非积分保底，明确区分于累计保底〕）、**`#52 e784`**（临时 VIP 预览测试，精确候选重跑仍待执行）。 | **D-06**：修复 `.github/workflows/ci.yml` 中 `Migration chain`（缺 `ClubOperationConfig pk=1` 种子）与 `backend-mysql`（`store_b` 线程局部连接缺陷）两条 `continue-on-error: true` 门禁，并清偿 1,053 条已知失败基线；<br>**未验与独立观察边界**：`a1f288b8` WSL/Docker 容器启动器（macOS 无 `wsl.exe`）UNVERIFIED；`0605aa5d` `msg_9799f5ff0603` 仅离线 DOM/Mock API 范围（Chrome/Django 见 `#52 e770`/`e780`）；`#52 e784` 临时 VIP 预览测试待精确候选重跑；`#52 e767` 与 `#52 e751` 中标为 `UNVERIFIED` 的原始 `165` 未执行测试体（`#52 e768` 预绑定补充后原始全量门禁仍 FAIL）、受沙箱阻断 `LiveServer`、合流快照 MySQL/Redis、远端 GitHub Actions/Node 22 与 Owner 合入门禁；**`#52 e752` 受限后端预绑定监听与过期状态 `409` 详情观察独立于合流门禁与浏览器基线保留**；`deploy/local-validation.sh:67-70` 错配与 `13306`/替代混赛交错仍待处理。<br>**决策 Owner**：CI/测试负责人 + 产品负责人 + 仓库 Owner。 |

---

## 2. 本轮（#52）收敛进度、活跃在途与后续排期队列

在遵守「零数据库迁移、零业务规则改写、严格区分已 QA、已结单合流终审回执、活跃切片与排队积压」约束下，当前进展如下：

1. **已通过独立 QA 的最新末端**：
   - **后端（`a1f288b8`）**：**Slice 1 / 8 / 5(BE)+6 / 12**、`xa-52-logging-audit`（0 改动）、契约夹具 `fe6e8f99` / `45fad905`（实库累计覆盖 **28/33**）、MySQL 夹具可重复性 `a3cbeb7d`（`msg_8990735a7967`，`#52 e657`，`/tmp` MySQL `9/9` PASS + `#52 e684` API 契约基线），以及 **`Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba`**（`msg_9861a972e804`，`#52 e738`，单文件 `scripts/asgi-chat-network.cjs` `+108/-22`，file-backed SQLite 827 迁移 + Redis 8.12.2 + 双 Daphne 4.2.3 `1/1 PASS`、`node --check` 0、`chat.test_reception` `7/7`；**WSL/Docker 容器启动器在 macOS 本地无 `wsl.exe` 显式标为 UNVERIFIED**）全部 `Done+QA`。
   - **前端（`0605aa5d`）**：**Slice 2 → 11B → `loading-lifecycle`（`f13bd87c`）→ Slice 11C（`7abe1201`）→ Slice 11D（`11b2ed8f`）→ `b99a2760` → Boss 结账去环（`d2d13c81`）→ Admin 收窄（`4309c3b8`）→ 路由边界守卫精炼（`27072a2d`）→ 测试 DOM-Fixture 去重（`9dfa869e`）→ People `CashDepositTopup` 弹窗重连（`7ca00d05`）→ P1 `People.tsx` 边界拆分（`271d2331` `msg_f7e87769a9c4` + `#52 e742`）→ P2 预拆分 `ClaimsPage` 筛选预填（`d09360eb` `msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`）→ P2 `Operations.tsx` 边界拆分（`0ff70ecd` `msg_96b51fe64bff` / `#52 e783` + Chrome/Django `25/25` `#52 e776`）→ 成员设置 `#operation-birthday` 草稿窄修（`Ryuchen/xa-52-member-settings-draft @ 0605aa5d34fd0d66257105c837acfe1d88daf6c2`，父提交 `0ff70ecd`，`2` 文件 `+262/-15`：`OperationConfigPage.tsx` `+20/-11`、`operations-decomposition.test.ts` `+242/-4`，零重复测试文件；独立 QA PASS `msg_9799f5ff0603`：`4/4` typecheck、`383` lint `0` 新增/`0` `no-floating-promises`、`622/622` 单测含 `8/8` `operations-decomposition`、`3/3` 构建、父提交 `0ff70ecd` `4/8` 负对照，仅离线 DOM/Mock API 套件，Chrome/Django 实证另记于 `#52 e770`/`e780`）** 全部 `Done+QA`。
2. **合流验证终审回执与在途合流 QA（已结单检查点、独立预绑定补充与在途派单严格分离）**：
   - **在途合流 QA 派单（Pending Final Receipt）**：**`a1f288b8 + 0605aa5d`**（基于公共基线 `4265b51d`）已派发至 **`bot:共享研发·校验`**，**待最终回执**，不得提前计为 PASS。
   - **最新已结单检查点：`a1f288b8 + 271d2331` 终审回执（`msg_5e06516a7c03` / `#52 e767`，接替原 `msg_a1935216a396` / `#52 e743` 派单；与 `#52 e768` 严格分列）**：零引用变更组装、`107 BE + 266 FE = 373` 条不相交路径、`5,137` 份追踪文件核验、静态守卫、定向后端（`128/130`，`2` MySQL 跳过）、前端（`609/609` 单测、`393` lint、`3/3` 构建）、精确冻结 `28/33` 契约（`22/22` 生产者、`30` 项 Node 断言）**ALL PASS**；**显式保留原始严格离线全量 SQLite 门禁 FAIL**：发现 `7,512`、执行 `7,347`、原始 `677` 失败 / `417` 错误 / `2,005` 跳过，与前轮 **`msg_ab8950b0be64` / `#52 e751`** 仅作计数对比 **`949 -> 949`** 冻结清单项、已执行测试中 **`0 -> 0`** 非冻结业务失败、**`89 -> 89`** 沙箱 `LiveServer` `socket.bind PermissionError`，以及该原始 run 中 **`165`** 个未执行测试体 **`UNVERIFIED`**；**另列独立配置的预绑定补充 `#52 e768`**（在 `a1f288b8 + 271d2331` 与 `a3cbeb7d + 7ca00d05` 两对组合上分别执行：`165` 收集/运行含 `35` 跳过、`42` 通过、`86` 失败、`2` 错误、全部 `88` 失败 ID 冻结、**原始全量门禁仍 FAIL**）。
   - **前轮已清洗检查点：`a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`，替代原阶段回执 `msg_e71355af1ad4`）**：组装/静态/定向后端 `128/130`/前端 `604/604`/冻结 `28/33` 契约/Chrome 首次结账创建+重试/People Chrome `2/2` 及 `3` 项通知 HTTP 预绑定 `127.0.0.1` 重跑 `3/3` **PASS**；保留相同原始严格离线全量 SQLite 失败明细及 `UNVERIFIED` 边界。（更早检查点：`a3cbeb7d + 4309c3b8` `#52 e664` 等）。
3. **当前活跃 Slot 2、后续排队队列与临时实证**：
   - **活跃 Slot 2（P3 `Catalog.tsx` 保持行为不变拆分）**：**`xa-52-p3-catalog`**（基于已通过 QA 的 **`0605aa5d`**）— 保留 `10` 个值导出 + `2` 个类型导出、`#52 e776` 核定的 **`16` 个实际 Catalog 调用方文件**、**`/promotions` 与 `/service-items`** 路由及 `#52 e725` 审核状态所有权基线（附 `#52 e773` `ServicesPage` `25 GET / 0 写` Chrome/Django 基线与 `#52 e775` 可丢弃玩法行为实证），并**与 `#52 e774` 玩法筛选缺陷严格分离**。
   - **紧接排队与临时测试**：独立积压 **`#52 e774`**（已复现的玩法筛选选中遮蔽）→ **P4 `boss/community.tsx`**（附 `#52 e728` 9 路由读取、`#52 e732` 独立受限抽奖标记修复，以及未来 P4 浏览器矩阵中**严格分列**的 **`#52 e762`**〔真实单抽提交、响应丢失重载、同 ID 重试：`1` 抽 / `1` 批次 / `1000->900` 扣减 / `1` 奖品〕与 **`#52 e781`**〔十连抽提交、响应丢失与同 ID 重放、有序抽取及**第十抽非积分保底，明确区分于累计保底**〕）；另记 **`#52 e784`**（临时 VIP 预览测试，精确候选重跑仍待执行）。
4. **显式延后与独立观察边界**：**`D-01`..`D-09`**、**5 项遗留政策假设**、**`admin/Orders.tsx` 状态日志 `enumLabel` 文案复核**、`a1f288b8` WSL/Docker 容器启动器（macOS 无 `wsl.exe`）、`0605aa5d` `msg_9799f5ff0603` 仅离线 DOM/Mock API 范围（Chrome/Django 另见 `#52 e770`/`e780`）、`#52 e784` 临时 VIP 预览测试精确候选重跑、`#52 e767` 与 `#52 e751` 所列 `UNVERIFIED` 项（含 `#52 e768` 预绑定补充后原始全量门禁仍 FAIL）、`#52 e752` 受限后端预绑定监听与过期状态 `409` 详情观察之独立边界、port `13306` / `deploy/local-validation.sh:67-70` / 替代混赛已结算交错以及 Owner 合入/推送/发布审批门禁（`#38` 维持 `Canceled`）均继续显式保留。

---

## 3. 剩余大页拆分重排（按耦合度与变更频率，并纳入 `#52 e686`/`e721`–`e785` 实证与验证计划）

继 **Slice 11A–11D**、**路由边界守卫精炼（`27072a2d`）**、**测试 DOM-Fixture 去重（`9dfa869e`）**、**People `CashDepositTopup` 弹窗重连（`7ca00d05` · `#52 e723`）**、**P1 `People.tsx` 边界拆分（`271d2331` · `msg_f7e87769a9c4` + `#52 e742`）**、**P2 预拆分 `ClaimsPage` 筛选预填（`d09360eb` · `msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`）**、**P2 `Operations.tsx` 边界拆分（`0ff70ecd` · `msg_96b51fe64bff` / `#52 e783` + `#52 e776`）** 与 **成员设置 `#operation-birthday` 草稿窄修（`0605aa5d` · `msg_9799f5ff0603`）** 依次通过独立 QA 后，**Slot 2 P3 `Catalog.tsx` 保持行为不变拆分（`xa-52-p3-catalog`）已在 `0605aa5d` 上正式启动**，P1–P4 实测与排期状态如下：

| 重排优先级 | 页面文件（Batch 1 实测行数） | 精确公开边界、实证基线与依赖/持久化约束 | 建议拆解策略与验证计划（不改路由与契约） |
| --- | --- | --- | --- |
| **P1（`Done+QA` · `271d2331`）** | **`fronted/admin/src/pages/People.tsx`**（3,008L → `7ca00d05` 3,012L → **4L**） | **`Ryuchen/xa-52-p1-people @ 271d2331`** 已获独立 QA PASS（`msg_f7e87769a9c4`，另行绑定独立浏览器实证 `#52 e742`）：`21` 文件 `+4560/-3014`，`People.tsx` 收口为 **4 LOC** 薄入口导出壳 + **18 个私有子模块（<= 384 LOC）**，ESLint `396 -> 393`，`609/609` 单测（`5/5 people-decomposition`、`4/4 people-deposit-dialog`）。 | 已验证：共享 `page-boundary-helper` 守卫、`UsersPage` / `EscortsPage` / `RegistrationsPage` 公开导出边界、`Store-key` 回落、活跃草稿隔离与 `CashDepositTopup` 弹窗回归均保持通过。 |
| **P2（`Done+QA` · 预填 `d09360eb` → 拆分 `0ff70ecd` → 窄修 `0605aa5d`）** | **`fronted/admin/src/pages/Operations.tsx`**（3,924L → **3L**） | 精确导出默认 **`ClubOperationsPage`** 与命名导出 **`OperationPage`**、**`CheckinPage`**，覆盖 **14 个唯一 `operationPages` 路由目标**及既有 **feed 例外**（`#52 e686`，`/promotions`/优惠券/横幅属 `Catalog.tsx`）；覆盖 **`#52 e721` / `e722`**、**`d09360eb`** 预填（`msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`）、**`#52 e752`**（路由/权限外壳、`ClaimsPage` 查询/详情/草稿、process 上的 **`expected_details`** / **`expected_status`** / **`expected_terms`** 与 tag 动作上的 **`expected_tag`**〔`Operations` 无 `expected_version` 字段〕、**`3` 处 `MutationInline` 调用方**；受限后端预绑定监听与过期状态 `409` 详情观察独立于合流门禁与浏览器基线保留）与 **`#52 e755`**（P2 草稿持久化）。<br>**P2 拆分（`Done+QA`）**：**`Ryuchen/xa-52-p2-operations @ 0ff70ecdb657e5de0a4b630cce544e057e7a70aa`**（父提交 `d09360eb`；`19` 文件 `+5594/-3929`，`Operations.tsx` `3,924 -> 3 LOC` 桶入口 + **`16` 个子模块 `<= 465 LOC`**，ESLint `393 -> 383`）获独立 QA PASS **`msg_96b51fe64bff` / `#52 e783`**（`4/4` typecheck、`383` lint、`619/619` 单测、`3/3` 构建）+ Chrome/Django **`25/25` 零写入重放与快照匹配实证 `#52 e776`**。<br>**成员设置窄修（`Done+QA`）**：**`Ryuchen/xa-52-member-settings-draft @ 0605aa5d34fd0d66257105c837acfe1d88daf6c2`**（父提交 `0ff70ecd`；`2` 文件 `+262/-15`：`OperationConfigPage.tsx` `+20/-11`、`operations-decomposition.test.ts` `+242/-4`，零重复测试文件）获独立 QA PASS **`msg_9799f5ff0603`**（`4/4` typecheck、`383` lint `0` 新增/`0` `no-floating-promises`、`622/622` 单测含 `8/8` `operations-decomposition`、`3/3` 构建；验证 `#operation-birthday` 编辑/保存 `2->3` 与未变 8 字段 `PUT`、零写入重置 `6/S2->2/S1`、提交后 `503` 草稿与锁定保留、失败重读保留、成功重读采纳快照 `4` 并保留共享待审区、显式 `核对后解除` 解锁且 `PUT` 计数=`1`；父提交 `0ff70ecd` `4/8` 负对照；**仅离线 DOM/Mock API 套件**，Chrome/Django 实证另记于 **`#52 e770` / `#52 e780`**）。 | 已验证并收口；`a1f288b8 + 0605aa5d` 合流 QA 已派发 `bot:共享研发·校验`（待最终回执）。 |
| **P3（活跃 Slot 2 `xa-52-p3-catalog` 进行中 + 独立玩法筛选积压）** | **`fronted/admin/src/pages/Catalog.tsx`**（4,706L） | **原始行数全端最大**，实际统筹商品/分类/玩法/分级及 **`/promotions`、`/service-items`、优惠券（`/coupons`）、横幅（`/banners`）路由**；共有 **10 个值导出 + 2 个类型导出**，其中 **`ResourcePage` 与 `useSourceReviewState` 存在跨页面消费方**（`#52 e686`）；**`#52 e725`** 补记 `/promotions` 精确路由与审核状态所有权基线；**`#52 e773`** 记录 `d09360eb + a1f288b8` 上 `ServicesPage` Chrome/Django 基线（`25` GET / `0` 写）；**`#52 e775`** 记录可丢弃玩法行为实证（disposable gameplay behavior proof）；**`#52 e776`** 核定 P3 范围的 **`16` 个实际 Catalog 调用方文件**。<br>**独立积压（禁止混入 P3 拆分）**：**`#52 e774`** 记录已复现的玩法筛选选中遮蔽（gameplay filter selection masking），单独排队处理。 | 当前活跃 Slot 2 **`xa-52-p3-catalog`**（基于已验收 `0605aa5d`）：在不破坏 `10` 值 + `2` 类型公开导出（特别是 `ResourcePage`、`useSourceReviewState`、`#52 e776` 核定的 `16` 个实际 Catalog 调用方文件、**`/promotions` 与 `/service-items`** 及 `#52 e725` 审核状态所有权边界）的前提下按资源配置域拆出私有子模块（保持行为不变，**不夹带 `#52 e774` 玩法筛选缺陷修改**）。 |
| **P4（排队 + 邻接独立标记修复候选）** | **`fronted/boss/src/business/community.tsx`**（1,915L） | 实为会员、签到、成就、排行、券、收藏、积分、领奖、抽奖 **9 个独立页面**合并在同一文件（**`#52 e728`** 补记 9 条 Boss 社区路由读取基线），跨视图共享状态耦合度最低。<br>**未来 P4 浏览器矩阵（严格分列）**：**`#52 e762`** 记录真实单抽提交、响应丢失重载及同 ID 重试返回相同结果实证（`1` 次抽奖 / `1` 个批次 / `1000 -> 900` 扣减 / `1` 份奖品）；**`#52 e781`** 与 `e762` 分列，记录十连抽提交、响应丢失与同 ID 重放、有序抽取及**第十抽非积分保底（tenth-draw non-points guarantee），明确区分于累计保底（cumulative pity）**。<br>**邻接独立候选**：**`#52 e732`** 为紧邻 P4 的受限抽奖标记修复（修复拼接舞台类名 token 缺陷与空白，恢复基础网格与独立 `reduced-motion` 类，**与 P4 页面拆分严格区分**）。 | 机械拆分为独立页面组件文件并保留 9 路由读取、`#52 e762`/`e781` 抽奖契约行为与既有导出面；**`#52 e732` 抽奖标记修复与 P4 拆分保持分立**，同时保留抽奖回执恢复、已存/系统动效偏好、CSS 行为与可访问性检查。 |

---

## 4. 一次性零引用变更合流验证规程（当前已结单 `a1f288b8 + 271d2331` 与在途 `a1f288b8 + 0605aa5d`）

> [!NOTE]
> **`a1f288b8 + 271d2331`** 已收终审回执（**`msg_5e06516a7c03` / `#52 e767`**，接替原 `msg_a1935216a396` / `#52 e743` 派单，与 **`#52 e768`** 独立预绑定补充严格分列，见第 5.1 节；前轮 `a3cbeb7d + 7ca00d05` 为 `msg_ab8950b0be64` / `#52 e751`，见第 5.2 节）。目前成员设置 `#operation-birthday` 草稿窄修（`0605aa5d`）已获独立 QA PASS（`msg_9799f5ff0603`），**`a1f288b8 + 0605aa5d` 合流验证已基于 `4265b51d` 派发至 `bot:共享研发·校验`（待最终回执，见第 5.0 节）**；后续 P3/P4 验收后亦按本规程执行，全程零仓库引用变更：

### 4.1 严格前置条件

1. **公共基线与后端末端**：`BASE_SHA=4265b51d70071344ae4feedaca34358d5f1d9bbe`，`BACKEND_TIP=a1f288b88fa3d206652a1629e050da55580138ba`（`Ryuchen/xa-52-redis-chat-driver`，含 `a3cbeb7d` 全部提交）。
2. **前端末端显式校验**：`FRONTEND_TIP` 必须显式传入并校验为**已完成独立 QA 且结果为 PASS** 的已验收前端末端（当前已验收末端为 **`0605aa5d34fd0d66257105c837acfe1d88daf6c2`**，或后续 P3/P4 验收后的前端末端）。
3. **证据分离原则**：**独立分支 QA 证据**、**在途待最终回执派单 `a1f288b8 + 0605aa5d`（`bot:共享研发·校验`）**、**最新已结单合流 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`，含原始严格离线全量 SQLite FAIL 及与 `msg_ab8950b0be64` 计数对比）**、**独立配置的预绑定补充（`#52 e768`，严格分列）**、**前轮 `a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`）**、**历史检查点（`a3cbeb7d + 4309c3b8` `#52 e664`、`45fad905 + f13bd87c`、`ba8a2961 + aa6548a4`）**、**分项浏览器与局部/临时/未来实证（`#52 e742`、`e753`、`e755`、`e760`、`e762`、`e769`、`e770`、`e773`–`e776`、`e780`、`e781`、`e783`–`e785`、`e666`/`e668`/`e684`/`e721`–`e737`）** 以及 **`#52 e752` 受限后端预绑定监听与过期状态 `409` 详情观察** 必须分节独立记录，严禁混同。

### 4.2 操作步骤（含路径互斥预检，零仓库引用变更）

```sh
# 0. 在只读源仓库锁定公共基线、后端末端与待验前端末端（显式校验，禁止未赋值运行）
BASE_SHA="4265b51d70071344ae4feedaca34358d5f1d9bbe"
BACKEND_TIP="a1f288b88fa3d206652a1629e050da55580138ba"
FRONTEND_TIP="${FRONTEND_TIP:?set verified frontend tip SHA (0605aa5d or subsequent P3/P4 QA PASS)}"

git rev-parse --verify "${BASE_SHA}^{commit}"
git rev-parse --verify "${BACKEND_TIP}^{commit}"
git rev-parse --verify "${FRONTEND_TIP}^{commit}"

# 1. 先做路径集不相交硬检查（必须在 git apply --check 之前执行，交集必须为空）
OVERLAP="$(comm -12 \
  <(git diff --name-only "$BASE_SHA..$BACKEND_TIP" | sort -u) \
  <(git diff --name-only "$BASE_SHA..$FRONTEND_TIP" | sort -u))"
if [ -n "$OVERLAP" ]; then
  printf 'ERROR: overlapping paths between backend and frontend lineages:\n%s\n' "$OVERLAP" >&2
  exit 1
fi

# 2. 创建一次性隔离临时目录（不创建任何 git worktree 或 branch ref）
TMP_COMBINED="$(mktemp -d /tmp/xa-52-combined-qa.XXXXXX)"

# 3. 导出后端末端到临时目录，并应用前端谱系补丁（先 --check 再正式 apply）
git archive "$BACKEND_TIP" | tar -x -C "$TMP_COMBINED"
git diff "$BASE_SHA..$FRONTEND_TIP" > "$TMP_COMBINED/.frontend-lineage.patch"
(
  cd "$TMP_COMBINED" &&
  git apply --check .frontend-lineage.patch &&
  git apply .frontend-lineage.patch &&
  rm -f .frontend-lineage.patch
)
```

> **依赖挂载提示**：`git archive` 导出的目录不含 `node_modules` 或虚拟环境，也不含 `.git`。若前端构建/测试脚本或工具链需要依赖目录，应在 `$TMP_COMBINED` 内按隔离方式安装或只读链接依赖（严禁回写源工作树与 `git` 引用）。

### 4.3 联合验证清单（全部在 `$TMP_COMBINED` 内执行）

| 验证维度 | 执行检查项（在 `$TMP_COMBINED` 根目录） | 合格标准 |
| --- | --- | --- |
| **路径互斥与补丁洁净度** | `comm -12` 比对 `BASE_SHA..BACKEND_TIP` 与 `BASE_SHA..FRONTEND_TIP` 改动路径集为空，再执行 `git apply --check`；核对后端域（`.github/workflows/ci.yml`、`services/backend/**`、`scripts/check_canonical_digests.py`、`scripts/fronted-provider-contracts.mjs` 等后端/夹具改动）与前端域（`fronted/**`、`packages/money/**`）严格互斥 | `comm -12` 为空、0 冲突、0 漏片 |
| **后端静态与守卫** | `python3 scripts/check_canonical_digests.py`、`python3 scripts/check_backend_layering.py`、`ruff check`、双端 `makemigrations --check --dry-run` | 0 违例、0 新增迁移 |
| **后端基线与治理套** | `python manage.py test config.test_architecture_baseline --settings=config.test_settings --noinput`，以及治理/夹具单测与 `#51` 双店结账冒烟 | 100% PASS |
| **前端类型、Lint 与守卫** | `shared`/`admin`/`boss`/`provider` 4/4 `typecheck`、全端 `eslint-baseline` 校验（`no-floating-promises` = 0）、`ui-dedup`、`@xa/money`、`Support`/`Financials` 结构守卫与单实例守卫 | 4/4 typecheck、0 基线回退 |
| **前端全量单测与构建** | 前端全量单元测试（`622+` 项）+ 三端构建 + 构建产物 Tailwind 工具类完整度检查 + 共享 `ts-module-graph.ts` / `page-boundary-helper` / `dom-fixture.ts` 守卫 + 定向实库夹具契约 | 全量 PASS、3/3 build 完整 |
| **补充真实环境（按环境可用性标注）** | 真实浏览器 E2E、MySQL 行锁与并发（`TestMySQL` / `TestMulti`）、Redis/容器套件、远端 GitHub Actions / Node 22 CI | 实测通过；未执行项须明确标注 `Unverified` |

### 4.4 清理与留证收尾

```sh
# 4. 收集完日志与结果摘要后，立即删除一次性导出目录
rm -rf "$TMP_COMBINED"

# 5. 核对源仓库未产生任何分支、标签或工作树变更
git status --short --branch
git branch --list 'xa-52-*' 'Ryuchen/xa-52-*'
```

- **放行权限**：一次性隔离合流验证通过仅满足技术前置条件；**真实合并分支、推送远端、创建 PR 与部署仍须 Owner 单独批准**。

---

## 5. 已执行的合流预演实证、终审回执与阶段附证（独立于单分支 QA）

> [!IMPORTANT]
> 本节严格分列记录：**（5.0）在途合流 QA 派单 `a1f288b8 + 0605aa5d`（已派发 `bot:共享研发·校验`，待最终回执）**、**（5.1）最新已结单合流回执 `a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`，保留原始严格离线全量 SQLite FAIL 及与 `msg_ab8950b0be64` 计数对比）与独立预绑定补充（`#52 e768`，严格分列）**、**（5.2）前轮已清洗合流回执 `a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`）**、**（5.3）更早历史合流检查点（`a3cbeb7d + 4309c3b8` `#52 e664`、`45fad905 + f13bd87c`、`ba8a2961 + aa6548a4`）、独立浏览器/临时实证（`#52 e742`/`e753`/`e762`/`e769`–`e770`/`e773`–`e776`/`e780`/`e781`/`e783`–`e785`）与受限范围观测（`#52 e752`）**；所有实证均与单分支独立 QA 分开记账。

### 5.0 在途合流 QA 派单：`a1f288b8 + 0605aa5d`（`Pending Final Receipt`）

- **检查点锚点与派单对象**：`BASE_SHA = 4265b51d70071344ae4feedaca34358d5f1d9bbe`，`BACKEND_TIP = a1f288b88fa3d206652a1629e050da55580138ba`，`FRONTEND_TIP = 0605aa5d34fd0d66257105c837acfe1d88daf6c2`；已派发至 **`bot:共享研发·校验`**，当前处于 **`Pending Final Receipt`（待最终回执）**，不得提前计为 PASS。

### 5.1 最新已结单合流回执：`a1f288b8 + 271d2331`（`msg_5e06516a7c03` / `#52 e767`）与独立预绑定补充（`#52 e768`）

- **检查点锚点与回执**：`BACKEND_TIP = a1f288b88fa3d206652a1629e050da55580138ba`，`FRONTEND_TIP = 271d2331a71ab98329e211745944aef6940d6e7a`；派单 `msg_a1935216a396`（`#52 e743`），**已收精确终审裁决回执 `msg_5e06516a7c03` / `#52 e767`**（按 `#52 e785` 严格与 `#52 e768` 分列）。
- **组装、静态、定向后端、前端与冻结契约（ALL PASS）**：
  - 零引用变更组装、`107 BE + 266 FE = 373` 条互不相交路径、`5,137` 份追踪文件核验；
  - 静态守卫与定向后端：**`128/130`**（`2` 项 MySQL 跳过）；
  - 前端：**`609/609`** 单测、**`393`** lint、**`3/3`** 构建；
  - 精确冻结 **`28/33`** 契约：**`22/22`** 生产者、**`30`** 项 Node 断言。
- **显式保留的原始严格离线全量 SQLite 门禁 FAIL（`#52 e767` / `msg_5e06516a7c03`）**：
  - 发现 **`7,512`** 项、执行 **`7,347`** 项；原始 **`677` 失败 / `417` 错误 / `2,005` 跳过**；
  - **与已清洗前轮 `msg_ab8950b0be64`（`#52 e751`）仅作计数对比**：**`949 -> 949`** 命中冻结已知失败清单、已执行测试中 **`0 -> 0`** 项非冻结业务失败、**`89 -> 89`** 项沙箱 `LiveServer setUpClass socket.bind PermissionError`，该原始 run 内另有 **`165`** 个未执行测试体标为 **`UNVERIFIED`**；
- **独立配置的预绑定补充（`#52 e768`，严格与 `e767`/`msg_5e06516a7c03` 分列）**：
  - 在 **`a1f288b8 + 271d2331` 与 `a3cbeb7d + 7ca00d05` 两对组合**上分别执行的独立配置预绑定补充：每对组合均收集并运行 **`165`** 项（含 **`35`** 跳过）、**`42`** 通过、**`86`** 失败、**`2`** 错误；全部 **`88`** 个失败 ID（`86 + 2`）均命中冻结已知失败清单，**原始全量门禁仍为 FAIL**；
  - 其余受沙箱阻断 `LiveServer` 覆盖、合流快照真实 MySQL/Redis、远端 GitHub Actions / Node 22 与 Owner 合入门禁继续标为 **`UNVERIFIED`**；**`a1f288b8 + 0605aa5d` 已派发 `bot:共享研发·校验`（见第 5.0 节，待最终回执）**。

### 5.2 前轮已清洗合流回执：`a3cbeb7d + 7ca00d05`（`msg_ab8950b0be64` / `#52 e751`，替代原阶段回执 `msg_e71355af1ad4`）

- **检查点锚点与回执**：`BACKEND_TIP = a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd`，`FRONTEND_TIP = 7ca00d05c95a6da224590df490452806dc01682e`；最终回执 **`msg_ab8950b0be64` / `#52 e751`**。
- **组装、静态、前端、契约与 Chrome 检查（ALL PASS）**：
  - 组装 / 静态 / 定向后端：**`128/130`**（`2` 项 MySQL 跳过）；
  - 前端：**`604/604`** 单测、**`396`** lint、**`3/3`** 构建；
  - 冻结 **`28/33`** 契约：**`22/22`** 生产者、**`30`** 项 Node 断言；
  - Chrome 首次结账创建+重试：**`1`** 笔 `Order`、**`1`** 笔 `PAY`、**`1`** 个请求键、余额 **`100000 -> 80000`**、HTTP **`409 FUND_ALREADY_PROCESSED`** 返回原回执；
  - **People Chrome `2/2`**：全部 **PASS**。
- **原始严格离线全量 SQLite 失败明细（前轮基准）**：
  - 发现 **`7,512`** 项、执行 **`7,347`** 项；原始 **`677` 失败 / `417` 错误 / `2,005` 跳过**；
  - 去重后 **`949`** 项命中冻结已知失败清单，已执行测试中 **`0`** 项非冻结业务失败，**`89`** 项非清单错误**全部为 `LiveServer setUpClass socket.bind PermissionError [Errno 1]`**，另有 **`165`** 个未执行测试体；
  - **`3`** 项通知 HTTP 用例通过单次预绑定 `127.0.0.1` 监听器重跑 **`3/3 PASS`**；
  - 其余受沙箱阻断的 `LiveServer` 覆盖、合流快照上的真实 MySQL/Redis、远端 GitHub Actions / Node 22 与 Owner 合入门禁显式记录为 **`UNVERIFIED`**。

### 5.3 历史检查点、独立浏览器实证与受限范围观测边界

- **历史阶段性合成浏览器检查点 PASS（`a3cbeb7d + 4309c3b8` · `#52 e664`）**：`BACKEND_TIP = a3cbeb7d` + `FRONTEND_TIP = 4309c3b8`，合成浏览器首次结账下单创建与响应丢失恢复 PASS（1 笔 `Order`/`PAY` 与 1 笔扣款；独立基线：`#52 e666` People 失效基线、`#52 e668` 本地预检、`#52 e684` `a3cbeb7d` API 契约基线）。
- **历史零引用变更合流预演 #2 PASS（`45fad905 + f13bd87c` · `msg_589c7af1548d` §B）**：`comm -12` `0` 重叠（104 后端 / 205 前端），`309/309` 改动路径字节/权限一致，规范摘要 `0`/分层 `127/127`/`node --check`/双端 `makemigrations` `0`/Ruff 102 文件 `0`（存量 `315` vs `317`）/`116/116` 后端单测/`5/5` `#51` 冒烟/`4/4` typecheck/`398/398` lint/`572/572` 单测/`3/3` 构建（`363/363` Tailwind 选择器）/`4/4` Node 契约 PASS，65 引用 与 22 worktree 零污染。
- **历史合流预演 #1 PASS（`ba8a2961 + aa6548a4` · `msg_fe3c394f1934` §B）**：`comm -12` `0` 重叠、`5,044/5,044` blob 一致、`115/115` 后端单测 `16.246s`、`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建 PASS；另有早期中期 Release 预检 PASS（`msg_c7f239ebd430`）与 `#52` 阶段实库附证 `e585`。
- **真机/本地浏览器与独立观测锚点**：`msg_f65a40bfac28`（**三版本修复前复现**）与 **`msg_eafe9491bb32`**（**`f13bd87c` 修复后重跑实测**）、`msg_ad38ba07ee0e`（Chrome 158 复核 `11b2ed8f` 4/4 PASS / 29/29 GET）、`msg_45138f16f33e`（`#52 e647` Chrome/Django 双店 9/9 PASS / 89/89 HTTP）、`msg_9160e94eeb1e`（`#52 e656` Chrome 158 + Django `45fad905` 报价/核验 PASS / 0 浏览器下单）、**`#52 e742`**（P1 `People.tsx` `271d2331` 单独绑定的浏览器实证）、**`#52 e753`**（P2 `ClaimsPage` 预填 `d09360eb` 精确本地浏览器实证，另具独立 QA PASS `msg_6dcfbe2df2a8` / `#52 e760`）、**`#52 e776`**（P2 `Operations.tsx` `0ff70ecd` 单独附带的精确 `0ff70ecd + a1f288b8` `25/25` Chrome/Django 零写入快照匹配重放，并据 `#52 e785` 核定 P3 范围的 **`16` 个实际 Catalog 调用方文件**；另具独立 QA PASS `msg_96b51fe64bff` / `#52 e783`）、**`#52 e769` / `e770` / `e780`**（`0ff70ecd` 原样保留既有 `#operation-birthday` 草稿缺陷 `e769`，现已由 `xa-52-member-settings-draft @ 0605aa5d`〔`msg_9799f5ff0603`，仅离线 DOM/Mock API 套件〕完成窄修；真实 Chrome/Django 实证另记于 `e770` / `e780`：编辑/保存、零写入重置、提交后 `503`、失败重读保留草稿与锁定、成功重读应用已保存快照并保留共享待审区、`核对后解除` 显式解锁且不再发 `PUT`）、**`#52 e773` / `e774` / `e775`**（P3 `Catalog.tsx` 相关基线：`e773` `d09360eb + a1f288b8` 上 `ServicesPage` `25 GET / 0 写` Chrome/Django 基线；`e774` 已复现玩法筛选选中遮蔽，**独立排队于保持行为不变的 P3 结构拆分之外**；`e775` 按 `#52 e785` 精度修正为**可丢弃玩法行为实证（disposable gameplay behavior proof）**，而 `16` 个实际 Catalog 调用方文件由 `#52 e776` 核定，正由活跃 Slot 2 `xa-52-p3-catalog` 在 `0605aa5d` 上承接并保留 `/promotions` 与 `/service-items`）、**`#52 e762` 与 `#52 e781`**（未来 P4 浏览器矩阵严格分列：**`#52 e762`** 为排队 P4 真实单抽提交、响应丢失重载及同 ID 重试返回相同结果：`1` 抽 / `1` 批次 / `1000->900` 扣减 / `1` 奖品；**`#52 e781`** 为十连抽提交、响应丢失与同 ID 重放、有序抽取及**第十抽非积分保底〔tenth-draw non-points guarantee〕，明确区分于累计保底〔cumulative pity〕**）、**`#52 e784`**（**临时 VIP 预览测试，精确候选重跑仍待执行**）、**`#52 e752`**（setup-isolated 后端与依赖所有权，其中受限范围后端预绑定监听与过期状态 `409` 详情观察独立于合流门禁与浏览器基线单独保留）。
- **显式保留的未验证 / 独立边界**：
  - 后端：`a1f288b8` 的 **WSL/Docker 容器启动器在 macOS 本地显式标注为 `UNVERIFIED`（无 `wsl.exe`）**；`a3cbeb7d` 端口 `13306` QA 未直连（为保 Workplace 只读）、未触碰的 `deploy/local-validation.sh:67-70`（`XA_TEST_MYSQL_USER=xa_verify` vs `xa_test*` 守卫错配）、未观测的替代混赛已结算交错路径；**`#52 e752` 受限后端预绑定监听与过期状态 `409` 详情观察不与合流门禁或浏览器基线混用**；
  - 前端：`d2d13c81` 时期的“仅静态边”局限已保留作历史结果并明确被 **`27072a2d`** 取代（`msg_f29bc09e9377`：页面边界守卫与工作区依赖守卫现双双拒止可解析字符串字面量 `import()` 运行时循环），仅**计算型 / 非字面量动态 `import(expr)`** 仍处于静态图之外；`0605aa5d` `msg_9799f5ff0603` 仅为离线 DOM/Mock API 套件（Chrome/Django 实证另记于 `#52 e770`/`e780`）；**`#52 e784` 临时 VIP 预览测试的精确候选重跑仍待执行**；
  - 实库契约累计覆盖 **28/33**，余 **5 项遗留政策假设**（`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`、`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`）；
  - `a1f288b8 + 0605aa5d` 已派发 `bot:共享研发·校验`（**待最终回执**）；`#52 e767` / `msg_5e06516a7c03` 与 `#52 e751` 中标为 **`UNVERIFIED`** 的原始 `165` 个未执行测试体（独立配置的预绑定补充 `#52 e768` 虽收集/运行 `165` 项但**原始全量门禁仍 FAIL**）、其余受沙箱阻断 `LiveServer` 覆盖、合流快照上的真实 MySQL/Redis、远端 GitHub Actions / Node 22 CI、`admin/Orders.tsx` `enumLabel` 文案复核、`D-01`..`D-09` 及 Owner 合入/推送/发布门禁（`#38` 维持 `Canceled`）。
