# Batch 1：全仓只读架构盘点与优先任务池

> **审计元数据**
> - **目标工作区**：`/Volumes/T1000/Workplace/.orca-worktrees/XA/XA/xa-52-inventory`
> - **基线提交**：`767fa7445e8d4a05bf61065a8edf138575788283`（XA #51 本地待合并候选；父基准 `develop@6f7337deaa1607e1cdc412416f9df27925b0993e`）
> - **审计范围**：全仓只读盘点（`docs/`、`services/backend/`、`fronted/`、`packages/`、`scripts/`、`deploy/`、`.github/workflows/ci.yml`）；未修改任何生产/测试代码或配置。
> - **承接关系**：延续 [topics/architecture/README.md](../topics/architecture/README.md) 第 1–21 轮与 [40-代码瘦身与类型收紧方案](../40-代码瘦身与类型收紧方案.md) 已完成部分，补齐三端前端、共享包、隐藏守卫缺口及按切片执行的任务池。

---

## 1. 真实业务、产品、数据与生产约束

本节严格依据仓库已批准文档与源码提炼不可突破的硬约束，任何架构治理切片不得破坏下述口径：

| 约束域 | 核心业务与技术约束 | 权威依据 |
| --- | --- | --- |
| **多租户与双店隔离** | 保留 Django 模块化单体与「**一店一独立 MySQL 业务库 + 平台控制库（`default`）**」架构；不引入 `django-tenants`、不拆微服务、不跨库事务/外键。声浪（`shenglang` / `sl.esports.club`）与兴安（`xinan` / `xa.esports.club`）为开发验证门店，新店走统一建店流程。未知域名、跨店 JWT（`store_slug` 不匹配）或用 query/header 覆盖绑定域名的请求一律拒绝。 | [AGENTS.md](../../../AGENTS.md) · [01-架构权限与多租户](../01-架构权限与多租户.md) · [SAAS_TARGET_ARCHITECTURE.md](../../architecture/SAAS_TARGET_ARCHITECTURE.md) · `stores/router.py` · `stores/hosts.py` |
| **角色、身份与权限边界** | 店内业务账号 `ClubAccount`（`BOSS` / `PROVIDER` / `STAFF`）以 `(store_slug, local_id)` 唯一标识，数字主键跨店无意义。后台访问由 `IsConsoleUser` + `HasConsolePerm`（`模块:动作`）控制；平台运营入口与跨店管理由独立 `PlatformAccount` + `stores/platform_gate.py`（`PlatformAdminGateMixin` / `can_access`）裁决，**店内超管不得自动获得平台权限**。 | [01-架构权限与多租户](../01-架构权限与多租户.md) · `console/permissions.py` · `stores/platform_gate.py` · `club_accounts/tokens.py` |
| **金额精度与分账守恒** | 禁用浮点；全后端使用整数内部记账单位——旧账本 `LEGACY_COIN_UNITS = 10`（10 单位 = 1 店币）、新账本 `COIN_HUNDREDTHS = 100`（100 单位 = 1 店币），人民币 `1 元 = 10 店币 = 100 分`（薪资与实付凭证明细按分）。对外展示向下取整到整数店币。老板钱包区分 `prepaid`（本金）/ `gift`（赠送）/ `compensation`（赔付），三者之和严格等于可用余额。原价、成交、积分抵扣、实付、已退与门店补贴分开存储。 | [AGENTS.md](../../../AGENTS.md) · [14-关键数据与事务方案](../14-关键数据与事务方案.md) · `wallet/money.py` · `packages/money/src/index.js` |
| **事务锁序与幂等恢复** | 门店业务写入在本店数据库事务内完成；涉及订单资金时沿用 `Order` 行锁 → `OrderFinancialLock`（`orders/financial_lock.py`）→ `Wallet` 锁（多陪玩按账号 ID 升序加锁）。写操作通过 `client_request_id` + 请求路径与载荷 SHA-256 指纹保证幂等：同键同内容恢复原回执（`replayed: true` / `FUND_ALREADY_PROCESSED`），同键异内容返回 409（`REQUEST_ID_CONFLICT`）。已入账流水不可篡改，仅允许补偿交易或前向修复。 | [AGENTS.md](../../../AGENTS.md) · [14-关键数据与事务方案](../14-关键数据与事务方案.md) · `orders/state_machine.py` · `wallet/receipts.py` |
| **锁定接口契约（试用主流程 v2）** | `/api/users/{password-login,account-login,refresh,me}/`、`/api/stores/{current,available,switch,guarantee,closure}/`、`/api/orders/{quote,create,create/resolve,orders,orders/<id>,evaluate}/`、`/api/wallet/{info,topup,transactions,wechat-recharges}/` 及管理端充值/调账/赠送审批接口已锁定；响应外壳固定为成功 `{"code":0,"data":...,"msg":...}`、错误 `{"code":<HTTP状态>,"errorCode":"<大写码>","msg":"<中文>"}` 且带 `Cache-Control: no-store`、`Pragma: no-cache`。 | [33-试用主流程最小接口契约](../33-试用主流程最小接口契约.md) · `common/api_envelope.py` |
| **前端与设计基线** | 保留 `fronted/` 三端与既有契约，后端为唯一权威判定源（前端不得复刻计价或权限裁决，WebSocket 仅触发增量刷新而必须由 REST 回读）。后台与陪玩端固定为统一 B 端规范，老板端可购模块白名单定制不改资金/权限规则；字体统一 MiSans。 | [DESIGN.md](../../../DESIGN.md) · [AGENTS.md](../../../AGENTS.md) · `fronted/shared/src/order-lifecycle.ts` |
| **数据迁移与历史保留** | 结构化重构优先「零迁移」（`makemigrations --check --dry-run` 无新增）；首版按空库全新部署，不做旧线上数据接管。按第 7/20 轮用户已拍板口径：保留 `orders/` 三轨实现（ordinary/points/precise）、保留 `orders/ordinary_transfer_referral_refund.py::required_for_refund` 与 `users/login_sessions.py::session_for`、保留 `common/` 惰性逆向依赖直到有 Deletion Test 支撑收益。 | [REFACTORING_PLAN.md](../../architecture/REFACTORING_PLAN.md) · [topics/architecture/README.md](../topics/architecture/README.md) |

---

## 2. 架构与依赖地图

### 2.1 仓库规模基线（`767fa744` 实测）

| 区域 | 生产文件 / 行数 | 测试文件 / 行数 | 迁移文件 / 行数 | 备注 |
| --- | --- | --- | --- | --- |
| **后端总计**（`services/backend/`） | **1,306 文件 / 262,333 LOC** | **1,029 文件 / 254,069 LOC** | **828 文件 / 26,900 LOC** | 18 个 Django app + `config/`（45 文件 / 1,752 LOC） |
| 其中 `orders` | 581 文件 / 140,239 LOC | 480 文件 / 132,445 LOC | 348 文件 / 10,916 LOC | 占后端生产代码 **53.5%** |
| 其中 `console` | 113 文件 / 30,050 LOC | 112 文件 / 21,625 LOC | 45 文件 / 1,634 LOC | 后台接口与薪资/ROI |
| 其中 `stores` | 127 文件 / 22,788 LOC | 99 文件 / 24,154 LOC | 53 文件 / 2,072 LOC | 租户路由、License、平台管理 |
| 其中 `wallet` | 85 文件 / 19,158 LOC | 99 文件 / 29,732 LOC | 107 文件 / 4,002 LOC | 钱包、流水、押金、提现、充值 |
| 其中 `engagement` | 89 文件 / 18,551 LOC | 85 文件 / 22,867 LOC | 74 文件 / 2,512 LOC | 会员、VIP、签到、抽奖、邀请、H5 |
| 其中 `users` / `site_messages` | 54 (10,980) / 62 (6,668) | 65 (9,734) / 6 (660) | 69 (2,366) / 59 (1,358) | 认证资料与站内通知 |
| **前端总计**（`fronted/`） | **349 文件 / 98,683 LOC** | **63 文件 / 12,550 LOC** | — | 含 `admin`/`boss`/`provider`/`shared`（`.ts/.tsx/.js/.mjs/.cjs/.css`） |
| 其中 `admin` / `boss` / `provider` | 171 (54,435) / 84 (20,821) / 55 (15,066) | 32 (5,652) / 11 (1,896) / 1 (578) | — | 外加 `shared` 36 生产 (8,236) / 16 测试 (3,632) |
| **共享包**（`packages/money/`） | 2 文件（103 LOC JS + `index.d.ts`） | — | — | ESM 无构建直引，供 Vite 与测试消费 |
| **脚本与测试夹具**（`scripts/`） | 顶层 70 文件（`.py` 32 / `.cjs` 21 / `.mjs` 13 / `.json` 2 / `.md` 1 / `.txt` 1） | — | — | 另含 `scenarios/` 54 个隔离场景入口 |

### 2.2 后端模块边界与跨 App 依赖实测

运行 `python3 scripts/check_backend_layering.py --report` 实测（排除测试与迁移、`common` 除外）：

- **18 个业务 app 之间存在 127 条有向依赖边**：顶层跨 app `import` **2,818 条**、函数体内延迟 `import` **4,070 条**（合计 **6,888 条**）。
- **核心双向依赖环**（与目标分层 L3 `console` → L2 领域 → L1 `stores/club_accounts/users` → L0 `common/identifiers` 严重背离）：
  - `orders ↔ wallet`：`orders->wallet`（顶层 356 / 延迟 567）与 `wallet->orders`（顶层 16 / 延迟 259），典型如 `wallet/refund_priority.py`、`wallet/income.py`、`wallet/deposit_applications.py` 反向导入 `orders.models`、`orders.precise_settlement`、`orders.aftersale_scope`。
  - `orders ↔ stores`：`orders->stores`（348 / 131）与 `stores->orders`（30 / 72），`stores/platform_orders.py`、`stores/closure_obligations.py` 等平台/闭店编排直接操作 `orders` 模型。
  - `orders ↔ console`：`console->orders`（306 / 463）与 `orders->console`（43 / 141），领域层反向依赖后台权限 `console.permissions` 与 `console.payroll_event_barrier`。
  - `orders ↔ engagement`：`orders->engagement`（77 / 274）与 `engagement->orders`（33 / 269）。
  - `orders ↔ users`：`orders->users`（59 / 298）与 `users->orders`（18 / 110）。
- **L0 基础层边界泄漏（`services/backend/common/`）**：
  - `common/private_media.py`（305 LOC）在**模块顶层**直接导入 `club_accounts.{authentication,models,permissions,tokens}`（4 个模块）和 `stores.{context,media}`（2 个模块），并在函数体内延迟导入 `orders.room_image_integrity`、`orders.staff_auditions`、`users.voice_availability`（3 处）。按 [rounds-log.md](../topics/architecture/rounds-log.md) 第 10 轮，模型字段读权限已拆至 `media_access.py`，但 `private_media.py` 的认证/租户耦合与这 3 处业务特判仍留在 `common/`。
  - `common/compliance.py`（393 LOC）延迟导入 `stores.models`、`stores.context`、`console.models`；`common/catalog_images.py`（168 LOC）延迟导入 `stores.context`、`stores.hosts`；`common/rich_text.py`（114 LOC）与 `common/logging_utils.py`（156 LOC）延迟导入 `stores.context`。
  - `common/fronted_test_support.py`（35 LOC）与 `common/mysql_test_support.py`（103 LOC）为测试基础设施，不应与运行期基础库混放于 `common/`。
- **门面与残余视图延迟 import**：第 11–19 轮已将 `console/views.py`（55 LOC 门面）、`console/serializers.py`（66 LOC 门面）、`users/views.py`（48 LOC 门面）、`orders/serializers.py`（30 LOC 门面）拆出，但 `console/views_orders.py`（15 处同名不同源延迟 import）与 `orders/views.py`（4 处延迟 import）仍受函数体过长制约。

### 2.3 上帝模块（God Modules）清单

| 端 | 文件路径 | 行数 | 结构与职责混杂实况 |
| --- | --- | --- | --- |
| 后端 | `services/backend/orders/views.py` | **3,878** | 28 个类 / 52 个方法；`CreateOrderView` 单类 **986 行**（L950–L1935），`TipOrderView` 435 行，含目录/收藏/排行/报价/下单/核对/礼物/抢单/履约/评价全部视图。 |
| 后端 | `services/backend/console/views_orders.py` | **3,582** | 仅 1 个类 `OrderViewSet`（39 个方法），混杂订单列表、代派、抽成、转单、加购、售后、退款、结算、导出全部后台规则。 |
| 后端 | `services/backend/orders/aftersale.py` | **2,122** | 3 类 / 22 方法，集中售后开案、协商、退款执行与历史记录核对。 |
| 后端 | `services/backend/orders/points_transfer_refund_access.py` | **2,083** | 34 个顶层函数，积分转单退款凭证访问与复核。 |
| 后端 | `services/backend/console/views_wallet.py` | **1,959** | 8 个类 / 39 方法（钱包/充值/调账/奖罚/流水/报单/提现）。 |
| 后端 | `services/backend/engagement/services.py` | **1,928** | 10 类 / 61 顶层函数，VIP/升级/实销/播报/邀请/补贴耦合。 |
| 后端 | `services/backend/orders/addon_handover.py` | **1,918** | 4 类 / 35 顶层函数，加购交接全流程。 |
| 后端 | `services/backend/orders/models.py` | **1,887** | 48 个模型类（主单、履约段、加购、抢单、预约、协商、房间、补贴全在同一文件）。 |
| 后端 | `services/backend/orders/serializers_orders.py` | **1,818** | 4 个类 / 64 个方法，读路径序列化器承担过多聚合查询与计算。 |
| 后端 | `services/backend/console/payroll_calculation.py` | **1,104** | 1 类 / 24 顶层函数，薪资规则与退款核算耦合。 |
| 前端 | `fronted/admin/src/pages/Catalog.tsx` | **4,706** | Batch 1 初盘：商品、分类、玩法、老板分级、陪玩等级及**促销（promos）、优惠券（coupons）、横幅（banners）**路由；`#52 e686`（`27072a2d` 实测）确认含 10 个值导出 + 2 个类型导出，且 `ResourcePage`/`useSourceReviewState` 存在跨页消费；**`#52 e725`** 补记 `/promotions` 精确路由与审核状态所有权基线。 |
| 前端 | `fronted/admin/src/pages/Operations.tsx` | **3,924** | Batch 1 初盘误将优惠券纳入本页；`#52 e686`（`27072a2d` 实测）修正为默认导出 `ClubOperationsPage` 与命名导出 `OperationPage`、`CheckinPage`，覆盖 14 个唯一 `operationPages` 目标与既有 feed 例外（促销/券/横幅属 `Catalog.tsx`）；**`#52 e721`/`e722`** 实证 `ClaimsPage` 实际筛选行为与独立 feed 授权边界，**`#52 e737`** 给出两项初始值预填修复；现已由 **`Ryuchen/xa-52-p2-claims-prefill @ d09360eb`** 完成独立 QA PASS（**`msg_6dcfbe2df2a8` / `#52 e760`**，`2` 文件 `+339/-2`：`Operations.tsx` `+2/-2` + `operations-claims-prefill.test.ts` `+337`，`614/614` 单测、`393` lint、`3/3` 构建、未改父提交 `271d2331` 负对照在 `search=VIP` 与 `search=海洋搭子` 上按预期 `2/5` 失败，另附本地浏览器实证 `#52 e753`）；**当前活跃 Slot 2 `xa-52-p2-operations`（`ctx_6c5f8872b294`）** 已基于 `d09360eb` 启动 P2 边界拆分，验证计划并入 **`#52 e752`**（路由/权限外壳、`ClaimsPage` 查询/详情/草稿、process 上的 `expected_details` / `expected_status` / `expected_terms` 与 tag 动作上的 `expected_tag`〔`Operations` 无 `expected_version` 字段〕、3 处 `MutationInline` 调用方）与 **`#52 e755`**（P2 草稿持久化）。 |
| 前端 | `fronted/admin/src/pages/People.tsx` | **3,008**（拆后 **4**） | Batch 1 初盘误将角色/管理员/审计归入本页；`#52 e686`（`27072a2d` 实测）修正为仅导出 `UsersPage`、`EscortsPage`、`RegistrationsPage`（**管理员 Admins、角色 Roles 与审计 Audit 均归 `Settings.tsx`**，非 `People.tsx`）；`7ca00d05`（`#52 e723`）将 `CashDepositTopup` 弹窗接回 `EscortsPage`（3,008L→3,012L）；现已由 **`Ryuchen/xa-52-p1-people @ 271d2331`**（独立 QA PASS `msg_f7e87769a9c4` + 独立绑定浏览器实证 `#52 e742`）完成 P1 边界拆分，收口为 **4 LOC** 薄入口导出壳 + **18 个子模块（<= 384 LOC）**。 |
| 前端 | `fronted/provider/src/pages/Orders.tsx` | **2,692** | 陪玩抢单、报名、房间履约、转单、加购、协商、退款确认全在单页。 |
| 前端 | `fronted/admin/src/pages/Support.tsx` | **2,021** | 客服名片、咨询池、在线聊天与售后联动单文件。 |
| 前端 | `fronted/boss/src/business/community.tsx` | **1,915** | 会员、签到、成就、排行、券、收藏、积分、领奖、抽奖 9 个页面同文件；**`#52 e728`** 记录 9 条 Boss 社区路由读取，**`#52 e732`** 记录紧邻 P4 的受限抽奖标记修复（拼接舞台类名 token 缺陷与空白修正，恢复基础网格与独立 `reduced-motion` 类，**与 P4 页面拆分严格区分**）。 |
| 前端 | `fronted/admin/src/pages/Orders.tsx` / `Financials.tsx` | **1,862** / **1,834** | 后台订单与财务综合页。 |

### 2.4 前端架构与构建/测试工具链

- **三端结构不对称**：
  - `fronted/admin`（B 端控制台，184 `.ts/.tsx`）：拆出 `src/api/`（4 文件）、`src/lib/`（43 文件含测试）、`src/components/`、`src/pages/`。
  - `fronted/boss`（C 端 Web/H5，95 `.ts/.tsx`）：页面按多页面合并模块放在 `src/business/`（`account.tsx`、`commerce.tsx`、`community.tsx`、`content.tsx` 等），仅 `src/lib/utils.ts` 1 个文件。
  - `fronted/provider`（陪玩端，56 `.ts/.tsx`）：页面在 `src/pages/`、`src/components/`、`src/lib/`（7 文件）。
  - `fronted/shared`（共享层，26 `.ts/.tsx` + 16 tests）：`src/index.ts`（29 行桶文件）重导出会话、客户端、门店、生命周期、`@xa/money` 等。
- **工具链分裂**：仓库根使用 `pnpm@9.0.0`（`package.json`），`fronted/` 使用 `npm` + `package-lock.json`，后端使用 `services/backend/requirements.txt`（Python 3.13 + `ruff==0.17.6`），本地环境统一由 `deploy/dev.sh`（Colima + Docker Compose `xa-docker-local`）编排。

---

## 3. 状态与数据所有权地图

| 状态 / 数据域 | 权威事实源（Single Source of Truth） | 分裂 / 平行 / 隐蔽副路径 | 风险与观察 |
| --- | --- | --- | --- |
| **门店路由与库上下文** | 控制库 `stores.models.Store` + `StoreDomain`；运行时 `stores/hosts.py` → `stores/middleware.py` → `stores/context.py`（`_store` ContextVar）→ `stores/router.py`（`StoreRouter`）；异步经 `stores/tasks.py::StoreTask` headers 传递 `store_slug`。 | 1. `stores/context.py:35-37`：`current_database()` 在 `_store.get() is None` 时**静默回落 `'default'`**，且 `ISOLATED_CONTROL_PLANE` 默认为 `not DEBUG`（本地 `DEBUG=True` 时为 `False`），意味着非隔离环境漏绑上下文会静默写进 `default`。<br>2. `fronted/shared/src/store.ts:76-84`：非绑定域名允许读 URL `?store=` / hash `?store=`，且缺省回落 `DEFAULT_STORE_SLUG = "shenglang"`；管理端中立域另外维护 `sessionStorage["xa:fronted:admin:active-store:v1"]`。 | 控制库断连时允许用签名路由快照 `stores/routing_snapshot.py` 降级，仅限 `ISOLATED_CONTROL_PLANE=True` 且绑定主机域名。 |
| **身份、会话与权限** | 业务账号 `club_accounts.models.ClubAccount` + `club_accounts/tokens.py`（JWT 含 `store_slug`、`business_cycle`、`boss_session_generation`）；店内权限 `console/permissions.py`；平台主体与权限 `stores/platform_accounts.py`、`stores/platform_permissions.py`、`stores/platform_gate.py`。 | 1. `LEGACY_FORCE_AUTH_COMPAT` 仍被 **24 个生产/配置/测试基类文件**与 **758 个后端文件**引用；`console/permissions.py:10-14,310-325` 仍通过它桥接旧 `CustomUser` 并触发 `migrate_legacy_test_fixtures()`。<br>2. 前端 `fronted/shared/src/session.ts` 持有会话 `localStorage` + 内存 `Map` + `storage` 事件同步，但 `admin/src/lib/auth.ts` 将 `session.user` 强转 `any`，`admin/src/lib/platform-session.ts`（329 LOC）另立一套平台会话与 `fetch()`。 | 后台权限定义（`console/permissions.py`）位于 L3 `console/`，导致 `orders/views.py` 等领域模块必须反向 import `console`。 |
| **钱包余额、金额单位与幂等** | 店库 `wallet.models.{Wallet, Transaction, IdempotencyKey, IncomeHold}`；单位换算 `wallet/money.py`；订单资金互斥 `orders/financial_lock.py`；前端展示换算 `packages/money/src/index.js`（`@xa/money`）。 | 1. **单位常量重复定义**：`COIN_UNIT = 10` 在 `orders/refund_math.py:10`、`orders/points_redemption_math.py:11` 各写一份；`LEGACY_AMOUNT_LIMIT = 2147483647` 在 `wallet/money.py:9` 与 `fronted/admin/src/lib/format.ts:10,15` 各写一份。<br>2. **请求指纹分散**：`wallet/receipts.py:23-29`（用 `DjangoJSONEncoder`）未走 `common/canonical_json.py`，前端 `shared/src/client.ts:248-264` 自写 `stable()`。<br>3. **前端在途资金状态**：`shared/src/client.ts`（`localStorage` 镜像）+ `shared/src/fund-marker-storage.ts`（IndexedDB）+ `admin/src/lib/reviews.ts`（`sessionStorage`）三层并存，且 `admin/src/api/request.ts:68-179` 硬编码 10 个端点的校验逻辑。 | 金额公式分散在 `orders/refund_math.py`、`orders/points_redemption_math.py`、`console/payroll_calculation.py`、`wallet/refund_priority.py`，缺乏统一后端金额内核测试矩阵。 |
| **订单状态机与业务时钟** | `orders/state_machine.py`（`TRANSITIONS` + `transition()`）与 `orders/reservation_state_machine.py`；订单表 `orders/models.py`；数据库时钟契约 `orders/grab_clock_contract.py`、`wallet/settlement_clocks.py`、`stores/closure_clock.py`。 | 1. 订单状态机内嵌大量跨模块条件分支（L92–L326 直接耦合 `points_*`、`direct_payment_*`、`room_*`、`original_attribution`、`site_messages`、`wallet.services`、`wallet.refund_recovery_order`）。<br>2. 前端 `shared/src/order-lifecycle.ts`、`admin/src/lib/dict.ts`、`admin/src/lib/labels.ts`、`admin/src/components/Status.tsx`、`boss/src/business/ui.tsx`、`provider/src/lib/provider.ts` **6 处**各自维护状态枚举中文映射且文案存在分歧（`PENDING` 同时存在 `"待接单"` / `"待处理"`，而 `AGENTS.md` 要求服务状态写 `"待开始"`）。 | 周期任务的超时与恢复仍分散于 `CELERY_BEAT_SCHEDULE` 49 条任务。 |
| **前端存储与实时失效** | 服务端 REST 为唯一权威；WS `orders/consumers.py` + `fronted/shared/src/realtime.ts` 仅发失效信号。 | 仓库内 `localStorage`/`sessionStorage` 调用共 **113 处**（`shared` 34、`admin` 34、`boss` 25、`provider` 20）：除会话与资金键外，主题键不统一（`xa:boss:web:theme` vs `xa_fronted_provider_theme`，且被 `shared/src/store-closed.tsx` 硬编码分支读取）、草稿/审核/音效键散落组件内；`admin/src/lib/realtime.ts` 只被 `admin` 2 个文件引用。 | 新建业务模块时容易继续新增未带 `storeStorageKey()` 作用域的存储键。 |
| **配置与开关** | `services/backend/config/settings.py`（718 LOC）+ 门店级配置模型/字典（`stores/models.py`、`console/models.py`）。 | 1. `config/settings.py` 含 **143 处 `env_bool()`**，其中 **47 个 `*RECOVERY*` 开关**（30+ 通知恢复开关 + 业务恢复开关）与功能级开关、部署基础设施开关混置。<br>2. 测试配置分裂为 `config/` 下 **35 个 `*settings*.py`** + 业务 app 内 **4 个 `*settings*.py`**，以 `from .xxx_settings import *` 多层串联。 | License 与平台增值开关尚无统一 `entitlements` 裁决入口（见 `SAAS_TARGET_ARCHITECTURE.md §5`）。 |

---

## 4. 重复实现与真实调用方盘点

本节严格区分 **「必须保留的真实契约/差异」** 与 **「可安全收敛的意外重复」**。

### 4.1 后端重复与边界盘点

| 类别 | 现存分散点与实测调用规模 | 真实性判定 | 权威收敛目标 |
| --- | --- | --- | --- |
| **手写 `json.dumps` + `sha256` 绕过 `canonical_json` 守卫** | 第 2 轮已收口单行 `sha256(json.dumps(...))` 106 处，但 **`scripts/check_canonical_digests.py` 的正则仅匹配单行嵌套**，未拦住先赋值再哈希的两行写法。实测生产代码有 **39 个文件**同时含 `json.dumps` 与 `sha256`，仅 2 个（`console/config_readiness.py`、`orders/reservation_clock.py`）显式使用 `canonical_json`；其余 **37 个文件**（如 `wallet/receipts.py:25-29`、`wallet/refund_priority.py:14-30`、`stores/closure.py:45-50`、`site_messages/aftersale_open_notice.py:18-20`、`site_messages/aftersale_closure_notice.py:19-20`、`stores/routing_snapshot.py:28-30`、`console/order_export.py:100-102`）仍手写 `json.dumps` 参数。 | **意外重复（需守字节等价）** | 收敛至 `common/canonical_json.py`（`digest()` / `canonical_json()`；对 `wallet/receipts.py` 的 `DjangoJSONEncoder` 需补充受控兼容参数并以字节等价测试钉死；`salted_hmac` 调用点复用 `canonical_json()`）。同步把 `check_canonical_digests.py` 升级为 AST 检测。 |
| **站内通知投递骨架与同构表** | `site_messages/` 有 **39 个 `*_notice.py`**（共 **3,685 LOC**），**39/39** 均重复 `transaction.atomic` + `select_for_update` + 写 `Message` + `notify_messages_after_commit`；`site_messages/models.py` 含 **51 个同构 `Notice`/`Delivery` 模型**；`CELERY_BEAT_SCHEDULE` 含 **27 条 `site_messages.tasks.recover_*`**（`site_messages/tasks.py` 813 LOC、42 个 `@shared_task`）。 | **半结构重复（高价值、高影响）** | 投递执行骨架（锁、建 `Message`、提交后推送、异常处理）可先无迁移提取为深模块，各通知仅保留 `provenance` 校验；**51 张同构表合并需控制面/数据面迁移与历史回执对齐，列为需拍板延后项**。 |
| **测试 `*_settings.py` 增殖** | `config/` 下 **35 个 `*settings*.py`** + 业务 app 下 **4 个**（`chat/two_store_test_settings.py`、`console/test_platform_payroll_mysql_settings.py`、`engagement/broadcast_worker_redis_test_settings.py`、`engagement/test_vip_coupon_settings.py`），多个文件仅 3–15 行纯继承微调（如 `isolated_control_fast_test_settings.py` 3 行、`platform_cutover_browser_settings.py` 4 行、`team_progress_realtime_test_settings.py` 5 行）。 | **意外重复（需保留旧模块名兼容）** | 先清理重复常量与冗余 `import *`、归整为基线组合，再评估按场景参数化。 |
| **金额常量与上限常量分散** | `wallet/money.py` 定义 `LEGACY_COIN_UNITS = 10`、`COIN_HUNDREDTHS = 100`、`LEGACY_AMOUNT_LIMIT = 2_147_483_647`；`orders/refund_math.py:10`、`orders/points_redemption_math.py:11` 重复定义 `COIN_UNIT = 10`；前端 `admin/src/lib/format.ts:10,15` 硬编码 `2147483647`。 | **意外重复** | 后端纯常量收敛到 `wallet/money.py` 或新 `common/money_kernel/`；前端收敛到 `@xa/money`（`LEGACY_AMOUNT_LIMIT`）。 |
| **`common/` 混放与日志器未收口** | `common/` 共有 19 个生产文件 + 9 个测试文件（其中 `common/test_compliance.py` 等 5 个在 `common/` 根目录）；`common/logging_utils.py` 提供了脱敏与结构化日志，但 `wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py` 仍大量手写 `logging.getLogger(__name__)`。 | **部分意外重复 / 部分已裁定暂缓** | `common/private_media.py` 的测试夹具归属与 `test_access_redaction.py` 已归位；剩余 `common/` 惰性逆向依赖按第 20 轮决定暂留，待专项解耦。 |
| **`orders/` 三轨业务模块** | `orders/ordinary_*`（83 文件 / 13,920 LOC）、`orders/points_*`（155 文件 / 38,388 LOC）、`orders/precise_*`（20 文件 / 7,483 LOC），存在 8 组同名后缀。 | **真实业务差异（禁止合并）** | **保留三轨独立**，仅抽取经过逐分对账锁定的纯数学函数。 |
| **特殊协议响应体 & 1 行媒体包装** | `common/health.py`（`{'status': ...}`）、`wallet/wechat_recharge_views.py`（微信 MP `{'code':'FAIL','message':...}`）、序列化器内 1 行 `build_media_url` 包装（`chat/serializers.py`、`banners/serializers.py` 等）。 | **真实外部协议 / 良性包装（保留）** | 保持现状（符合 ADR 0002 / 第 4 轮 A-13 结论）。 |

### 4.2 前端重复与真实调用方盘点

| 类别 | 现存分散点与实测调用规模 | 真实性判定 | 权威收敛目标 |
| --- | --- | --- | --- |
| **三端完全一致的 UI 组件** | `fronted/{admin,boss,provider}/src/components/ui/` 中以下 **8 个组件**跨三端 SHA-256 逐字节完全一致（每端 406 LOC × 3 = **1,218 LOC**）：`avatar.tsx` (109L)、`card.tsx` (99L)、`dialog-layout.tsx` (53L)、`label.tsx` (23L)、`progress.tsx` (28L)、`scroll-area.tsx` (54L)、`separator.tsx` (27L)、`skeleton.tsx` (13L)。 | **意外重复（100% 同构）** | 迁入 `fronted/shared/src/ui/`（或子导出），三端删除副本并改从 `@xa/shared` 导入，净减 **812 LOC** 并消除漂移。 |
| **C 端（`boss` = `provider`）一致但与 `admin` 有意分化的 UI 组件** | 14 个组件（`alert-dialog`、`badge`、`button`、`checkbox`、`dropdown-menu`、`input`、`popover`、`select`、`sheet`、`switch`、`table`、`tabs`、`textarea`、`tooltip`）在 `boss` 与 `provider` 间 **100% 逐字节相同**，而 `admin` 因桌面密度差异有独立尺寸/样式（如 `button.tsx` `h-10` vs `h-9`、`table.tsx` `h-11 px-4` vs `h-12 p-3`）。 | **分层真实差异 + 端间意外重复** | `admin` 桌面密度**必须保留**；`boss` 与 `provider` 共享的基础交互组件可在确认 C 端同源策略后决定是否收进 `shared`（先列中优先级候选或与前端确认）。 |
| **`utils.ts` 三端 1 行重复** | `fronted/{admin,boss}/src/lib/utils.ts` 与 `fronted/provider/src/lib/utils.ts` 均为完全相同的 `export { cn } from "cn"`（1 行）。 | **良性路径别名（Retention）** | `@/lib/utils` 为 shadcn CLI 默认约定路径，保留 re-export 或统一即可，收益极低，不值得强改调用方。 |
| **加购退款范围计算与提议组件双份拷贝** | `boss/src/business/addon-refund-scope.ts`（286 LOC）与 `provider/src/lib/addon-refund-scope.ts`（347 LOC + 578 LOC 单测）平行演化；`boss/src/business/addon-refund-proposals.tsx`（260 LOC）与 `provider/src/components/AddonRefundProposals.tsx`（280 LOC）各自复制逻辑与样式，仅底层动作走 `shared/src/addon-refund-proposals.tsx`（171 LOC）。 | **意外重复（已有漂移！）** | `provider` 侧已多出 `ownAddonRefundDeductions`（100 单位尾额提示），`boss` 侧尚未同步或角色分化未抽象。应将公共纯计算与角色分支抽至 `shared`，避免继续分叉。 |
| **订单/业务状态中文映射 5 处分叉** | `shared/src/order-lifecycle.ts`、`admin/src/lib/dict.ts`、`admin/src/lib/labels.ts`、`admin/src/components/Status.tsx`、`boss/src/business/ui.tsx`、`provider/src/lib/provider.ts` 各自定义 `PENDING/GRABBED/IN_SERVICE/COMPLETED/CANCELLED` 字典。`dict.ts` 写 `PENDING: "待接单"`，而 `labels.ts` / `Status.tsx` / `boss/ui.tsx` / `provider.ts` 写 `PENDING: "待处理"`；`AGENTS.md` 新规范写服务状态「待开始」「服务中」「已完成服务」。 | **意外重复（已产生文案冲突）** | 收敛状态常量与**判别联合类型**到 `fronted/shared/src/order-lifecycle.ts`；文案调整须同步核对前端单测与验收口径，不擅自改现有契约测试断言。 |
| **API 客户端多点实例化与绕过** | `createApiClient` 在 `boss`（4 个文件）和 `provider`（3 个文件）被重复调用，而不是全端单实例；另有 **6 处业务代码直接调用原生 `fetch()`**（`admin`: `CatalogImage.tsx:44`, `catalog-media.ts:22`, `order-export-request.ts:57`, `platform-session.ts:273,288`; `boss`: `staff-delegation-audio.tsx:21`）。`admin/src/lib/format.ts` 的 `errorMessage`（14 文件引用）与 `shared/src/client.ts::apiErrorMessage` 平行。 | **部分真实差异（Blob/独立平台登录）/ 部分意外重复** | `order-export-request`（CSV 流）、`CatalogImage`/`staff-delegation-audio`（Blob/签名媒体）与 `platform-session`（中立平台域）属合理专用；`boss`/`provider` 的多个 `createApiClient` 应收敛为单端 `apiClient`，`errorMessage` 统一走 `shared`。 |
| **前端 `any` 类型逃逸热点** | 全仓前端生产+测试共 **233 处 `any`**（`boss` 121、`admin` 103、`shared` 9、`provider` **0**）。典型根因：`admin/src/lib/auth.ts:4`（`const profile: any = session.user`，扩散至 **37 个调用文件**）、`admin/src/lib/format.ts:21,26`（`identity(value: any)`、`providerNames(order: any)`）、`admin/src/api/request.ts:5,10,20,21,37,68`（6 处默认 `any`）、`shared/src/client.ts`（5 处）、`shared/src/trial-contract.ts`（`Record<string, any>`）。 | **可安全收敛的类型债** | 优先收紧 `auth.ts`、`format.ts`、`shared/src/client.ts`、`shared/src/trial-contract.ts`，零运行语义变化。 |

---

## 5. 技术选型与工程偏离清单

| 维度 | 现状实测与偏离 | 影响与风险 |
| --- | --- | --- |
| **CI 守卫与快速门禁缺口** | 1. `.github/workflows/ci.yml` 的 `backend` 快速 job **未运行 `config/test_architecture_baseline.py`**，该守卫被埋在包含 1,053 条已知失败的 `backend-suite` 中；若有人新增旧错误体、局部 `_truthy` 或破环门面 re-export，在 `backend` job 阶段不会立即失败。<br>2. `scripts/check_canonical_digests.py` 只扫单行 `sha256(json.dumps(...))`，漏掉 **37 个生产文件**的两行写法。<br>3. `backend-suite` 依赖 `scripts/known-failing-tests.txt`（**1,053 条**已知失败：`orders` 776、`engagement` 89、`stores` 51、`integrations` 45、`wallet` 38、`console` 18、`users` 17、`audition` 9、`chat` 7、`support` 2、`coupons` 1）；`Migration chain` 与 `backend-mysql`（线程局部 `store_b` 缺陷）均设为 `continue-on-error: true`，导致迁移链与 MySQL 并发在 PR 门禁上处于「红但不阻断」状态。 | 快速反馈失真；MySQL 行锁与空库迁移回归无法通过 CI 自动阻断。 |
| **前端工具链与 `shared/` 盲区** | 1. `fronted/shared/package.json` **没有 `tsconfig.json`、`typecheck` 或 `lint` 脚本**；`fronted/eslint-baseline.mjs` 仅扫描 `['admin', 'boss', 'provider']`，**完全跳过 `fronted/shared/src/`**（导致 `shared` 内 9 处 `any` 和潜在 floating promises 不受基线看护）。<br>2. 存量 ESLint 基线为 **682 条**（`admin` 417：含 237 `no-floating-promises` + 128 `no-explicit-any` + 13 `error-boundaries` + 13 `refs`；`boss` 212：含 126 `no-explicit-any` + 61 `refs` + 23 `no-floating-promises`；`provider` 53：含 34 `no-floating-promises` + 7 `refs` + 5 `exhaustive-deps`）。<br>3. 根仓库 `pnpm@9` 与 `fronted/` `npm`（`package-lock.json`）混用双包管理器。 | `shared/` 成为静态检查盲区；`admin`/`provider` 大量未处理的异步 Promise（271 处）存在静默失败风险。 |
| **Python 静态检查与类型能力** | `services/backend/ruff.toml` 仅开启 `F`、`B018`、`E9`，未引入导入排序（`I`）、现代语法/安全规则，也未配置 `mypy`/`pyright`。 | 重构移动模块时依赖人工与测试发现参数/类型错配。 |
| **可观测性与日志规范分裂** | `common/logging_utils.py` 已提供 `MONEY_LOGGER_NAME = 'xa.money'`、`JsonLogFormatter` 与 `redact_sensitive_urls`，但资金/任务核心模块（`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py`）仍混用非结构化 `logging.getLogger(__name__)`，缺少统一的 `store_slug` / `request_id` / `trace_id` 结构化上下文绑定。 | 线下或生产排障时难以按门店与请求号串联 Celery/资金链路。 |
| **后端测试基础设施与打桩耦合** | 测试对消费方/源模块的具体函数名高度耦合（`django.utils` 684 处、`orders.direct_payment` 68 处、`orders.views` 60 处（其中 `patch('orders.views.<name>')` 52 处跨 28 文件）、`console.views_orders` 54 处）。仅 `orders/tests/factories.py` 为集中测试工厂，其余 app 各自零散造数，且大量依赖 `ClubOperationConfig(pk=1)` 预设数据与 `LEGACY_FORCE_AUTH_COMPAT`。 | 拆分 `orders/views.py` 或迁移函数位置极易导致 mock 打桩静默失效（ADR 0008 已多次踩坑）。 |

---

## 6. 优先任务池（按「价值 × 安全性」排序）

每个切片均遵循 **小步、零业务变更、零数据库迁移、可独立验证、配自动化守卫** 原则，可直接作为后续 Batch 执行卡。各切片的分支谱系、独立 QA 证据、一次性合流预演实证与合入门禁详见 [02-progress-and-lineage.md](02-progress-and-lineage.md) 与 [03-remaining-scope-and-combined-validation-plan.md](03-remaining-scope-and-combined-validation-plan.md)。

> **#52 推进总览（严格区分已通过独立 QA、终审回执、待决合流与活跃切片）**：
> - **已通过独立 QA 的最新末端**：
>   - **后端谱系**：`Ryuchen/xa-52-mysql-fixtures @ a3cbeb7d`（`msg_8990735a7967`，`#52 e657`）→ **`Ryuchen/xa-52-redis-chat-driver @ a1f288b88fa3d206652a1629e050da55580138ba`**（`msg_9861a972e804`，`#52 e738`，单文件纯测试 diff `scripts/asgi-chat-network.cjs` `+108/-22`；file-backed SQLite `config.asgi_network_test_settings` 全量 827 迁移 + 本地真实 Redis 8.12.2 + 双真实 Daphne 4.2.3 进程实测，父提交 `a3cbeb7d` 预期 0/1 失败，候选 `a1f288b8` 1/1 PASS，含真实认领与双转单 API、9x HTTP 403、脱敏、2x HTTP 404 失效旧图 URL、无关与无 `chat:view` 账号隔离、未读失效通知、老板重连 HTTP 历史恢复、按账号私有图片 URL、`node --check` 退出 0 与 `chat.test_reception` 7/7；**WSL/Docker 容器启动器在 macOS 本地显式标注为 UNVERIFIED（无 `wsl.exe`）**；另 `a3cbeb7d` 的端口 `13306`、`deploy/local-validation.sh:67-70` `xa_verify` 错配与替代混赛交错继续保留单列）。
>   - **前端谱系**：`9dfa869e`（`msg_464941b8ed17`，`dom-fixture.ts` 测试去重）→ `7ca00d05`（`msg_2491e6797f81`，`#52 e723`，`CashDepositTopup` 弹窗重连）→ `271d2331`（`Ryuchen/xa-52-p1-people`，21 文件 `+4560/-3014`，`People.tsx` `3,012 -> 4 LOC` + `18` 子模块 `<= 384 LOC`，ESLint `396 -> 393`；QA PASS `msg_f7e87769a9c4`〔609/609 单测，仅单测/DOM 套件、未单跑独立 Chrome/Django〕+ 独立绑定浏览器实证 `#52 e742`）→ **`Ryuchen/xa-52-p2-claims-prefill @ d09360ebab4e1ddc1c1de511e875a15bb8c43cc7`**（父提交 `271d2331`，2 文件 `+339/-2`：`Operations.tsx` `+2/-2` 与 `operations-claims-prefill.test.ts` `+337`；**独立 QA PASS `msg_6dcfbe2df2a8` / `#52 e760`**：`614/614` 单测、`393` lint、`3/3` 构建、未改父提交 `271d2331` 负对照在 `search=VIP` 与 `search=海洋搭子` 上按预期 `2/5` 失败，另附本地浏览器实证 **`#52 e753`**）。
> - **合流验证终审回执与在途待决检查点（严格分离）**：
>   - **`a3cbeb7d + 7ca00d05` 最终回执（`msg_ab8950b0be64` / `#52 e751`，替代原阶段回执 `msg_e71355af1ad4`）**：组装/静态/定向后端（`128/130`，`2` 项 MySQL 跳过）/前端（`604/604`、`396` lint、`3/3` 构建）/冻结 `28/33` 契约（`22/22` 生产者、`30` 项 Node 断言）/Chrome 首次结账创建+重试（`1` 笔 `Order`、`1` 笔 `PAY`、`1` 个请求键、余额 `100000->80000`、HTTP `409 FUND_ALREADY_PROCESSED` 返回原回执）/People Chrome `2/2` **全部 PASS**；**显式保留原始严格离线全量 SQLite 失败明细**：共发现 `7,512` 项、执行 `7,347` 项，原始 `677` 失败 / `417` 错误 / `2,005` 跳过；去重后 `949` 项命中冻结清单、已执行测试中 `0` 项非冻结业务失败、`89` 项非清单错误**全部为 `LiveServer setUpClass socket.bind PermissionError [Errno 1]`**、`165` 个未执行测试体；`3` 项通知 HTTP 用例通过单次预绑定 `127.0.0.1` 监听器重跑 `3/3 PASS`；其余受沙箱阻断的 `LiveServer` 覆盖、合流快照上的真实 MySQL/Redis、远端 GitHub Actions/Node 22 与 Owner 合入门禁均标为 **`UNVERIFIED`**。（更早历史检查点：`a3cbeb7d + 4309c3b8` `#52 e664`、`45fad905 + f13bd87c`、`ba8a2961 + aa6548a4`）。
>   - **最新待决合流检查点（显式 PENDING）**：针对 **`a1f288b8 + 271d2331`** 派发的合流 QA（**`msg_a1935216a396`**，按 **`#52 e743`** 核实 **`107 BE + 266 FE = 373`** 条互不相交路径）**显式保持 `PENDING`**，直至其自身最终回执到达，严禁与 `msg_ab8950b0be64` / `#52 e751` 或单分支 QA 混同。
> - **当前活跃 Slot 2 与后续排队（含 P2 拆分验证计划扩展）**：
>   - **活跃 Slot 2（P2 `Operations.tsx` 边界拆分）**：**`xa-52-p2-operations`**（`ctx_6c5f8872b294`，基于已通过独立 QA 的前端末端 **`d09360eb`**），验证计划明确纳入 **`#52 e752`**（setup-isolated 后端与依赖所有权：路由/权限外壳、`ClaimsPage` 查询/详情/草稿、process 上的 **`expected_details`** / **`expected_status`** / **`expected_terms`** 与 tag 动作上的 **`expected_tag`**〔`Operations` 无 `expected_version` 字段〕、3 处 `MutationInline` 调用方；受限后端预绑定监听与过期状态 409 详情观察独立于合流门禁与浏览器基线保留）与 **`#52 e755`**（P2 草稿持久化）。
>   - **后续排队大页**：P3 `Catalog.tsx`（附 `#52 e686` 与 `#52 e725` `/promotions` 路由及审核状态所有权基线）→ P4 `boss/community.tsx`（附 `#52 e728` 9 路由读取与紧邻 P4 但独立于拆分的 `#52 e732` 受限抽奖标记修复）。
> - **显式延后决策**：**D-01..D-09**、5 项遗留政策假设、`admin/Orders.tsx` 状态日志 `enumLabel` 文案复核及 Owner 合入/推送/发布审批门禁保持不变（`#38` 维持 `Canceled`）。

| 排序 | 切片编号与名称 | 状态 | 目标文件 / 调用方 | 唯一权威实现 | 行为与测试基线命令 | 锁定规则的守卫 | 预期收益 | 风险 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **1** | **Slice 1：将 `test_architecture_baseline` 纳入 CI 快速门禁** | `Done+QA`（`81a171cf`） | `.github/workflows/ci.yml`（`backend` job）；检查 `services/backend/config/test_architecture_baseline.py` | `config/test_architecture_baseline.py` | `python manage.py test config.test_architecture_baseline --settings=config.test_settings --noinput`（QA 实测 14.974s；纯 `python -m unittest` 会触发 5 处 `AppRegistryNotReady` 报错） | CI `backend` job 独立 step（阻断式） | 立即把旧错误体/布尔表/隔离配置/门面守卫从慢套件提前到 ~15s 快速阻断门禁（实测 23/23 用例 14.974s，非 10s 内保证） | **极低** |
| **2** | **Slice 2：`fronted/shared` 纳入 TypeScript 与 ESLint 基线覆盖** | `Done+QA`（`3d5d0018`） | `fronted/shared/{package.json,tsconfig.json,eslint.config.js}`、`fronted/eslint-baseline.mjs`、`fronted/eslint-baseline.json`、`fronted/shared/src/{client.ts,session.ts,trial-contract.ts}` | `fronted/shared/eslint.config.base.js` + `eslint-baseline.mjs` | `pnpm run verify:frontend`（typecheck + lint + 532+ 测试 + build） | `eslint-baseline.mjs` `terminals` 加入 `'shared'`；`shared` 独立 `tsc --noEmit` | 消灭共享层类型与 `no-floating-promises` 盲区，清理 `shared` 9 处 `any` | **低** |
| **3** | **Slice 3：三端完全同构 8 个 UI 组件收口到 `fronted/shared`** | `Done+QA`（`3be85ff6`） | `fronted/{admin,boss,provider}/src/components/ui/{avatar,card,dialog-layout,label,progress,scroll-area,separator,skeleton}.tsx`（24 个文件）及三端调用方 | `fronted/shared/src/ui/`（经 `@xa/shared` 导出） | `pnpm run verify:frontend` + 逐个校验三端 build 产物无样式/导出回归 | 在 `fronted/` 新增轻量检查或 lint `no-restricted-imports` 禁止三端新建该 8 个 UI 副本 | 实测净减 **-682 LOC**（`+201/-883`，86 文件，24 份重复文件 → 8 个共享基础组件，56 处调用方迁移，三端构建 CSS 校验 121/121 Tailwind utilities），彻底消除跨端漂移 | **低** |
| **4** | **Slice 4：消除 `admin` 核心基础模块的类型逃逸（`auth` / `format` / `request`）** | `Done+QA`（`3e8f640e`，与 Slice 5(FE) 合并交付） | `fronted/admin/src/lib/auth.ts`（37 调用方）、`fronted/admin/src/lib/format.ts`（24+ 调用方）、`fronted/admin/src/api/request.ts` | `shared/src/session.ts` 扩展强类型 `SessionUser` + `@xa/money` | `pnpm run verify:frontend` + `eslint-baseline.mjs` 实测下降数并更新基线 | `fronted/eslint-baseline.json` 收紧 `admin/@typescript-eslint/no-explicit-any`（128 → 118） | 移除扩散至 37 个页面的 `profile: any` 传染源，暴露隐含字段拼写错误 | **低** |
| **5** | **Slice 5：统一前后端金额常量与单实例 `createApiClient`** | `Done+QA`（BE `d79dd841` + FE `3e8f640e`） | `orders/refund_math.py:10`、`orders/points_redemption_math.py:11`、`fronted/admin/src/lib/format.ts:10,15`；`boss/src/business/{closure-card,guarantee-card,addon-refund-proposals}.tsx`、`provider/src/components/AddonRefundProposals.tsx`、`provider/src/lib/pass-recovery.ts` | 后端 `wallet/money.py`；前端 `@xa/money` + 单端 `bossClient`/`providerClient` | `pnpm run verify:frontend` + `./deploy/dev.sh TestSQLite orders.tests.test_refund_math orders.tests.test_points_redemption_math` | 前端单测校验 `boss`（4→1）/ `provider`（3→1）仅各自导出 1 个 `createApiClient` 实例 | 消除硬编码 `COIN_UNIT`/`2147483647` 与多实例客户端分散 | **低** |
| **6** | **Slice 6：后端 `canonical_json` 守卫升级 AST 检测并收敛分步 `json.dumps + sha256`** | `Done+QA`（`d79dd841`，与 Slice 5(BE) 合并交付） | `scripts/check_canonical_digests.py` + 分批迁移 37 个生产文件中的纯哈希调用（先非账本如 `site_messages/*_notice.py`、`stores/closure.py`，再审计型如 `wallet/refund_priority.py`） | `services/backend/common/canonical_json.py` | 逐批补写与原 `json.dumps` 字节等价单测 + `python3 scripts/check_canonical_digests.py` + 对应模块 SQLite/MySQL 测试 | `check_canonical_digests.py` 改为 AST 检查 `json.dumps` 结果流入 `sha256` / `salted_hmac`（6 处显式例外棘轮） | 实测迁移 40 处拆行写法（28 模块）并锁定 6 处例外，0 违例 | **低–中**（凭证敏感，必须逐条字节等价验证） |
| **7** | **Slice 7：收敛 `boss` 与 `provider` 双份 `addon-refund-scope` 与 `AddonRefundProposals`** | `Done+QA`（`33f7f59b` · `msg_6941b929d6bb`） | `boss/src/business/addon-refund-scope.ts`（286L）、`provider/src/lib/addon-refund-scope.ts`（347L）、`boss/src/business/addon-refund-proposals.tsx`（260L）、`provider/src/components/AddonRefundProposals.tsx`（280L） | `fronted/shared/src/addon-refund-scope.ts` + `shared/src/addon-refund-proposals.tsx` | 独立 QA PASS：4/4 typecheck、662/662 lint、543/543 单测（87/87 定向含 12 迁移+60 范围+15 组件）、3/3 构建、12/12 角色差分校验（6 boss + 6 provider）；浏览器与 Node 22 CI 未验 | 角色显式传参（`'boss' \| 'provider'`），`switch-exhaustiveness-check` + 退役 `addon-refund-decision.ts` 删除守卫 | 累计净减 **-566 LOC**，ESLint 基线 692→662，彻底退役旧 `addon-refund-decision.ts` | **中** |
| **8** | **Slice 8：提取 `site_messages/*_notice.py` 通知投递深模块（零迁移）** | `Done+QA`（`50747124`） | `services/backend/site_messages/*_notice.py`（39 文件 / 3,685 LOC，39/39 重复事务+锁+推送骨架） | `services/backend/site_messages/delivery.py`（统一原子锁、建 `Message`、commit 后推送、异常日志） | `./deploy/dev.sh TestSQLite site_messages` + 补充回环 LiveServer 3/3 PASS（`msg_b6e854a2f8cb`；MySQL 行锁与并发未在 SQLite 下验） | `config/test_architecture_baseline.py` 禁止新建 `*_notice.py` 手写 `notify_messages_after_commit` | 保留 51 张表结构零迁移前提下，消除 39 份重复投递骨架并统一结构化日志（实测 42 文件 `+2721/-1623`，净 +1,098 LOC） | **中** |
| **9** | **Slice 9：收敛前端订单/业务状态枚举与判别联合类型** | `Done+QA`（`4fca868a` · `msg_1f25a38c7c10`） | `fronted/shared/src/order-lifecycle.ts`、`admin/src/lib/{dict.ts,labels.ts}`、`admin/src/components/Status.tsx`、`boss/src/business/ui.tsx`、`provider/src/lib/provider.ts`（18 文件 `+664/-112`） | `fronted/shared/src/order-lifecycle.ts`（统一订单状态权威定义与标签映射） | 独立 QA PASS（`msg_1f25a38c7c10`）：558/558 单测通过；真实浏览器与 Node 22 CI 未验 | ESLint `@typescript-eslint/switch-exhaustiveness-check: error` + `shared/order-lifecycle.ts` 唯一权威 | 消除跨端字符串状态表分叉，使后端状态机约束在编译期生效 | **中** |
| **10** | **Slice 10：清理前端存量 `no-floating-promises`（10A + 10B 全仓清零）** | `Done+QA`（10A `aa6548a4` · `msg_fe3c394f1934` §A；10B `7bf4a523` · `msg_919cd0bc31e3`） | 10A 清零 `boss`（23→0）+ `provider`（4→0）；10B 清零 `admin` 全部 **237→0**（9 生产 + 228 测试），全仓前端 `no-floating-promises` = **0** | 明确 `await` / `void` + `.catch()` 错误提示 | 10B 独立 QA PASS（`msg_919cd0bc31e3`，`/tmp/xa-52-slice10b-qa.31Vbq6It`）：ESLint 635→398、561/561 单测；真实浏览器与 Node 22 CI 未验 | `fronted/eslint-baseline.json` 收紧至 398（全仓前端 `no-floating-promises` 归零） | 彻底消除三端异步静默吞错风险 | **低–中** |
| **11** | **Slice 11：拆分超大前端页面（11A `Support` + 11B `Financials` + 11C `admin/Orders` + 11D `provider/Orders` + 路由边界守卫 `27072a2d` + 测试 DOM-Fixture `9dfa869e` + People 弹窗重连 `7ca00d05` + P1 `People` 拆分 `271d2331` + P2 预填 `d09360eb` 均已 QA；Slot 2 P2 `Operations` `xa-52-p2-operations` 进行中，P3–P4 排队）** | `Done+QA`（11A `8118b250`；11B `b959df06`；11C `7abe1201`；11D `11b2ed8f`；边界守卫 `27072a2d` · `msg_f29bc09e9377`；DOM-Fixture `9dfa869e` · `msg_464941b8ed17`；People 弹窗 `7ca00d05` · `msg_2491e6797f81`；P1 `People` `271d2331` · `msg_f7e87769a9c4` + `#52 e742`；**P2 预填 `d09360eb` · `msg_6dcfbe2df2a8` / `#52 e760` + `#52 e753`**）；P2 `Operations` `In-Progress`（Slot 2 **`xa-52-p2-operations` · `ctx_6c5f8872b294`**，基于 `d09360eb`）；P3–P4 `Queued`（见 03 文档第 3 节） | 已完成：11A `Support.tsx`（2,021L→5L）；11B `Financials.tsx`（1,834L→7L）；11C `admin/Orders.tsx`（1,861L→3L）；11D `provider/Orders.tsx`（2,693L→7L）；路由边界守卫 `27072a2d`；测试 DOM-Fixture `9dfa869e`；People 弹窗重连 `7ca00d05`；P1 `People.tsx`（21 文件 `+4560/-3014`，`3,012L→4L` + 18 子模块 `<= 384L`）；**P2 预填 `d09360eb`（`Operations.tsx` `+2/-2` + `operations-claims-prefill.test.ts` `+337`）**。在途：P2 `Operations.tsx`（Slot 2 `xa-52-p2-operations` `ctx_6c5f8872b294`，并入 `#52 e752` 路由/权限外壳、`ClaimsPage` 查询/详情/草稿、process 上的 `expected_details`/`expected_status`/`expected_terms` 与 tag 动作上的 `expected_tag`〔无 `expected_version`〕、3 处 `MutationInline` 调用方及 `#52 e755` 草稿持久化）。待办：P3 `Catalog.tsx`（`#52 e725`）、P4 `boss/community.tsx`（含独立 `#52 e732`） | 按 `#52 e686`、`e721`/`e722`、`e725`、`e728`、`e752`、`e755` 核实的精确公开导出、依赖所有权与草稿持久化边界拆分为同目录私有模块（入口页仅作布局壳 + 共享 `ts-module-graph.ts` / `page-boundary-helper` / `dom-fixture.ts`） | **`d09360eb` QA PASS（`msg_6dcfbe2df2a8` / `#52 e760`）**：`614/614` 单测、`393` lint、`3/3` 构建、未改父提交 `271d2331` 负对照在 `search=VIP` 与 `search=海洋搭子` 上 `2/5` 按预期失败 + 本地浏览器 `#52 e753`；`271d2331` QA PASS（`msg_f7e87769a9c4`：4/4 typecheck、393/393 lint、609/609 单测〔含 5/5 `people-decomposition` 与 4/4 `people-deposit-dialog`〕、3/3 构建；另绑定 `#52 e742`） | `ts-module-graph.ts` + `page-boundary-helper` + `runtime-dependency-cycles.test.ts`（已取代 `d2d13c81` 的仅静态边局限：现同时拦截静态边与可解析字符串字面量 `import()` 运行时环，仅计算型/非字面量动态 `import(expr)` 在静态图之外）+ eslint 基线只降不升（396 → 393） | 已拆出高频维护 5 大页并完成 P2 Claims 预填 QA PASS；Slot 2 `xa-52-p2-operations` 拆分进行中（含 `#52 e752`/`e755`），`admin/Orders.tsx` 状态日志 `enumLabel` 文案留待后续复核 | **低–中** |
| **12** | **Slice 12：收敛 `config/*settings*.py` 测试配置继承链与冗余 3–10 行文件** | `Done+QA`（`ba8a2961` · 附 `msg_6f731fcc4e06` 37 模块 74 对等价复核） | `services/backend/config/*_settings*.py`（35 个文件）与 4 个 app 级 `*settings*.py` | `config/test_isolation.py` + 命名参数化场景基类（保留旧入口名 re-export） | QA 实测 70/70（22.712s）、ruff 27/27、39/39 模块零导入失败，37 模块 74 对校验 100% 保留值与 `CELERY_BEAT_SCHEDULE` 等价（`PRODUCTION_SCHEDULE` 全仓 0 外部调用方；实库 MySQL/Redis/容器套件未验） | `TestIsolationSettingsTest` 扩展门禁：禁止新增纯 5 行以内的 `*settings*.py` 克隆 | 治理 39 个碎片化 settings 文件（27 文件 `+464/-204`），降低 `STORE_CHANNEL_LAYER` 类漏抄风险 | **中** |

---

## 7. 待拍板 / 延后项（Deferred / Needs Owner Decision）

以下事项涉及**产品口径、数据库迁移、跨团队/大面积测试打桩改造或重大架构调整**，已与上述安全切片严格隔离，不阻塞 Slice 1–12 推进：

| 编号 | 事项 | 涉及范围 / 现状证据 | 阻塞原因与需裁定问题 |
| --- | --- | --- | --- |
| **D-01** | **拆分 `orders/views.py`（3,878 LOC / 28 类）** | 52 处 `patch('orders.views.<name>')` 跨 28 个测试文件；`notify_order_update` 被 9 个类调用、`ensure_provider_dispatch_locks` 被 5 个类调用。 | 第 20 轮已定「暂不拆」：拆文件会导致跨类单点打桩静默失效。需拍板：**测试改为按领域模块打桩，还是先将通知/锁抽成可注入端口？** |
| **D-02** | **合并 `site_messages/models.py` 51 张同构通知表及 27 条 Celery Beat 扫描** | 51 个 `<Event>NoticeDelivery` 模型 + 49 条 `CELERY_BEAT_SCHEDULE`（含 47 个 `*RECOVERY*` 开关）。 | 涉及数据模型重构与不可逆迁移，且需按业务逐类回归通知恢复专项；建议先完成 Slice 8（无迁移逻辑收口），再排期迁移合并表与统一 outbox 扫描器。 |
| **D-03** | **打通 `stores/context.py` fail-fast 与生产常开 `ISOLATED_CONTROL_PLANE`** | `current_database()` 无上下文仍回落 `'default'`；`ISOLATED_CONTROL_PLANE` 默认 `not DEBUG`（本地测试与部分用例依赖 default 回落）。 | 强行抛出异常会打断未显式切店的旧单测/脚本；需按 R1.1 方案分写路径/读路径灰度开关与双店专项推进。 |
| **D-04** | **建立后端统一金额内核 `common/money_kernel/` 与 `orders↔wallet` 单向化** | 资金公式分散在 `orders/refund_math.py`、`orders/points_redemption_math.py`、`console/payroll_calculation.py`、`wallet/refund_priority.py`；`orders↔wallet` 双向依赖边 923 + 275 处。 | 触及核心资金计算与大量跨 app 调用链，需先建立 characterization test 矩阵并严格遵守同一原付款单责任人边界。 |
| **D-05** | **建立 `stores/entitlements` 统一权益裁决与三层开关治理** | `config/settings.py` 143 处 `env_bool()`；控制面 License/增值功能与门店字典尚未经统一裁决服务拦截。 | 涉及控制库新表迁移、签名授权快照扩展与断库演练（对应 R3 / M5 里程碑）。 |
| **D-06** | **解决 CI 两条长期红/豁免门禁与 1,053 条已知失败基线** | `.github/workflows/ci.yml`：`Migration chain`（缺 `ClubOperationConfig pk=1` 种子）、`backend-mysql`（`AttributeError: '_thread._local' object has no attribute 'store_b'`）、`known-failing-tests.txt`（1,053 条）。 | 需决定：在测试运行器中修复 `store_b` 线程局部连接与种子引导，并分批清偿 `orders`（776 条）等存量失败用例。 |
| **D-07** | **退役 `LEGACY_FORCE_AUTH_COMPAT` 与 `console/permissions.py` 权限下沉** | `LEGACY_FORCE_AUTH_COMPAT` 在 758 个后端文件与 24 个生产/基类模块出现；`console/permissions.py:10` 反向引 `club_accounts.services`。 | 需决定何时将存量测试与旧端会话全部切到 `ClubAccount`（不兼容 `CustomUser`），以及何时下沉权限表至 `common/permissions` 解除 `orders->console` 依赖。 |
| **D-08** | **前端统一 `/api/v1/` 前缀、双包管理器与 C 端 14 个 UI 组件是否合并** | `config/urls.py` 仍为 `/api/<app>/`；根 `pnpm` vs `fronted/` `npm`；`boss` 与 `provider` 间 14 个一致但与 `admin` 不同的 UI 组件。 | `/api/v1/` 需与前端及契约 33 同步排期；包管理器与 14 个 UI 组件去留需前端团队确认产品演进方向（`boss` 与 `provider` 是否长期保持同构外观）。 |
| **D-09** | **`orders/` 三轨实现（ordinary / points / precise）与零调用契约函数** | 83 + 155 + 20 个文件；`required_for_refund` 与 `session_for`。 | 第 7/20 轮已由用户明确拍板「保留不改」，列作显式不纳入本轮去重范围的冻结项。 |
