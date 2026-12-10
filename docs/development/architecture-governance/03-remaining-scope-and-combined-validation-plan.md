# 12 域剩余范围审计与一次性隔离合流验证方案

> **审计基准与适用边界**
> - **后端谱系最新已验末端**：`ba8a29614955d26df20bc22c5bef58f0df29b9e1`（Slice 1 → Slice 8 → Slice 5(BE)+6 → Slice 12，独立 QA 均已 PASS）
> - **前端谱系最新进展**：已验至 Slice 4+5(FE)（`3e8f640ef642261f2564e2b57c1cec94a96297a4`），`Slice 7`（`xa-52-slice7-addon-refund` 初版 `820eaf88`）正在 `ctx_02fdca3d36e6` 跟进收口，后续排队 `Slice 10`
> - **前置台账**：[01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) · [02-progress-and-lineage.md](02-progress-and-lineage.md) · [ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md)

---

## 1. 原 #52 十二个覆盖域逐域审计

下表逐一盘点原 XA #52 治理盘点覆盖的 **12 个工程域**，明确区分三件事：**① #52 已经通过切片与守卫锁住的部分**、**② 不触发库表迁移与业务改口前提下仍可考虑的可逆安全切片（按证据优先级排序）**、**③ 必须交由 Owner / 架构拍板而严禁擅自推进的延后项（`D-01`..`D-09`）**。

| 序号 | 覆盖域 | #52 已收敛内容与自动化守卫 | 剩余可逆安全切片（按证据排序） | 显式延后与需拍板项（含决策 Owner） |
| --- | --- | --- | --- | --- |
| **1** | **UI 与设计系统**<br>*(UI & design system)* | **Slice 3（`3be85ff6`）**：8 个三端 SHA-256 同构基础 UI 组件迁入 `fronted/shared/src/ui/`，删除 24 个副本、迁移 56 个调用方（实测 `-682 LOC`），在 `admin/src/index.css` 补 `@source ../../shared/src`，新增 `ui-dedup.test.ts` 4 项守卫，且三端构建 CSS 校验 121/121 Tailwind utilities 完整。<br>**Slice 7（进行中）**：正收敛 `boss`/`provider` 双份 `AddonRefundProposals`（初版 `-496 LOC`）。 | 1. 完成 **Slice 7** 跟进与独立 QA（高确定性，已入在途分支）。<br>2. **Slice 11**（中低优先级）：按 Tab 拆解 `admin` 超级页面（`Catalog.tsx` 4,706L、`Operations.tsx` 3,924L、`People.tsx` 3,008L、`Support.tsx` 2,021L）及 `provider/Orders.tsx`（2,692L），不改路由与对外契约，降低合并冲突。 | **D-08**：`boss` 与 `provider` 间其余 14 个同构但与 `admin` 桌面密度不同的 UI 组件是否收口共享。<br>**决策 Owner**：前端团队负责人 + 产品负责人（确认 C 端两终端外观是否长期同源）。 |
| **2** | **领域模型**<br>*(Domain models)* | **Slice 8（`50747124`）**：在**零迁移**前提下提取 `site_messages/delivery.py` 深模块，清理 39 个 `*_notice.py` 重复投递骨架并加 AST 守卫。<br>**Slice 5(BE)（`d79dd841`）**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 的 `COIN_UNIT` 收敛至 `wallet.money.LEGACY_COIN_UNITS`。 | **无剩余低风险安全切片**。剩余领域重复均紧贴核心资金口径、三轨契约或大规模表合并，无法在不做迁移或长篇特性测试前提下安全合并。 | **D-02**：合并 `site_messages/models.py` 51 张同构表；<br>**D-04**：抽取 `common/money_kernel/` 并解除 `orders↔wallet`（923+275 边）双向耦合；<br>**D-09**：`orders/` 三轨实现（83/155/20 文件）与零调用契约函数（已拍板冻结保留）。<br>**决策 Owner**：仓库 Owner + 后端负责人（D-04 资金口径需产品复核）。 |
| **3** | **API 契约**<br>*(API contracts)* | **Slice 4+5(FE)（`3e8f640e`）**：将 `LEGACY_AMOUNT_LIMIT` 收敛到 `@xa/money`（8 项边界校验），收紧 `admin/src/api/request.ts` 类型，并把 `boss`（4→1）与 `provider`（3→1）多点 `createApiClient` 统一为单实例+单测守卫。<br>**Slice 1（`81a171cf`）**：将既有响应外壳与错误体守卫纳入 CI 阻断。 | **无剩余低风险安全切片**。核心主流程 v2 契约已锁定，其余如 `/api/v1/` 前缀迁移或旧包装替换均属破坏性契约变更。 | **D-08**：全端是否及何时统一切换 `/api/v1/` 前缀。<br>**保留项（ADR 0002 / 第 4 轮）**：`common/health.py`、`wallet/wechat_recharge_views.py` 特殊协议体保留不改。<br>**决策 Owner**：前后端负责人 + 仓库 Owner。 |
| **4** | **状态与数据流**<br>*(State & data flow)* | **Slice 4（`3e8f640e`）**：切断 `admin/src/lib/auth.ts`（扩散至 37 调用方）与 `format.ts` 的 `any` 传染源，ESLint `admin` `no-explicit-any` 从 128 降至 118。<br>**Slice 7（进行中）**：正将 `addon-refund-decision.test.ts` 迁回 `addon-refund-scope.ts` 并退役 `addon-refund-decision.ts`。 | 1. **Slice 7** 收口退役 `addon-refund-decision.ts`。<br>2. **Slice 10**（排在 Slice 7 QA 后，高证据确定性）：先清零 `boss`（23 条）与 `provider`（34 条）存量 `no-floating-promises`，再按页推进 `admin`（237 条），直接消除异步静默吞错。<br>3. **Slice 9**（中风险，需谨慎）：统一 5 处前端订单状态映射至 `order-lifecycle.ts` 判别联合类型，须逐条核对 `"待接单"` vs `"待处理"` 与 `AGENTS.md` 「待开始」的既有测试断言。 | **D-01**：拆分 `orders/views.py`（3,878L / 28 类，受 52 处 `patch('orders.views.<name>')` 跨 28 测试文件制约）；<br>前端三层在途资金/本地存储键（113 处 `localStorage`/`sessionStorage`）与未收口主题键若涉及跨版本用户态，需按端核对后治理。<br>**决策 Owner**：仓库 Owner + 后端/前端负责人。 |
| **5** | **数据访问与缓存**<br>*(Data access & caching)* | **Slice 5(BE)+6（`d79dd841`）**：40 处分步 `json.dumps` 指纹/HMAC（28 模块）迁移至 `common.canonical_json`，`check_canonical_digests.py` 升级 AST 守卫与 6 处棘轮并附字节等价测试；<br>**Slice 8（`50747124`）**：统一 `site_messages` 事务锁与提交后推送入口。 | **无剩余零迁移安全切片**。数据库路由、控制库故障降级快照与行锁并发均强依赖真实 MySQL/Redis 环境。 | **D-03**：打通 `stores/context.py` 无上下文 fail-fast（移除静默回落 `'default'`）与生产常开 `ISOLATED_CONTROL_PLANE`；<br>**未验证边界补课**：Slice 8 在 MySQL 实库下的行锁与并发投递回归（`TestMySQL`）。<br>**决策 Owner**：后端架构负责人 + 仓库 Owner。 |
| **6** | **配置**<br>*(Config)* | **Slice 12（`ba8a2961`）**：收敛碎片化 `*settings*.py` 继承链，保留 39/39 旧模块导入等价（38/39 零有效配置差异，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 预期不同），并新增守卫禁止新增 5 行以内克隆文件。 | **无剩余安全切片**。其余配置复杂度主要来自运行期功能开关与 License 权益裁决耦合。 | **D-05**：治理 `config/settings.py` 中 143 处 `env_bool()`（含 47 个 `*RECOVERY*` 开关），建立 `stores/entitlements` 统一权益裁决与三层开关体系。<br>**决策 Owner**：产品/架构负责人 + 仓库 Owner（对应 R3 / M5）。 |
| **7** | **错误与重试**<br>*(Errors & retries)* | **Slice 1（`81a171cf`）**：将既有旧错误体/布尔判定防回退基线测试转为 CI 快速阻断步。<br>**Slice 8（`50747124`）**：集中收口 39 个站内通知的投递异常与提交后重推封装。<br>**Slice 10（待执行）**：准备清理前端未捕获 Promise。 | **Slice 10**：清零 `boss`/`provider` 的 `no-floating-promises` 属于最直接的异步错误显式化安全切片。 | **D-02**：收口 `CELERY_BEAT_SCHEDULE` 中 27 条 `site_messages.tasks.recover_*` 定时恢复扫描为统一 outbox 调度。<br>**决策 Owner**：后端负责人 + 运维/仓库 Owner。 |
| **8** | **日志与可观测性**<br>*(Logging & observability)* | **Slice 8（`50747124`）**：`site_messages/delivery.py` 已在统一深模块内收敛了 39 个通知路径的投递日志与脱敏异常处理。 | **候选安全切片（仅在安全条件下）**：将 `wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py` 中直接手写的 `logging.getLogger(__name__)` 逐步接入 `common/logging_utils.py`（`MONEY_LOGGER_NAME` / `JsonLogFormatter` / 脱敏过滤）。**前提**：只替换 logger/上下文脱敏，不改外部日志采集契约且须补充脱敏单测（当前尚未排片，证据充分时可列低风险候选）。 | 跨服务全链路 `trace_id` / `request_id` / `store_slug` 强制上下文注入规范（若影响 Celery 任务头或日志解析管道）。<br>**决策 Owner**：后端与运维负责人。 |
| **9** | **认证与权限**<br>*(Auth & permissions)* | **Slice 4（`3e8f640e`）**：将 `admin/src/lib/auth.ts` 从 `any` 收紧为强类型会话模型，避免权限字段拼写错误静默传播至 37 个后台页面。 | **无剩余低风险安全切片**。鉴权兼容桥接与跨层权限下沉均会大面积牵动测试基座和领域边界。 | **D-07**：退役 `LEGACY_FORCE_AUTH_COMPAT`（涉及 758 个后端文件与 24 个生产/基类文件），并将 `console/permissions.py` 权限表下沉至 L0/L1 以解除 `orders->console` 反向依赖。<br>**决策 Owner**：安全/后端负责人 + 仓库 Owner。 |
| **10** | **命名与目录结构**<br>*(Naming & directory structure)* | **Slice 3（`3be85ff6`）**：建立 `fronted/shared/src/ui/` 单一规范位置；<br>**Slice 7（进行中）**：准备退役被替代的 `fronted/shared/src/addon-refund-decision.ts`；<br>**Slice 12（`ba8a2961`）**：保持 39/39 旧 settings 入口兼容的同时消除新克隆膨胀。 | 1. **Slice 7** 完成 `addon-refund-decision.ts` 退役。<br>2. **Slice 11**（按 Tab 拆 `admin` 超大页面同目录子组件，不改路由）。 | **保留不动（第 20 轮已拍板）**：`common/` 内惰性逆向依赖、`common/` 根目录既有测试文件与 `admin/boss/provider` 三端不对称目录格局不作无 Deletion Test 支撑的强行搬迁。<br>**决策 Owner**：仓库 Owner。 |
| **11** | **共享基础设施**<br>*(Shared infrastructure)* | **Slice 2（`3d5d0018`）**：`fronted/shared` 纳入 TS + ESLint 基线；<br>**Slice 3 / 4+5(FE) / 5(BE)+6**：打通 `@xa/shared` UI、`@xa/money` 常量、`wallet.money`、`common.canonical_json` 四处权威共享设施并配守卫。 | **Slice 7** 收口后，`fronted/shared` 的加购退款范围计算也将成为唯一共享权威模块；后端 `scripts/check_backend_layering.py`（127/127）已可作为长效监测工具。 | **D-04**（`common/money_kernel/`）与 **D-08**（仓库根 `pnpm@9` vs `fronted/` `npm` 双包管理器统一）。<br>**决策 Owner**：前端/工具链负责人 + 仓库 Owner。 |
| **12** | **测试与构建工具链**<br>*(Test / build toolchain)* | **Slice 1（`81a171cf`）**：CI `backend` job 阻断运行 `config.test_architecture_baseline`；<br>**Slice 2 / 3 / 4+5(FE)**：`shared` 全量 typecheck/lint 覆盖，ESLint 基线一路从 `704 → 702 → 692`（Slice 7 初版已压至 `662`）；<br>**Slice 12（`ba8a2961`）**：收敛 39 个碎片化测试 settings 链。 | **Slice 10**：清零 `boss` + `provider` 存量 `no-floating-promises` 后，可在前端局部将对应终端该规则升格为 `error` 防回退（排在 Slice 7 QA 之后）。 | **D-06**：修复 `.github/workflows/ci.yml` 中 `Migration chain`（缺 `ClubOperationConfig pk=1` 种子）与 `backend-mysql`（`store_b` 线程局部连接缺陷）两条 `continue-on-error: true` 门禁，并分批清偿 `scripts/known-failing-tests.txt` 的 1,053 条已知失败基线。<br>**决策 Owner**：CI/测试负责人 + 仓库 Owner。 |

---

## 2. 剩余可逆安全切片收敛顺序（基于实证）

在遵守「零数据库迁移、零业务规则改写、每片配独立 QA 与守卫」约束下，后续推进顺序收敛如下：

1. **正在进行 — Slice 7（`xa-52-slice7-addon-refund`，`ctx_02fdca3d36e6`）**：完成 `addon-refund-decision.test.ts` 向 `addon-refund-scope.ts` 迁移、退役 `fronted/shared/src/addon-refund-decision.ts`，随后送审独立 QA。
2. **下一个排队 — Slice 10（前端谱系）**：待更新后的 Slice 7 独立 QA PASS 后，先将 `boss`（23 条）与 `provider`（34 条）的 `no-floating-promises` 清零并收紧 `fronted/eslint-baseline.json`；`admin`（237 条）可后续按页拆批，或随 Slice 11 按页拆分一并清理。
3. **可选后续安全切片（非本轮阻断项）**：
   - **Slice 9**（前端订单状态枚举与判别联合类型统一，中风险，需严核文案断言）；
   - **Slice 11**（`admin` 超大页面按 Tab 拆子组件，不改路由）；
   - **`common/logging_utils.py` 渐进接入**（仅在确认不改变日志采集格式且配脱敏测试后立项）。
4. **明确不越界**：`D-01`..`D-09` 涉及迁移、核心资金重构、大量测试 mock 改造或跨团队契约调整，一律等待相应 Owner 裁定，不在本轮治理切片内夹带实施。

---

## 3. 一次性隔离合流验证方案（Disposable Isolated Combined-Validation Procedure）

由于后端谱系（末端 `ba8a2961`）与前端谱系（`Slice 4+5(FE) @ 3e8f640e`，及后续已完成 QA 的前端末端 `<frontend_tip>`）**自 `4265b51d` 起分叉推进，从未在同一个工作树上联合验证**，在 Owner 审批正式合流之前，必须通过**一次性临时导出目录**完成联合验证，全程**不触碰仓库分支、不改写任何 Git 引用（ref）、不执行 `git merge` / `git push`**。

### 3.1 严格前置条件

1. **后端基准锁定**：使用已通过全部独立 QA 的后端末端 `ba8a29614955d26df20bc22c5bef58f0df29b9e1`（`ba8a2961`）。
2. **前端末端条件**：`<frontend_tip>` 必须为**已完成独立 QA 且结果为 PASS** 的提交（例如当前已验的 `3e8f640ef642261f2564e2b57c1cec94a96297a4`，或后续完成独立 QA 的 `Slice 7` / `Slice 10` 提交）。
3. **证据分离原则**：**独立分支 QA 证据**（仅证明单谱系局部成立）与**合流预演验证证据**（证明双谱系叠加无冲突且全仓门禁通过）必须分节独立记录，禁止混写或互相替代。

### 3.2 操作步骤（零仓库引用变更）

```sh
# 0. 在只读源仓库确认双端 SHA 与公共分叉点 4265b51d
git rev-parse --verify ba8a29614955d26df20bc22c5bef58f0df29b9e1
git rev-parse --verify <frontend_tip>

# 1. 创建一次性隔离临时目录（不创建任何 git worktree 或 branch ref）
TMP_COMBINED="$(mktemp -d /tmp/xa-52-combined-qa.XXXXXX)"

# 2. 导出后端末端 ba8a2961 到临时目录
git archive ba8a29614955d26df20bc22c5bef58f0df29b9e1 | tar -x -C "$TMP_COMBINED"

# 3. 以公共基线 4265b51d 为起点生成前端谱系补丁并应用到临时导出目录
#    先 --check 确认零路径重叠/零冲突，再正式 apply（不修改任何 git ref）
git diff 4265b51d0071344ae4feedaca34358d5f1d9bbe..<frontend_tip> > "$TMP_COMBINED/.frontend-lineage.patch"
(
  cd "$TMP_COMBINED" &&
  git apply --check .frontend-lineage.patch &&
  git apply .frontend-lineage.patch &&
  rm -f .frontend-lineage.patch
)
```

> **依赖挂载提示**：`git archive` 导出的目录不含 `node_modules` 或虚拟环境，也不含 `.git`。若前端构建/测试脚本或工具链需要依赖目录，应在 `$TMP_COMBINED` 内按隔离方式安装或只读链接依赖（严禁回写源工作树与 `git` 引用）。

### 3.3 联合验证清单（全部在 `$TMP_COMBINED` 内执行）

| 验证维度 | 执行检查项（在 `$TMP_COMBINED` 根目录） | 合格标准 |
| --- | --- | --- |
| **补丁洁净度** | `git apply --check` 无冲突；确认后端变更域（`.github/workflows/ci.yml`、`services/backend/**`、`scripts/check_canonical_digests.py`）与前端变更域（`fronted/**`）无交叉覆盖 | 0 冲突、0 漏片 |
| **后端静态与守卫** | `python3 scripts/check_canonical_digests.py`、`python3 scripts/check_backend_layering.py`、`ruff check`、双端 `makemigrations --check --dry-run` | 0 违例、0 新增迁移 |
| **后端基线与治理套** | `python manage.py test config.test_architecture_baseline --settings=config.test_settings --noinput`，以及 Slice 5(BE)+6、Slice 8、Slice 12 定向测试集合 | 100% PASS（记录实际耗时） |
| **前端类型、Lint 与守卫** | `shared`/`admin`/`boss`/`provider` 4/4 `typecheck`、全端 `eslint-baseline` 校验（不高于 `<frontend_tip>` 基线）、`ui-dedup` 与单实例守卫 | 4/4 typecheck、0 基线回退 |
| **前端全量单测与构建** | 前端全量单元测试（539+ 项）+ 三端构建 + 构建产物 Tailwind 工具类完整度检查 + 契约测试（`scripts/fronted-*-contracts.test.mjs`） | 全量 PASS、3/3 build 完整 |
| **补充真实环境（按环境可用性标注）** | 若本次同时验证边界补课：MySQL 行锁与并发（`TestMySQL` / `TestMulti`）、Redis/容器套件、Node 22 CI、真实浏览器冒烟 | 实测通过；未执行项须明确标注 `Unverified` |

### 3.4 清理与留证收尾

```sh
# 4. 收集完日志与结果摘要后，立即删除一次性导出目录
rm -rf "$TMP_COMBINED"

# 5. 核对源仓库未产生任何分支、标签或工作树变更
git status --short --branch
git branch --list 'xa-52-*' 'Ryuchen/xa-52-*'
```

- **记录规则**：合流预演结果应单独记录在案，写明 `Backend Tip = ba8a2961...`、`Frontend Tip = <frontend_tip>`、补丁应用方式、各命令真实输出与仍未验证边界；禁止把独立分支 QA 数据直接混充为合流结果。
- **放行权限**：一次性隔离合流验证通过仅满足技术前置条件；**真实合并分支、推送远端、创建 PR 与部署仍须 Owner 单独批准**。
