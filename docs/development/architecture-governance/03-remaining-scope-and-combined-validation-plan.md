# 12 域剩余范围审计与一次性隔离合流验证方案

> **审计基准与适用边界（严格区分已 QA、待决合流与在途切片）**
> - **后端已通过独立 QA 末端**：`Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba`（Slice 1 → 8 → 5(BE)+6 → 12 `ba8a2961` + 日志零改动审计 → `fe6e8f99` → `45fad905` → `a3cbeb7d` `msg_8990735a7967` `#52 e657` + `#52 e684` API 契约基线 → **`a1f288b8`** `msg_9861a972e804` `#52 e738`；**WSL/Docker 容器启动器在 macOS 本地无 `wsl.exe` 显式标注为 UNVERIFIED**）
> - **前端已通过独立 QA 末端**：`7ca00d05c95a6da224590df490452806dc01682e`（Slice 2 → ... → `f13bd87c` → **11C** `7abe1201` → **11D** `11b2ed8f` → `b99a2760` → **Boss 结账去环** `d2d13c81` → **Admin 收窄** `4309c3b8` → **路由边界守卫精炼** `27072a2d` → **测试 DOM-Fixture 去重** `9dfa869e` `msg_464941b8ed17` → **People 弹窗重连** `7ca00d05` `msg_2491e6797f81` `#52 e723`）；**当前活跃 Slot 2**：`xa-52-p1-people`（`dispatch:ctx_f857c01275b8`，基于 `7ca00d05`）
> - **合流检查点与待决合流 QA（严格分列）**：已结单的最新合流检查点仍为 `a3cbeb7d + 4309c3b8`（`#52 e664`）；已对 `a3cbeb7d + 7ca00d05` 派发一次性零引用变更合流 QA（`msg_e53cfa2c291c`），目前**尚待最终全量 7,512 项 SQLite 套件裁决**（阶段回执 `msg_e71355af1ad4`，暂不视作已结单 PASS）；在 Slot 2 P1 `xa-52-p1-people` 通过独立 QA 后，下一次合流验证将使用届时已验收的后端末端（**`a1f288b8`**）与已验收前端末端
> - **前置台账**：[01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) · [02-progress-and-lineage.md](02-progress-and-lineage.md) · [ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md) · [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) · [ADR 0003](adr/0003-admin-dispatch-narrowing-and-runtime-cycles.md)

---

## 1. 原 #52 十二个覆盖域逐域审计

下表逐一盘点原 XA #52 治理盘点覆盖的 **12 个工程域**，明确区分三件事：**① #52 已经通过切片与守卫锁住的部分**、**② 不触发库表迁移与业务改口前提下仍可考虑的可逆安全切片（按证据优先级排序）**、**③ 必须交由 Owner / 架构拍板而严禁擅自推进的延后项（`D-01`..`D-09`）**。

| 序号 | 覆盖域 | #52 已收敛内容与自动化守卫 | 剩余可逆安全切片（按证据排序） | 显式延后与需拍板项（含决策 Owner） |
| --- | --- | --- | --- | --- |
| **1** | **UI 与设计系统**<br>*(UI & design system)* | **Slice 3 / 7 / 11A / 11B / 11C（`7abe1201`）/ 11D（`11b2ed8f`）**：均 `Done+QA`。<br>**Boss 结账去环（`d2d13c81` · QA PASS `msg_9160e94eeb1e`）**：`boss/App.tsx` 与 `commerce.tsx` 去环（Chrome 158 + Django `45fad905` 冒烟 PASS）。<br>**路由边界守卫精炼（`27072a2d` · QA PASS `msg_f29bc09e9377`）**：8 个测试文件（`+1260/-631`），抽取共享 TS AST 图引擎 `ts-module-graph.ts`，与 `runtime-dependency-cycles.test.ts` 协同取代脆弱 `readdirSync`/`deepEqual` 清单断言；**`#52 e686`** 核实 `People`/`Operations`/`Catalog` 精确公开导出边界；**`#52 e725`** 补记 Catalog `/promotions` 路由与审核状态所有权基线；**`#52 e728`** 补记 9 条 Boss 社区路由读取。<br>**People 弹窗重连（`7ca00d05` · QA PASS `msg_2491e6797f81` · `#52 e723`）**：`People.tsx`（`+7/-3`）+ `people-deposit-dialog.test.ts` 将 `CashDepositTopup` 接回 `EscortsPage` 并退役不可达 `UsersPage` 挂载点（真实 Chrome/Django 只读与合成 503 恢复 PASS）。 | 1. **活跃 Slot 2（`xa-52-p1-people` · `ctx_f857c01275b8`）**：基于 `7ca00d05` 推进 **P1 `People.tsx`** 边界拆分。<br>2. **排队 — Slice 11 剩余大页与独立候选修补（第 3 节）**：`Operations.tsx`（含与 P2 拆分独立验证的 **`#52 e737`** `ClaimsPage` 两初始值筛选预填修复）、`Catalog.tsx`（`#52 e725`）、`boss/community.tsx`（含紧邻 P4 但独立于拆分的 **`#52 e732`** 受限抽奖标记修复）。 | **D-08**：`boss` 与 `provider` 间其余 14 个同构但与 `admin` 桌面密度不同的 UI 组件是否收口共享。<br>**决策 Owner**：前端团队负责人 + 产品负责人。 |
| **2** | **领域模型**<br>*(Domain models)* | **Slice 8（`50747124`）**：在**零迁移**前提下提取 `site_messages/delivery.py` 深模块，清理 39 个 `*_notice.py` 重复投递骨架并加 AST 守卫。<br>**Slice 5(BE)（`d79dd841`）**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 的 `COIN_UNIT` 收敛至 `wallet.money.LEGACY_COIN_UNITS`。 | **无剩余低风险安全切片**。剩余领域重复均紧贴核心资金口径、三轨契约或大规模表合并，无法在不做迁移或长篇特性测试前提下安全合并。 | **D-02**：合并 `site_messages/models.py` 51 张同构表；<br>**D-04**：抽取 `common/money_kernel/` 并解除 `orders↔wallet`（923+275 边）双向耦合；<br>**D-09**：`orders/` 三轨实现（83/155/20 文件）与零调用契约函数（已拍板冻结保留）。<br>**决策 Owner**：仓库 Owner + 后端负责人（D-04 资金口径需产品复核）。 |
| **3** | **API 契约**<br>*(API contracts)* | **Slice 4+5(FE)（`3e8f640e`）**：`LEGACY_AMOUNT_LIMIT` 收敛至 `@xa/money`，`boss`/`provider` 单例 `createApiClient`。<br>**Slice 1（`81a171cf`）**：响应外壳/错误体守卫纳入 CI。<br>**后端契约夹具（`fe6e8f99` / `45fad905`）**：覆盖率提升至 **28/33**（初始 25/33 `msg_ff260b9bfb94` + `XA_TRANSFERRED_ORDER_JSON` + `XA_TEAM_APPLICATION_LOST_HTTP` & `XA_TEAM_DETAIL_LOST_HTTP`）。 | **无剩余安全契约/夹具切片**。其余 5 项均属遗留业务口径假设，不能靠修改夹具绕过。 | **D-08**：`/api/v1/` 前缀切换。<br>**5 项遗留政策假设（需业务/产品决定）**：3 项旧即时抢单 503（`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`）+ 2 项旧钱包推广收益预期（`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`）。<br>**决策 Owner**：产品负责人 + 前后端负责人 + 仓库 Owner。 |
| **4** | **状态与数据流**<br>*(State & data flow)* | **Slice 4 / 7 / 9 / 10A / 10B / `loading-lifecycle`（`f13bd87c`）/ `b99a2760`**：均 `Done+QA`。<br>**Boss 结账去环（`d2d13c81` 历史静态结果，已于 `27072a2d` 取代）**：`d2d13c81` 阶段曾保留“仅检查静态依赖边（3 处字面量 `import()` 单独扫描 0 循环）”的历史局限；**该局限已于 `27072a2d`（QA PASS `msg_f29bc09e9377`）被明确取代**——借助共享 `ts-module-graph.ts`，**页面边界守卫与工作区依赖守卫现双双拦截可解析字符串字面量 `import()` 调用产生的运行时循环**，仅**计算型 / 非字面量动态 `import(expr)`** 留在静态图之外；`admin` 2 处 `SearchableSelect/business` 与 `PlatformPassRepaymentActions/PlatformPassRepaymentRead` 仍记为非运行时 `type-only-return` 环。<br>**Admin 收窄（`4309c3b8` · QA PASS `msg_c5f3758a612c`）**：`auth.ts` 与 `11b2ed8f` 一致、`Notifications.tsx` 与 `b99a2760` 一致、592/592 单测含 6/6 派单行为检查。<br>**People 弹窗重连（`7ca00d05` · QA PASS `msg_2491e6797f81` · `#52 e723`）**：`CashDepositTopup` 接回 `EscortsPage`（真实 Chrome/Django `a3cbeb7d` 只读 13 GETs / 0 写 & 只读 403 + 合成 post-commit-503 恢复 1 回执 / 1 键 / 1 `DEPOSIT_INCOME` 1234 原始单位 / 0 订单 PASS）。 | 1. **活跃 Slot 2（`xa-52-p1-people` · `ctx_f857c01275b8`）**：基于 `7ca00d05` 拆分 `People.tsx`。<br>2. **排队与独立候选（第 3 节）**：`Operations.tsx`（含 `#52 e721`/`e722` `ClaimsPage` 筛选与独立 feed 授权边界，及独立于拆分的 **`#52 e737`** 两初始值筛选预填修复）、`Catalog.tsx`（含 `#52 e725` 审核状态所有权）、`boss/community.tsx`（含 `#52 e728` 与独立于拆分的 **`#52 e732`** 受限抽奖标记修复）。 | **D-01**：拆分 `orders/views.py`（3,878L / 28 类）；<br>前端 113 处 `localStorage`/`sessionStorage` 与主题键跨版本用户态治理；<br>**`admin/Orders.tsx` 状态日志 `enumLabel` 文案复核**与状态展示口径。<br>**决策 Owner**：仓库 Owner + 产品/前后端负责人。 |
| **5** | **数据访问与缓存**<br>*(Data access & caching)* | **Slice 5(BE)+6（`d79dd841`）**：40 处分步 `json.dumps` 指纹/HMAC（28 模块）迁移至 `common.canonical_json`，`check_canonical_digests.py` 升级 AST 守卫与 6 处棘轮并附字节等价测试；<br>**Slice 8（`50747124`）**：统一 `site_messages` 事务锁与提交后推送入口。 | **无剩余零迁移安全切片**。数据库路由、控制库故障降级快照与行锁并发均强依赖真实 MySQL/Redis 环境。 | **D-03**：打通 `stores/context.py` 无上下文 fail-fast（移除静默回落 `'default'`）与生产常开 `ISOLATED_CONTROL_PLANE`；<br>**未验证边界补课**：Slice 8 在 MySQL 实库下的行锁与并发投递回归（`TestMySQL`）。<br>**决策 Owner**：后端架构负责人 + 仓库 Owner。 |
| **6** | **配置**<br>*(Config)* | **Slice 12（`ba8a2961`）**：收敛碎片化 `*settings*.py` 继承链，保留 39/39 旧模块导入等价（38/39 零有效配置差异，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 预期不同），且 `msg_6f731fcc4e06` 复核 37 模块 74 对成对配置 0 导入失败、100% 保留值与 `CELERY_BEAT_SCHEDULE` 等价（`PRODUCTION_SCHEDULE` 全仓 0 外部调用方），并新增守卫禁止新增 5 行以内克隆文件。 | **无剩余安全切片**。其余配置复杂度主要来自运行期功能开关与 License 权益裁决耦合。 | **D-05**：治理 `config/settings.py` 中 143 处 `env_bool()`（含 47 个 `*RECOVERY*` 开关），建立 `stores/entitlements` 统一权益裁决与三层开关体系。<br>**决策 Owner**：产品/架构负责人 + 仓库 Owner（对应 R3 / M5）。 |
| **7** | **错误与重试**<br>*(Errors & retries)* | **Slice 1（`81a171cf`）**：旧错误体/布尔判定基线测试转为 CI 快速阻断。<br>**Slice 8（`50747124`）**：集中收口 39 个站内通知投递异常封装。<br>**Slice 10A（`aa6548a4`）+ 10B（`7bf4a523`）**：**三端 `no-floating-promises` 全量清零**（`boss` 23→0、`provider` 4→0、`admin` 237→0）。<br>**`loading-lifecycle`（`f13bd87c`）**：`useLoad` 世代守卫与错误态/错误文案保持已获 7/7 生命周期单测锁定。 | **无剩余安全切片**（前端 `no-floating-promises` 已全仓归零，`useLoad` 重载循环与过期结果回写已收口）。 | **D-02**：收口 `CELERY_BEAT_SCHEDULE` 中 27 条 `site_messages.tasks.recover_*` 定时恢复扫描为统一 outbox 调度。<br>**决策 Owner**：后端负责人 + 运维/仓库 Owner。 |
| **8** | **日志与可观测性**<br>*(Logging & observability)* | **Slice 8（`50747124`）**：`site_messages/delivery.py` 已在统一深模块内收敛了 39 个通知路径的投递日志与脱敏异常处理。<br>**只读专项审计（`xa-52-logging-audit @ ba8a2961` · `dispatch:ctx_c49cacea9bbd` · 0 代码改动）**：全面核查 `common/logging_utils.py`、`config/settings.py` `LOGGING`、`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py` 及全部 `assertLogs` / 采集器契约。实证表明：全局 `PlainLogFormatter` 与 `JsonLogFormatter` 已自动执行 `redact_sensitive_urls` 脱敏，而涉事点发出的是非资金 `WARNING`/`ERROR` 诊断日志，其模块 `__name__` logger 受 `assertLogs` 测试与采集器 schema 契约严格锁定。 | **无安全等价收敛切片（审计零改动关闭）**。在未定义新的非资金结构化日志契约并迁移对应 `assertLogs` 测试之前，直接替换 logger 名称或格式会破坏测试与采集器契约，因此不再强行拆片，后端谱系洁净封板于 `ba8a2961`。 | 定义新的非资金结构化日志契约（含 `assertLogs` 测试体系同步迁移与 `trace_id`/`request_id`/`store_slug` 规范）。<br>**决策 Owner**：后端与运维负责人。 |
| **9** | **认证与权限**<br>*(Auth & permissions)* | **Slice 4（`3e8f640e`）**：将 `admin/src/lib/auth.ts` 从 `any` 收紧为强类型会话模型，避免权限字段拼写错误静默传播至 37 个后台页面。 | **无剩余低风险安全切片**。鉴权兼容桥接与跨层权限下沉均会大面积牵动测试基座和领域边界。 | **D-07**：退役 `LEGACY_FORCE_AUTH_COMPAT`（涉及 758 个后端文件与 24 个生产/基类文件），并将 `console/permissions.py` 权限表下沉至 L0/L1 以解除 `orders->console` 反向依赖。<br>**决策 Owner**：安全/后端负责人 + 仓库 Owner。 |
| **10** | **命名与目录结构**<br>*(Naming & directory structure)* | **Slice 3 / 7 / 11A–11D / 12 / `d2d13c81` / `4309c3b8` / `27072a2d` / `9dfa869e` / `7ca00d05` / `a1f288b8`**：已完成 4 个超大页拆解、路由边界守卫、测试 DOM-Fixture、People 弹窗重连及单文件 ASGI Redis 驱动测试更新（`scripts/asgi-chat-network.cjs`）。 | **活跃 Slot 2**：`xa-52-p1-people`（`ctx_f857c01275b8` 基于 `7ca00d05`）；**排队**：`Operations.tsx`、`Catalog.tsx`、`boss/community.tsx`（含第 3 节独立修补候选 `e737` 与 `e732`）。 | **保留不动（第 20 轮已拍板）**：`common/` 内惰性逆向依赖、`common/` 根目录既有测试文件与 `admin/boss/provider` 三端不对称目录格局不作无 Deletion Test 支撑的强行搬迁。<br>**决策 Owner**：仓库 Owner。 |
| **11** | **共享基础设施**<br>*(Shared infrastructure)* | **Slice 2 / 3 / 4+5(FE) / 5(BE)+6 / 7 / 9 / `d2d13c81` / `27072a2d` / `9dfa869e`（QA PASS `msg_464941b8ed17`）**：权威共享设施、共享 TS AST 图引擎 `ts-module-graph.ts` 守卫（静态边与可解析字符串字面量 `import()` 均拦截），以及共享 **`dom-fixture.ts` 测试基础设施**已收敛落定：<br>- 仅改动 6 个测试文件（`+896/-1,246`，整体净 `-350 LOC`，4 套迁移测试 `-1,104 LOC`），含 3 项回滚守卫测试并退役 `dispatch-notice-lifecycle.test.ts` 中未使用的 `authSnapshots`/`authMod` 探针（6 条行为用例逐字节未改）；<br>- **刻意保留独立的第 5 份套组**（`fronted/boss/tests/addon-refund-proposals.test.ts` 逐字节保留未动）：其与 `dom-fixture.ts` 存在不可无风险平滑合并的契约差异（`DomDocument.hidden = true` vs `false`、`DomComment.textContent` 返回 `this.data` vs `""`、`preventDefault()` 门控 `cancelable` 且 `stopPropagation()` 清空 `bubbles`、无条件覆写 `event.target`、额外 `DomNode` 遍历/重挂接与 `DomElement` 表单/命名空间/焦点 API、以及在 `renderToStaticMarkup`/`createRoot` 前安装全局量且不做 teardown）。 | **无剩余安全基础设施重构项**（仅测试 DOM-Shim 去重已于 `9dfa869e` `Done+QA` 收口；第 5 份 `addon-refund-proposals.test.ts` 显式保留独立）。 | **D-04**（`common/money_kernel/`）与 **D-08**（仓库根 `pnpm@9` vs `fronted/` `npm` 双包管理器统一）；以及 `admin` 2 处非运行时 `type-only-return` 循环单独评估。<br>**决策 Owner**：前端/工具链负责人 + 仓库 Owner。 |
| **12** | **测试与构建工具链**<br>*(Test / build toolchain)* | **Slice 1 / 2 → `7ca00d05`**：ESLint 基线维持 **396**（`0` 新增、`0` `no-floating-promises`），前端单测达 **604/604**（`7ca00d05` 新增 4/4 People 测试 + 父提交负对照失败；4/4 typecheck、396/396 lint、3/3 构建 + Chrome/Django 只读与合成 503 恢复 PASS，`msg_2491e6797f81` `#52 e723`）；<br>**后端末端 `a1f288b8`（QA PASS `msg_9861a972e804` · `#52 e738`）**：`scripts/asgi-chat-network.cjs`（`+108/-22`）在 file-backed SQLite `config.asgi_network_test_settings` 全量 827 迁移 + 本地 Redis 8.12.2 + 双 Daphne 4.2.3 下 `1/1 PASS`（vs `a3cbeb7d` 预期 `0/1`）、`node --check` 退出 0、`chat.test_reception` `7/7`；基于 `a3cbeb7d`（`/tmp` MySQL 8.0.46 `9/9 PASS` + `#52 e684` API 契约基线）；<br>**合流实证（严格分列）**：已结单 `a3cbeb7d + 4309c3b8` PASS（`#52 e664`）；**待决合流 `a3cbeb7d + 7ca00d05`**（`msg_e53cfa2c291c`，阶段回执 `msg_e71355af1ad4` 显示 `106 BE / 247 FE` 0 重叠、`27/27` 守卫、`604/604` FE、`28/33` 契约、结账与 People Chrome/Django PASS，**全量 7,512 SQLite 仍在跑测**）。 | 1. **活跃 Slot 2**：`xa-52-p1-people`（`ctx_f857c01275b8`）。<br>2. **待收口**：`a3cbeb7d + 7ca00d05` 合流 QA（`msg_e53cfa2c291c`）最终全量 SQLite 裁决。<br>3. **下一轮合流预演**：待 P1 末端通过 QA 后，将使用届时已验收的后端末端（**`a1f288b8`**）与已验收前端末端。 | **D-06**：修复 `.github/workflows/ci.yml` 中 `Migration chain`（缺 `ClubOperationConfig pk=1` 种子）与 `backend-mysql`（`store_b` 线程局部连接缺陷）两条 `continue-on-error: true` 门禁，并清偿 1,053 条已知失败基线；<br>**未验与错配边界**：**`a1f288b8` WSL/Docker 容器启动器在 macOS 本地无 `wsl.exe` 显式标为 UNVERIFIED**；`deploy/local-validation.sh:67-70` `XA_TEST_MYSQL_USER=xa_verify` vs `xa_test*` 守卫错配；`a3cbeb7d` 端口 `13306` QA 未直连与替代混赛交错；5 项遗留政策假设契约用例。<br>**决策 Owner**：CI/测试负责人 + 产品负责人 + 仓库 Owner。 |

---

## 2. 本轮（#52）收敛进度、活跃在途与后续排期队列

在遵守「零数据库迁移、零业务规则改写、严格区分已 QA、待决合流与在途切片」约束下，当前进展如下：

1. **已通过独立 QA 的最新末端**：
   - **后端（`a1f288b8`）**：**Slice 1 / 8 / 5(BE)+6 / 12**、`xa-52-logging-audit`（0 改动）、契约夹具 `fe6e8f99` / `45fad905`（实库累计覆盖 **28/33**）、MySQL 夹具可重复性 `a3cbeb7d`（`msg_8990735a7967`，`#52 e657`，`/tmp` MySQL `9/9` PASS + `#52 e684` API 契约基线），以及 **`Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba`**（`msg_9861a972e804`，`#52 e738`，单文件 `scripts/asgi-chat-network.cjs` `+108/-22`，file-backed SQLite 827 迁移 + Redis 8.12.2 + 双 Daphne 4.2.3 `1/1 PASS`、`node --check` 0、`chat.test_reception` `7/7`；**WSL/Docker 容器启动器在 macOS 本地无 `wsl.exe` 显式标为 UNVERIFIED**）全部 `Done+QA`。
   - **前端（`7ca00d05`）**：**Slice 2 → 11B → `loading-lifecycle`（`f13bd87c`）→ Slice 11C（`7abe1201`）→ Slice 11D（`11b2ed8f`）→ `b99a2760` → Boss 结账去环（`d2d13c81`）→ Admin 收窄（`4309c3b8`）→ 路由边界守卫精炼（`27072a2d`）→ 测试 DOM-Fixture 去重（`9dfa869e`）→ People `CashDepositTopup` 弹窗重连（`7ca00d05`，`msg_2491e6797f81`，`#52 e723`，2 文件 `+528/-3`：`People.tsx` `+7/-3` sha256 `ea480f65...` + `people-deposit-dialog.test.ts`，4/4 typecheck、396 lint、604/604 单测、3/3 构建 + 真实 Chrome/Django 只读与合成 503 恢复 PASS）** 全部 `Done+QA`。
2. **已结单与待决合流检查点（严格分离）**：
   - **已结单检查点**：`a3cbeb7d + 4309c3b8`（**`#52 e664`**）已完成合成浏览器新下单与响应丢失恢复 PASS（另 `#52 e666` / `#52 e668` / `#52 e684` 为独立基线与预检）。
   - **在途待决合流 QA**：`a3cbeb7d + 7ca00d05`（**`msg_e53cfa2c291c`**）仍在等待全量 **7,512** 项 SQLite 套件最终裁决；阶段回执 **`msg_e71355af1ad4`** 显示 `106 BE / 247 FE` 零重叠、`27/27` 守卫、`604/604` FE、`28/33` 契约、首次结账创建+重试与 People Chrome/Django PASS，在最终裁决到达前**不混同为已结单 PASS**。
   - **下一轮合流计划**：待 Slot 2 P1 `People.tsx` 末端通过 QA 后，下一次合流验证将使用届时已验收的后端末端（**`a1f288b8`**）与已验收前端末端。
3. **当前活跃与排队队列（含 P2–P4 实证与独立候选）**：
   - **活跃 Slot 2**：`xa-52-p1-people`（`dispatch:ctx_f857c01275b8`，基于 `7ca00d05`）— **P1 `People.tsx`** 边界拆分。
   - **紧接排队**：**P2 `Operations.tsx`**（附 `#52 e721`/`e722` `ClaimsPage` 筛选与独立 feed 授权边界，及独立于 P2 拆分的 **`#52 e737`** 两初始值筛选预填修复）→ **P3 `Catalog.tsx`**（附 `#52 e686` 与 **`#52 e725`** `/promotions` 路由及审核状态所有权基线）→ **P4 `boss/community.tsx`**（附 **`#52 e728`** 9 路由读取与紧邻 P4 但独立于拆分的 **`#52 e732`** 受限抽奖标记修复）。
4. **显式延后决策**：**`D-01`..`D-09`**、**5 项遗留政策假设**、**`admin/Orders.tsx` 状态日志 `enumLabel` 文案复核**、`a1f288b8` WSL/Docker 容器启动器（macOS 无 `wsl.exe`）、port `13306` / `deploy/local-validation.sh:67-70` / 替代混赛已结算交错边界以及 Owner 合入/推送/发布审批门禁（`#38` 维持 `Canceled`）均继续显式延后。

---

## 3. 剩余大页拆分重排（按耦合度与变更频率，并纳入 `#52 e686`/`e721`/`e722`/`e725`/`e728`/`e732`/`e737` 实证边界）

继 **Slice 11A–11D**、**路由边界守卫精炼（`27072a2d`）**、**测试 DOM-Fixture 去重（`9dfa869e`）** 与 **People `CashDepositTopup` 弹窗重连（`7ca00d05` · `#52 e723`）** 依次通过独立 QA 后，**Slot 2 P1 `People.tsx` 边界拆分（`xa-52-p1-people` · `ctx_f857c01275b8`）已进入进行中**；剩余 4 个大页按实际领域耦合、精确公开边界与变更频率排序（并严格区分独立的行为/标记修补候选）如下：

| 重排优先级 | 页面文件（Batch 1 实测行数） | 精确公开边界、实证基线与独立候选说明 | 建议拆解策略（不改路由与契约） |
| --- | --- | --- | --- |
| **P1（活跃 Slot 2）** | **`fronted/admin/src/pages/People.tsx`**（3,008L） | 精确导出 **`UsersPage`**、**`EscortsPage`** 与 **`RegistrationsPage`**（`#52 e686`，管理员/角色/审计归 `Settings.tsx`）；`CashDepositTopup` 弹窗已于 `7ca00d05`（`#52 e723`）接回 `EscortsPage`，当前由 **`xa-52-p1-people`（`ctx_f857c01275b8`）** 在 `7ca00d05` 上实施拆解。 | 严格保持 `UsersPage` / `EscortsPage` / `RegistrationsPage` 公开导出面与 `CashDepositTopup` 弹窗回归行为，按列表、资料/封禁抽屉与表单拆出私有子模块，配 `ts-module-graph.ts` 路由边界守卫。 |
| **P2（排队 + 独立筛选修复候选）** | **`fronted/admin/src/pages/Operations.tsx`**（3,924L） | 精确导出默认 **`ClubOperationsPage`** 与命名导出 **`OperationPage`**、**`CheckinPage`**，覆盖 **14 个唯一 `operationPages` 路由目标**及既有 **feed 例外**（`#52 e686`，促销/优惠券/横幅属 `Catalog.tsx`）。<br>**新增基线与独立候选**：**`#52 e721` / `e722`** 实证 `ClaimsPage` 实际筛选行为与独立 feed 授权边界；**`#52 e737`** 提供两初始值 `ClaimsPage` 筛选预填修复（首轮 GET 应用 `search` 与 `needs_tag_review`，且 403 对照不变）。 | 保持 `ClubOperationsPage`、`OperationPage`、`CheckinPage` 与 14 个 `operationPages` 路由外观不变；**将 `#52 e737` 筛选行为修复与 P2 页面拆解保持独立可验证**，避免机械拆分与行为修复混同。 |
| **P3（排队）** | **`fronted/admin/src/pages/Catalog.tsx`**（4,706L） | **原始行数全端最大**，实际统筹商品/分类/玩法/分级及**促销（promos）、优惠券（coupons）、横幅（banners）路由**；共有 **10 个值导出 + 2 个类型导出**，其中 **`ResourcePage` 与 `useSourceReviewState` 存在跨页面消费方**（`#52 e686`）；**`#52 e725`** 进一步补记 `/promotions` 精确路由与审核状态所有权基线。 | 在不破坏 10 值 + 2 类型公开导出（特别是 `ResourcePage`、`useSourceReviewState` 及 `#52 e725` `/promotions` 与审核状态所有权边界）的前提下按资源配置域拆出私有子模块。 |
| **P4（排队 + 邻接独立标记修复候选）** | **`fronted/boss/src/business/community.tsx`**（1,915L） | 实为会员、签到、成就、排行、券、收藏、积分、领奖、抽奖 **9 个独立页面**合并在同一文件（**`#52 e728`** 补记 9 条 Boss 社区路由读取基线），跨视图共享状态耦合度最低。<br>**邻接独立候选**：**`#52 e732`** 为紧邻 P4 的受限抽奖标记修复（修复拼接舞台类名 token 缺陷与空白，恢复基础网格与独立 `reduced-motion` 类，**与 P4 页面拆分严格区分**）。 | 机械拆分为独立页面组件文件并保留 9 路由读取与既有导出面；**`#52 e732` 抽奖标记修复与 P4 拆分保持分立**，同时保留抽奖回执恢复、已存/系统动效偏好、CSS 行为与可访问性检查。 |

---

## 4. 一次性零引用变更合流验证规程（下一轮锚点规程）

> [!NOTE]
> `a3cbeb7d + 4309c3b8` 的阶段性合流检查点已结单 PASS（`#52 e664`，见第 5.1 节）；`a3cbeb7d + 7ca00d05` 的一次性合流 QA（`msg_e53cfa2c291c`）当前仍在等待全量 7,512 项 SQLite 套件最终裁决（阶段回执 `msg_e71355af1ad4`，见第 5.2 节）。待 **Slot 2 P1 `xa-52-p1-people`（`ctx_f857c01275b8`）** 通过独立 QA 后，下一次一次性导出合流预演将使用届时**已验收的后端末端（`a1f288b88fa3d206652a1629e050da55580138ba`）**与**届时已验收的前端末端**，全程零仓库引用变更：

### 4.1 严格前置条件

1. **公共基线与后端末端**：`BASE_SHA=4265b51d70071344ae4feedaca34358d5f1d9bbe`，`BACKEND_TIP=a1f288b88fa3d206652a1629e050da55580138ba`（`Ryuchen/xa-52-redis-chat-driver`，含 `a3cbeb7d` 全部提交）。
2. **前端末端显式校验**：`FRONTEND_TIP` 必须显式传入并校验为**已完成独立 QA 且结果为 PASS** 的届时已验收前端末端（即 Slot 2 `xa-52-p1-people` 通过独立 QA 后的提交，或按需基于现已验的 `7ca00d05c95a6da224590df490452806dc01682e`）。
3. **证据分离原则**：**独立分支 QA 证据**、**已结单检查点（`a3cbeb7d + 4309c3b8` `#52 e664`）**、**在途待决合流 QA（`a3cbeb7d + 7ca00d05` `msg_e53cfa2c291c` / 阶段回执 `msg_e71355af1ad4`）**、**分项基线/预检（`#52 e666` / `#52 e668` / `#52 e684` / `e721`–`e737`）**、**更早历史检查点（`45fad905 + f13bd87c`、`ba8a2961 + aa6548a4`）**与**下一轮 `a1f288b8` + P1 后末端合流预演证据**必须分节独立记录。

### 4.2 操作步骤（含路径互斥预检，零仓库引用变更）

```sh
# 0. 在只读源仓库锁定公共基线、后端末端与待验前端末端（显式校验，禁止未赋值运行）
BASE_SHA="4265b51d70071344ae4feedaca34358d5f1d9bbe"
BACKEND_TIP="a1f288b88fa3d206652a1629e050da55580138ba"
FRONTEND_TIP="${FRONTEND_TIP:?set verified frontend tip SHA (post-P1 People split QA PASS, or 7ca00d05)}"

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
| **前端全量单测与构建** | 前端全量单元测试（604+ 项）+ 三端构建 + 构建产物 Tailwind 工具类完整度检查 + 共享 `ts-module-graph.ts` / `dom-fixture.ts` 守卫 + 定向实库夹具契约 | 全量 PASS、3/3 build 完整 |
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

## 5. 已执行的合流预演实证、中期检查点与阶段附证（独立于单分支 QA）

> [!IMPORTANT]
> 本节严格分列记录：**(5.1) `a3cbeb7d + 4309c3b8` 已结单的最新中期合成浏览器合流检查点**（`#52 e664`，并与独立的 `#52 e666`/`e668`/`e684` 分列）、**(5.2) `a3cbeb7d + 7ca00d05` 在途待决合流 QA（`msg_e53cfa2c291c` · Pending Final Verdict）**、**(5.3) 更早历史合流预演（`45fad905 + f13bd87c`、`ba8a2961 + aa6548a4`）与补充实证**；所有实证均与单分支独立 QA 及待决合流分开记账，待 Slot 2 P1 `xa-52-p1-people` 通过 QA 后，下一次合流预演将使用届时已验收的后端末端（**`a1f288b8`**）与已验收前端末端。

### 5.1 最新已结单中期合成浏览器合流检查点 PASS（`a3cbeb7d + 4309c3b8` · `#52 e664`）

- **检查点锚点**：`BACKEND_TIP = a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd`，`FRONTEND_TIP = 4309c3b81130e0f21357ae1099774909555e17f2`。
- **实测成果**：实际合流跑测 **`#52 e664`** 在完整合成浏览器环境下通过**首次结账下单创建（fresh checkout create）**与**响应丢失恢复（response-loss recovery）**，仅产生 **1 笔 `Order`/`PAY` 与 1 笔扣款**（幂等与账实一致成立）；另 **`#52 e666`** 与 **`#52 e668`** 分别为独立的 People 失效浏览器基线与本地预检，**`#52 e684`** 为 `a3cbeb7d` API 契约基线。
- **下一轮计划与合理复跑策略**：对 `a3cbeb7d + 7ca00d05` 已另行派发一次性合流 QA（见 5.2 节，尚待全量 SQLite 最终裁决）；**待 Slot 2 P1 `xa-52-p1-people` 通过独立 QA 后**，下一次合流预演将使用届时已验收的后端末端（**`a1f288b8`**）与已验收前端末端；同时**只要证据缺口或环境变化需要，始终保留在对应配对上合理复跑的资格**。

### 5.2 在途待决合流预演：`a3cbeb7d + 7ca00d05`（Pending Final Verdict · `msg_e53cfa2c291c`）

- **状态声明**：针对 `a3cbeb7df46fe5ff7558e031ff31a2a91f4b6ffd + 7ca00d05c95a6da224590df490452806dc01682e` 派发的一次性零引用变更合流 QA（**`msg_e53cfa2c291c`**）目前处于 **`Pending Final Verdict`（尚待最终全量 SQLite 裁决）**，与 5.1 已结单检查点严格分列，暂不计入已结单 PASS。
- **阶段回执（`msg_e71355af1ad4`）**：已观察 `106` 后端 / `247` 前端路径零重叠、`27/27` 守卫 PASS、`604/604` 前端单测 PASS、`28/33` 契约 PASS、首次结账创建+重试与 **People Chrome/Django** 实测 PASS；全量 **7,512** 项 SQLite 套件仍在执行中，待终审回执落定后更新裁决。

### 5.3 更早历史检查点、阶段附证与真机浏览器对照（历史与补充基准）

- **历史零引用变更合流预演 #2 PASS（`45fad905 + f13bd87c` · `msg_589c7af1548d` §B）**：`comm -12` `0` 重叠（104 后端 / 205 前端），`309/309` 改动路径字节/权限一致，规范摘要 `0`/分层 `127/127`/`node --check`/双端 `makemigrations` `0`/Ruff 102 文件 `0`（存量 `315` vs `317`）/`116/116` 后端单测/`5/5` `#51` 冒烟/`4/4` typecheck/`398/398` lint/`572/572` 单测/`3/3` 构建（`363/363` Tailwind 选择器）/`4/4` Node 契约 PASS，65 引用与 22 worktree 零污染。
- **历史合流预演 #1 PASS（`ba8a2961 + aa6548a4` · `msg_fe3c394f1934` §B）**：`comm -12` `0` 重叠、`5,044/5,044` blob 一致、`115/115` 后端单测 `16.246s`、`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建 PASS。
- **早期中期 Release 预检 PASS（`msg_c7f239ebd430`）**与 **`#52` 阶段实库附证 `e585`**（临时 MySQL/Redis 同 ID 与结算验证）。
- **真机浏览器对比实证**：`msg_f65a40bfac28`（复现并由 `f13bd87c` 修复重载循环）、`msg_ad38ba07ee0e`（Chrome 158 复核 `11b2ed8f` 4/4 PASS / 29/29 GET）、`msg_45138f16f33e`（`#52 e647` Chrome/Django 双店 9/9 PASS / 89/89 HTTP）、`msg_9160e94eeb1e`（`#52 e656` Chrome 158 + Django `45fad905` 报价/核验 PASS / 0 浏览器下单）。
- **显式保留的未验证 / 独立边界**：
  - 后端：`a1f288b8` 的 **WSL/Docker 容器启动器在 macOS 本地显式标注为 UNVERIFIED（无 `wsl.exe`）**；`a3cbeb7d` 端口 `13306` QA 未直连（为保 Workplace 只读）、未触碰的 `deploy/local-validation.sh:67-70`（`XA_TEST_MYSQL_USER=xa_verify` vs `xa_test*` 守卫错配）、未观测的替代混赛已结算交错路径；
  - 前端：`d2d13c81` 时期的“仅静态边”局限已保留作历史结果并明确被 **`27072a2d`** 取代（`msg_f29bc09e9377`：页面边界守卫与工作区依赖守卫现双双拒止可解析字符串字面量 `import()` 运行时循环），仅**计算型 / 非字面量动态 `import(expr)`** 仍处于静态图之外；
  - 实库契约累计覆盖 **28/33**，余 **5 项遗留政策假设**（`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`、`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`）；
  - 远端 GitHub Actions / Node 22 CI、`admin/Orders.tsx` `enumLabel` 文案复核、`D-01`..`D-09` 及 Owner 合入/推送/发布门禁（`#38` 维持 `Canceled`）。
