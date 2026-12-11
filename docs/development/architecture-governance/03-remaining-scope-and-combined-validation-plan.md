# 12 域剩余范围审计与一次性隔离合流验证方案

> **审计基准与适用边界**
> - **后端谱系最终已验末端**：`Ryuchen/xa-52-contract-fixtures @ 45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9`（Slice 1 → Slice 8 → Slice 5(BE)+6 → Slice 12 `ba8a2961` + 日志/脱敏零改动审计 → `fe6e8f99` → `45fad905`，独立 QA 均已 PASS）
> - **前端谱系最终已验末端**：`Ryuchen/xa-52-loading-lifecycle @ f13bd87c01671bace4ee77ab0d09b832100b9662`（Slice 2 → Slice 3 → Slice 4+5(FE) → Slice 7 `33f7f59b` → Slice 10A `aa6548a4` → Slice 9 `4fca868a` → Slice 11A `8118b250` → Slice 10B `7bf4a523` → Slice 11B `b959df06` → `loading-lifecycle` `f13bd87c`，独立 QA 均已 PASS）
> - **最新合流预演 PASS**：`45fad905 + f13bd87c` 已通过最新一次性零引用变更隔离合流验证（`msg_589c7af1548d` §B；区别于早先 `ba8a2961 + aa6548a4` 中期检查点），未修改任何分支或仓库引用
> - **前置台账**：[01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) · [02-progress-and-lineage.md](02-progress-and-lineage.md) · [ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md) · [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md)

---

## 1. 原 #52 十二个覆盖域逐域审计

下表逐一盘点原 XA #52 治理盘点覆盖的 **12 个工程域**，明确区分三件事：**① #52 已经通过切片与守卫锁住的部分**、**② 不触发库表迁移与业务改口前提下仍可考虑的可逆安全切片（按证据优先级排序）**、**③ 必须交由 Owner / 架构拍板而严禁擅自推进的延后项（`D-01`..`D-09`）**。

| 序号 | 覆盖域 | #52 已收敛内容与自动化守卫 | 剩余可逆安全切片（按证据排序） | 显式延后与需拍板项（含决策 Owner） |
| --- | --- | --- | --- | --- |
| **1** | **UI 与设计系统**<br>*(UI & design system)* | **Slice 3（`3be85ff6`）**：8 个 UI 基础组件迁入 `fronted/shared/src/ui/`（`-682 LOC`，121/121 Tailwind utilities）。<br>**Slice 7（`33f7f59b` · QA PASS）**：收敛 `boss`/`provider` 双份 `AddonRefundProposals`（`-566 LOC`）。<br>**Slice 11A（`8118b250`）+ 11B（`b959df06`）**：拆瘦 `Support.tsx`（2,021L→5L + 9 子模块 + 82L 守卫）与 `Financials.tsx`（1,834L→7L + 13 子模块 + 176L 守卫）。 | **Slice 11 剩余大页（按耦合度与变更频率重排，详见第 3 节）**：优先拆高耦合页 `admin/Orders.tsx`、`provider/Orders.tsx`、`admin/People.tsx`，再按需推进低跨 Tab 耦合页 `admin/Operations.tsx`、`admin/Catalog.tsx` 与多页拼接文件 `boss/community.tsx`。 | **D-08**：`boss` 与 `provider` 间其余 14 个同构但与 `admin` 桌面密度不同的 UI 组件是否收口共享。<br>**决策 Owner**：前端团队负责人 + 产品负责人（确认 C 端两终端外观是否长期同源）。 |
| **2** | **领域模型**<br>*(Domain models)* | **Slice 8（`50747124`）**：在**零迁移**前提下提取 `site_messages/delivery.py` 深模块，清理 39 个 `*_notice.py` 重复投递骨架并加 AST 守卫。<br>**Slice 5(BE)（`d79dd841`）**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 的 `COIN_UNIT` 收敛至 `wallet.money.LEGACY_COIN_UNITS`。 | **无剩余低风险安全切片**。剩余领域重复均紧贴核心资金口径、三轨契约或大规模表合并，无法在不做迁移或长篇特性测试前提下安全合并。 | **D-02**：合并 `site_messages/models.py` 51 张同构表；<br>**D-04**：抽取 `common/money_kernel/` 并解除 `orders↔wallet`（923+275 边）双向耦合；<br>**D-09**：`orders/` 三轨实现（83/155/20 文件）与零调用契约函数（已拍板冻结保留）。<br>**决策 Owner**：仓库 Owner + 后端负责人（D-04 资金口径需产品复核）。 |
| **3** | **API 契约**<br>*(API contracts)* | **Slice 4+5(FE)（`3e8f640e`）**：`LEGACY_AMOUNT_LIMIT` 收敛至 `@xa/money`，`boss`/`provider` 单例 `createApiClient`。<br>**Slice 1（`81a171cf`）**：响应外壳/错误体守卫纳入 CI。<br>**后端契约夹具（`fe6e8f99` / `45fad905`）**：覆盖率提升至 **28/33**（初始 25/33 `msg_ff260b9bfb94` + `XA_TRANSFERRED_ORDER_JSON` + `XA_TEAM_APPLICATION_LOST_HTTP` & `XA_TEAM_DETAIL_LOST_HTTP`）。 | **无剩余安全契约/夹具切片**。其余 5 项均属遗留业务口径假设，不能靠修改夹具绕过。 | **D-08**：`/api/v1/` 前缀切换。<br>**5 项遗留政策假设（需业务/产品决定）**：3 项旧即时抢单 503（`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`）+ 2 项旧钱包推广收益预期（`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`）。<br>**决策 Owner**：产品负责人 + 前后端负责人 + 仓库 Owner。 |
| **4** | **状态与数据流**<br>*(State & data flow)* | **Slice 4（`3e8f640e`）**：收紧 `auth`/`format`/`request`。<br>**Slice 7（`33f7f59b`）**：退役 `addon-refund-decision.ts`。<br>**Slice 9（`4fca868a` · QA PASS `msg_1f25a38c7c10`）**：订单状态收口 `shared/order-lifecycle.ts`（18 文件 `+664/-112`，558/558 单测）。<br>**Slice 10A（`aa6548a4`）+ 10B（`7bf4a523`）**：**全仓前端 `no-floating-promises` 归零**（`boss` 23→0、`provider` 4→0、`admin` 237→0）。<br>**`loading-lifecycle`（`f13bd87c` · QA PASS `msg_589c7af1548d` §A）**：`useLoad` 自稳态修复（6 文件 `+1594/-62`，7/7 新生命周期单测，572/572 单测）。 | **Slice 11 剩余高耦合大页**（`admin/Orders.tsx`、`provider/Orders.tsx`、`admin/People.tsx`，见第 3 节）保留在活跃待办队列；核心异步加载生命周期已由 [ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) 收口。 | **D-01**：拆分 `orders/views.py`（3,878L / 28 类）；<br>前端 113 处 `localStorage`/`sessionStorage` 与主题键跨版本用户态治理；<br>状态展示文案进一步对齐口径（若涉及契约断言调整）。<br>**决策 Owner**：仓库 Owner + 产品/前后端负责人。 |
| **5** | **数据访问与缓存**<br>*(Data access & caching)* | **Slice 5(BE)+6（`d79dd841`）**：40 处分步 `json.dumps` 指纹/HMAC（28 模块）迁移至 `common.canonical_json`，`check_canonical_digests.py` 升级 AST 守卫与 6 处棘轮并附字节等价测试；<br>**Slice 8（`50747124`）**：统一 `site_messages` 事务锁与提交后推送入口。 | **无剩余零迁移安全切片**。数据库路由、控制库故障降级快照与行锁并发均强依赖真实 MySQL/Redis 环境。 | **D-03**：打通 `stores/context.py` 无上下文 fail-fast（移除静默回落 `'default'`）与生产常开 `ISOLATED_CONTROL_PLANE`；<br>**未验证边界补课**：Slice 8 在 MySQL 实库下的行锁与并发投递回归（`TestMySQL`）。<br>**决策 Owner**：后端架构负责人 + 仓库 Owner。 |
| **6** | **配置**<br>*(Config)* | **Slice 12（`ba8a2961`）**：收敛碎片化 `*settings*.py` 继承链，保留 39/39 旧模块导入等价（38/39 零有效配置差异，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 预期不同），且 `msg_6f731fcc4e06` 复核 37 模块 74 对成对配置 0 导入失败、100% 保留值与 `CELERY_BEAT_SCHEDULE` 等价（`PRODUCTION_SCHEDULE` 全仓 0 外部调用方），并新增守卫禁止新增 5 行以内克隆文件。 | **无剩余安全切片**。其余配置复杂度主要来自运行期功能开关与 License 权益裁决耦合。 | **D-05**：治理 `config/settings.py` 中 143 处 `env_bool()`（含 47 个 `*RECOVERY*` 开关），建立 `stores/entitlements` 统一权益裁决与三层开关体系。<br>**决策 Owner**：产品/架构负责人 + 仓库 Owner（对应 R3 / M5）。 |
| **7** | **错误与重试**<br>*(Errors & retries)* | **Slice 1（`81a171cf`）**：旧错误体/布尔判定基线测试转为 CI 快速阻断。<br>**Slice 8（`50747124`）**：集中收口 39 个站内通知投递异常封装。<br>**Slice 10A（`aa6548a4`）+ 10B（`7bf4a523`）**：**三端 `no-floating-promises` 全量清零**（`boss` 23→0、`provider` 4→0、`admin` 237→0）。<br>**`loading-lifecycle`（`f13bd87c`）**：`useLoad` 世代守卫与错误态/错误文案保持已获 7/7 生命周期单测锁定。 | **无剩余安全切片**（前端 `no-floating-promises` 已全仓归零，`useLoad` 重载循环与过期结果回写已收口）。 | **D-02**：收口 `CELERY_BEAT_SCHEDULE` 中 27 条 `site_messages.tasks.recover_*` 定时恢复扫描为统一 outbox 调度。<br>**决策 Owner**：后端负责人 + 运维/仓库 Owner。 |
| **8** | **日志与可观测性**<br>*(Logging & observability)* | **Slice 8（`50747124`）**：`site_messages/delivery.py` 已在统一深模块内收敛了 39 个通知路径的投递日志与脱敏异常处理。<br>**只读专项审计（`xa-52-logging-audit @ ba8a2961` · `dispatch:ctx_c49cacea9bbd` · 0 代码改动）**：全面核查 `common/logging_utils.py`、`config/settings.py` `LOGGING`、`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py` 及全部 `assertLogs` / 采集器契约。实证表明：全局 `PlainLogFormatter` 与 `JsonLogFormatter` 已自动执行 `redact_sensitive_urls` 脱敏，而涉事点发出的是非资金 `WARNING`/`ERROR` 诊断日志，其模块 `__name__` logger 受 `assertLogs` 测试与采集器 schema 契约严格锁定。 | **无安全等价收敛切片（审计零改动关闭）**。在未定义新的非资金结构化日志契约并迁移对应 `assertLogs` 测试之前，直接替换 logger 名称或格式会破坏测试与采集器契约，因此不再强行拆片，后端谱系洁净封板于 `ba8a2961`。 | 定义新的非资金结构化日志契约（含 `assertLogs` 测试体系同步迁移与 `trace_id`/`request_id`/`store_slug` 规范）。<br>**决策 Owner**：后端与运维负责人。 |
| **9** | **认证与权限**<br>*(Auth & permissions)* | **Slice 4（`3e8f640e`）**：将 `admin/src/lib/auth.ts` 从 `any` 收紧为强类型会话模型，避免权限字段拼写错误静默传播至 37 个后台页面。 | **无剩余低风险安全切片**。鉴权兼容桥接与跨层权限下沉均会大面积牵动测试基座和领域边界。 | **D-07**：退役 `LEGACY_FORCE_AUTH_COMPAT`（涉及 758 个后端文件与 24 个生产/基类文件），并将 `console/permissions.py` 权限表下沉至 L0/L1 以解除 `orders->console` 反向依赖。<br>**决策 Owner**：安全/后端负责人 + 仓库 Owner。 |
| **10** | **命名与目录结构**<br>*(Naming & directory structure)* | **Slice 3（`3be85ff6`）**：建立 `fronted/shared/src/ui/` 单一规范位置；<br>**Slice 7（`33f7f59b`）**：退役 `fronted/shared/src/addon-refund-decision.ts`；<br>**Slice 11A（`8118b250`）+ 11B（`b959df06`）**：建立 `Support.tsx`（9 子模块）与 `Financials.tsx`（13 子模块）入口壳规范与防回退守卫；<br>**Slice 12（`ba8a2961`）**：保持 39/39 旧 settings 入口兼容。 | **Slice 11 剩余大页**（按第 3 节耦合度排序分批拆解，不改路由）。 | **保留不动（第 20 轮已拍板）**：`common/` 内惰性逆向依赖、`common/` 根目录既有测试文件与 `admin/boss/provider` 三端不对称目录格局不作无 Deletion Test 支撑的强行搬迁。<br>**决策 Owner**：仓库 Owner。 |
| **11** | **共享基础设施**<br>*(Shared infrastructure)* | **Slice 2（`3d5d0018`）**：`fronted/shared` 纳入 TS + ESLint 基线；<br>**Slice 3 / 4+5(FE) / 5(BE)+6 / 7 / 9**：打通 `@xa/shared` UI、`@xa/money` 常量、`wallet.money`、`common.canonical_json`、`addon-refund-scope.ts` 与 `shared/order-lifecycle.ts` 六处权威共享设施并配守卫。 | 本轮高价值低风险共享基础设施已收敛；后端 `scripts/check_backend_layering.py`（127/127）持续监测。 | **D-04**（`common/money_kernel/`）与 **D-08**（仓库根 `pnpm@9` vs `fronted/` `npm` 双包管理器统一）。<br>**决策 Owner**：前端/工具链负责人 + 仓库 Owner。 |
| **12** | **测试与构建工具链**<br>*(Test / build toolchain)* | **Slice 1（`81a171cf`）**：CI `backend` job 阻断运行 `config.test_architecture_baseline`；<br>**Slice 2 → `f13bd87c`**：`shared` 全量 typecheck/lint 覆盖，ESLint 基线从 **704 → 398**（全仓 `no-floating-promises` 归零），单测升至 **572/572**；<br>**契约夹具（`fe6e8f99` / `45fad905`）**：实库契约覆盖达 **28/33**，且最新 `45fad905 + f13bd87c` 隔离合流预演 PASS。 | 本地 #52 高价值安全守卫与全量单测已收官；后续可在确认后将前端 `no-floating-promises` 从基线清零进一步固化为 `error` 规则。 | **D-06**：修复 `.github/workflows/ci.yml` 中 `Migration chain`（缺 `ClubOperationConfig pk=1` 种子）与 `backend-mysql`（`store_b` 线程局部连接缺陷）两条 `continue-on-error: true` 门禁，并分批清偿 `scripts/known-failing-tests.txt` 的 1,053 条已知失败基线；5 项遗留政策假设契约用例。<br>**决策 Owner**：CI/测试负责人 + 产品负责人 + 仓库 Owner。 |

---

## 2. 本轮（#52）收官收敛总结与后续队列

在遵守「零数据库迁移、零业务规则改写、每片配独立 QA 与守卫」约束下，本轮 `#52` 双谱系已双双收官并通过最新合流预演：

1. **后端谱系最终已验末端（`Ryuchen/xa-52-contract-fixtures @ 45fad905`）**：**Slice 1**（`81a171cf`）、**Slice 8**（`50747124`）、**Slice 5(BE)+6**（`d79dd841`）、**Slice 12**（`ba8a2961`）、`xa-52-logging-audit`（0 代码改动结单），以及测试/夹具补齐 **`fe6e8f99`**（`XA_TRANSFERRED_ORDER_JSON`）与 **`45fad905`**（`recording_id`）均已 `Done+QA`；前端契约已累计覆盖 **28/33**，仅余 **5 项遗留政策假设**交产品/业务拍板。
2. **前端谱系最终已验末端（`Ryuchen/xa-52-loading-lifecycle @ f13bd87c`）**：**Slice 2**（`3d5d0018`）、**Slice 3**（`3be85ff6`）、**Slice 4+5(FE)**（`3e8f640e`）、**Slice 7**（`33f7f59b`）、**Slice 10A**（`aa6548a4`）、**Slice 9**（`4fca868a`）、**Slice 11A**（`8118b250`）、**Slice 10B**（`7bf4a523`，全仓前端 `no-floating-promises` 归零、ESLint 降至 `398`）、**Slice 11B**（`b959df06`）与 **`loading-lifecycle`**（`f13bd87c`，[ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md) `useLoad` 自稳态修复，`572/572` 单测）全部 `Done+QA`。
3. **最新零引用变更合流预演 PASS（`msg_589c7af1548d` §B）**：`45fad905 + f13bd87c` 已完成一次性隔离导出合流验证，**明确替代**早先 `ba8a2961 + aa6548a4` 中期检查点（见第 5 节）。
4. **保留待办与延后边界**：**Slice 11 剩余 6 个大页**（按第 3 节耦合度与变更频率重排）留待后续排期批次；`D-01`..`D-09`、5 项遗留政策假设及产品/契约文案调整均留待对应 Owner 裁定，不在本轮治理切片内夹带实施。

---

## 3. 剩余大页拆分重排（按耦合度与变更频率，而非纯行数）

在 **Slice 11A**（`Support.tsx` 2,021L→5L）与 **Slice 11B**（`Financials.tsx` 1,834L→7L）已率先按强子域边界收口后，剩余 6 个超大页面的拆分优先级不再按原始 LOC 倒序排列，而是改按 **① 领域状态耦合度、② 共享状态/弹窗交织（dialog churn）、③ 业务高频迭代冲突风险** 重排：

| 重排优先级 | 页面文件（Batch 1 实测行数） | 实际领域耦合、共享状态/弹窗交织与变更频率依据 | 建议拆解策略（不改路由与契约） |
| --- | --- | --- | --- |
| **P1** | **`fronted/admin/src/pages/Orders.tsx`**（1,862L） | 虽然原始行数在剩余 6 页中最小，但直接承载订单列表、派单、转单、加购、售后、退款与状态流转联动，跨模块弹窗与局部刷新状态交织最密、与后端主订单域变更频率最高，且已有 `loading-lifecycle` 等状态变更压力。 | 按列表视图、详情抽屉、派单/转单/售后/退款弹窗分组拆出独立子组件与本地请求 hook，配合状态守卫防止跨操作陈旧状态。 |
| **P2** | **`fronted/provider/src/pages/Orders.tsx`**（2,692L） | 陪玩抢单、报名、房间履约、转单、加购、协商与退款确认全压在单页内，共享订单/房间上下文与多弹窗并发切换极易产生回归，且与 `boss` 端履约/售后实时联动紧密。 | 按「抢单/预约池」「房间履约」「转单/加购/售后确认弹窗」拆成同目录子模块，入口仅留 Tab/路由容器。 |
| **P3** | **`fronted/admin/src/pages/People.tsx`**（3,008L） | 混杂用户、陪玩、封禁、角色、管理员与审计日志，涉及权限角色字段与账号状态表单弹窗，且与 `auth` 会话模型和后台权限变更耦合。 | 按「老板/陪玩列表」「封禁与资料抽屉」「角色权限/管理员与审计」拆出子页模块，隔离表单与弹窗状态。 |
| **P4** | **`fronted/admin/src/pages/Operations.tsx`**（3,924L） | 集中券、活动、公告、轮播、成就、签到等运营配置，业务模块多但各 Tab 之间数据与弹窗相对独立、较少共享同一核心状态机。 | 按运营子域（券与活动、公告/轮播、成就/签到）逐 Tab 拆为子组件。 |
| **P5** | **`fronted/admin/src/pages/Catalog.tsx`**（4,706L） | **原始行数全端最大**，但主体是商品、分类、玩法、老板分级、陪玩等级等相对独立的配置 CRUD Tab 堆叠，跨 Tab 共享状态/弹窗交织度低于 `Orders` 与 `People`。 | 按配置 Tab（商品、分类、玩法、分级与等级）逐个机械拆出，入口只保留 Tab 路由壳，风险低但认知收益仍明显。 |
| **P6** | **`fronted/boss/src/business/community.tsx`**（1,915L） | 实为会员、签到、成就、排行、券、收藏、积分、领奖、抽奖 **9 个独立页面**合并在同一文件，跨视图共享状态耦合度最低（主要是路由级多页面打包历史遗留）；且位于 C 端，拆出需同步守护页面导出与契约路径。 | 低优先级机械拆分为独立页面组件文件并保留既有导出面，不改动任何业务口径与展示文案（涉及文案/可购模块规则仍归产品与契约负责人）。 |

---

## 4. 一次性零引用变更合流验证规程（标准操作规程）

任何后续将双谱系末端在合并前进行跨端兼容验证的动作，均遵循以下**零仓库引用变更**的一次性临时导出规程（本次已于 `45fad905 + f13bd87c` 执行完毕，见第 5.1 节）：

### 4.1 严格前置条件

1. **公共基线与后端末端**：`BASE_SHA=4265b51d70071344ae4feedaca34358d5f1d9bbe`，`BACKEND_TIP=45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9`。
2. **前端末端显式校验**：`FRONTEND_TIP` 必须显式传入并校验为**已完成独立 QA 且结果为 PASS** 的完整提交（本轮最终末端为 `f13bd87c01671bace4ee77ab0d09b832100b9662`）。
3. **证据分离原则**：**独立分支 QA 证据**、**早期中期检查点（`ba8a2961 + aa6548a4`）**与**最新末端合流预演证据（`45fad905 + f13bd87c`）**必须分节独立记录，禁止混写或互相替代。

### 4.2 操作步骤（含路径互斥预检，零仓库引用变更）

```sh
# 0. 在只读源仓库锁定公共基线、后端末端与前端末端（显式校验，禁止未赋值运行）
BASE_SHA="4265b51d70071344ae4feedaca34358d5f1d9bbe"
BACKEND_TIP="45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9"
FRONTEND_TIP="${FRONTEND_TIP:?set verified frontend tip SHA}"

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
| **前端全量单测与构建** | 前端全量单元测试（572 项）+ 三端构建 + 构建产物 Tailwind 工具类完整度检查 + 定向实库夹具契约 | 全量 PASS、3/3 build 完整 |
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
> 本节将 **最新双最终末端合流预演（`45fad905 + f13bd87c`）** 与 **早期中期检查点（`ba8a2961 + aa6548a4`）** 及 **单分支独立 QA** 严格分列记录。

### 5.1 最新一次性零引用变更合流预演 PASS（`45fad905 + f13bd87c` · `msg_589c7af1548d` §B）

- **最终合流锚点**：
  - `BASE_SHA`：`4265b51d70071344ae4feedaca34358d5f1d9bbe`
  - `BACKEND_TIP`：`45fad9051d9cb0d79db5b05cf1fb1e1b96adc4f9`（`Ryuchen/xa-52-contract-fixtures`）
  - `FRONTEND_TIP`：`f13bd87c01671bace4ee77ab0d09b832100b9662`（`Ryuchen/xa-52-loading-lifecycle`）
- **路径互斥与快照一致性**：
  - `comm -12` 显式路径交集 = **0**（后端改动 **104** 个路径、前端改动 **205** 个路径，重命名两侧均计数无重叠）；
  - **309/309** 个改动路径经核验与两源分支字节与权限模式完全一致。
- **全项联合校验结果（全部 PASS）**：
  - **后端**：规范摘要守卫 `0` 违例（保留 6 处例外）、模块分层守卫 `127/127`、`node --check` PASS、双端 `makemigrations` 试跑（`2/2`）`0` 变更、本次改动的 **102** 个 Python 文件 Ruff `0` 告警（全仓存量 Ruff `315` vs 基线 `317`：`0` 新增、净减 `2`）、后端治理与夹具测试 `116/116` PASS、`#51` 双店结账冒烟 `5/5` PASS。
  - **前端**：`4/4` typecheck、`398/398` ESLint（全仓 `no-floating-promises = 0`）、`572/572` 前端单元测试 PASS、`3/3` 生产构建且三端构建产物 CSS 共含 **363/363**（每端 **121/121**）共享 UI Tailwind 选择器、**4/4** 定向实库夹具 Node 契约断言 PASS。
- **清理与零污染复核**：
  - 临时导出目录已彻底删除；全部 **65 个 Git 引用**、**22 个 worktree 注册项**及干净源工作树前后均无任何变化。
- **显式保留的未验证边界**：
  - 4 项新鲜合流契约用例之外的其余 **29 项**契约注册项（其中 `28/33` 已在单谱系单独累计验证，`5` 项为遗留政策延后项）；
  - 真实浏览器 E2E 交互；
  - MySQL 实库锁与并发、Redis/容器套件；
  - 远端 GitHub Actions 与 Node 22 CI；
  - Owner 合入、推送与发布审批门禁。

### 5.2 早期中期检查点、阶段附证与浏览器对比锚点（历史与补充基准）

- **早期中期合流预演 PASS（`msg_fe3c394f1934` §B · `/tmp/xa-52-combined-evidence.ZLLJXw`）**：基于中期锚点 `ba8a2961 + aa6548a4`（`comm -12` `0` 重叠、`5,044/5,044` blob 一致、`115/115` 后端治理测试 `16.246s`、`4/4` typecheck、`635/635` lint、`543/543` 单测、`3/3` 构建均 PASS），现已被第 5.1 节最新 `45fad905 + f13bd87c` 预演接替。
- **早期中期 Release 预检 PASS（`msg_c7f239ebd430`）**：基于中期检查点 `ba8a2961 + aa6548a4` 执行；最终发布前须按最新双端末端重新核验。
- **`#52` 阶段实库附证 `e585`**：在临时隔离（disposable）MySQL / Redis 环境实测通过同 ID 跨店隔离（same-ID）与结算（settlement）用例。
- **真实浏览器对比锚点（`msg_f65a40bfac28`）**：在真实浏览器回放真实 Django 响应外壳，对照组 `provider` 通过；同时在治理前基线 `767fa744` 与当时候选变体上复现 `admin` profile 与 `boss` 订单列表重载循环，现已由 `f13bd87c`（[ADR 0002](adr/0002-frontend-loading-lifecycle-ownership.md)）修复并通过 `7/7` 生命周期测试。
- **契约覆盖统计（28/33 已覆盖 vs 5 项遗留政策假设）**：初始 `25/33`（`msg_ff260b9bfb94`）+ `XA_TRANSFERRED_ORDER_JSON`（`fe6e8f99`）+ `XA_TEAM_APPLICATION_LOST_HTTP` & `XA_TEAM_DETAIL_LOST_HTTP`（`45fad905`）；余 **5 项遗留政策假设**（`XA_PROVIDER_GRAB_LOST_HTTP`、`XA_PROVIDER_STALE_GRAB_HTTP`、`XA_PROVIDER_FLOW_LOST_HTTP`、`XA_REAL_WALLET_JSON`、`XA_REAL_GIFT_BENEFITS`）保留由业务/产品拍板。
