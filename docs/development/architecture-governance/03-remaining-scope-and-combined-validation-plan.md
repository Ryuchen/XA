# 12 域剩余范围审计与一次性隔离合流验证方案

> **审计基准与适用边界**
> - **后端谱系最终已验末端**：`ba8a29614955d26df20bc22c5bef58f0df29b9e1`（Slice 1 → Slice 8 → Slice 5(BE)+6 → Slice 12，独立 QA 均已 PASS；日志/脱敏审计 `xa-52-logging-audit @ ba8a2961` 确认 0 代码改动洁净结单）
> - **前端谱系最终已验末端**：`aa6548a48931aaf4731a552bb98bf8f50a2ab753`（Slice 2 → Slice 3 → Slice 4+5(FE) → Slice 7 `33f7f59b` QA PASS `msg_6941b929d6bb` → Slice 10(`boss`+`provider`) `aa6548a4` QA PASS `msg_fe3c394f1934` §A）
> - **一次性合流预演**：`ba8a2961` + `aa6548a4` 已通过零引用变更隔离合流验证（`msg_fe3c394f1934` §B），未修改任何分支或仓库引用
> - **前置台账**：[01-baseline-inventory-and-task-pool.md](01-baseline-inventory-and-task-pool.md) · [02-progress-and-lineage.md](02-progress-and-lineage.md) · [ADR 0001](adr/0001-governance-guardrails-and-dual-lineage.md)

---

## 1. 原 #52 十二个覆盖域逐域审计

下表逐一盘点原 XA #52 治理盘点覆盖的 **12 个工程域**，明确区分三件事：**① #52 已经通过切片与守卫锁住的部分**、**② 不触发库表迁移与业务改口前提下仍可考虑的可逆安全切片（按证据优先级排序）**、**③ 必须交由 Owner / 架构拍板而严禁擅自推进的延后项（`D-01`..`D-09`）**。

| 序号 | 覆盖域 | #52 已收敛内容与自动化守卫 | 剩余可逆安全切片（按证据排序） | 显式延后与需拍板项（含决策 Owner） |
| --- | --- | --- | --- | --- |
| **1** | **UI 与设计系统**<br>*(UI & design system)* | **Slice 3（`3be85ff6`）**：8 个三端 SHA-256 同构基础 UI 组件迁入 `fronted/shared/src/ui/`，删除 24 个副本、迁移 56 个调用方（实测 `-682 LOC`），在 `admin/src/index.css` 补 `@source ../../shared/src`，新增 `ui-dedup.test.ts` 4 项守卫，且三端构建 CSS 校验 121/121 Tailwind utilities 完整。<br>**Slice 7（`33f7f59b` · QA PASS `msg_6941b929d6bb`）**：收敛 `boss`/`provider` 双份 `AddonRefundProposals` 与 `addon-refund-scope.ts`（累计 `-566 LOC`，12/12 角色差分校验通过）。 | **Slice 11**（高价值活跃待办，留待后续排期批次）：按 Tab 拆解 `admin` 超级页面（`Catalog.tsx` 4,706L、`Operations.tsx` 3,924L、`People.tsx` 3,008L、`Support.tsx` 2,021L）及 `provider/Orders.tsx`（2,692L），不改路由与对外契约，降低合并冲突。 | **D-08**：`boss` 与 `provider` 间其余 14 个同构但与 `admin` 桌面密度不同的 UI 组件是否收口共享。<br>**决策 Owner**：前端团队负责人 + 产品负责人（确认 C 端两终端外观是否长期同源）。 |
| **2** | **领域模型**<br>*(Domain models)* | **Slice 8（`50747124`）**：在**零迁移**前提下提取 `site_messages/delivery.py` 深模块，清理 39 个 `*_notice.py` 重复投递骨架并加 AST 守卫。<br>**Slice 5(BE)（`d79dd841`）**：将 `orders/refund_math.py` 与 `orders/points_redemption_math.py` 的 `COIN_UNIT` 收敛至 `wallet.money.LEGACY_COIN_UNITS`。 | **无剩余低风险安全切片**。剩余领域重复均紧贴核心资金口径、三轨契约或大规模表合并，无法在不做迁移或长篇特性测试前提下安全合并。 | **D-02**：合并 `site_messages/models.py` 51 张同构表；<br>**D-04**：抽取 `common/money_kernel/` 并解除 `orders↔wallet`（923+275 边）双向耦合；<br>**D-09**：`orders/` 三轨实现（83/155/20 文件）与零调用契约函数（已拍板冻结保留）。<br>**决策 Owner**：仓库 Owner + 后端负责人（D-04 资金口径需产品复核）。 |
| **3** | **API 契约**<br>*(API contracts)* | **Slice 4+5(FE)（`3e8f640e`）**：将 `LEGACY_AMOUNT_LIMIT` 收敛到 `@xa/money`（8 项边界校验），收紧 `admin/src/api/request.ts` 类型，并把 `boss`（4→1）与 `provider`（3→1）多点 `createApiClient` 统一为单实例+单测守卫。<br>**Slice 1（`81a171cf`）**：将既有响应外壳与错误体守卫纳入 CI 阻断。 | **无剩余低风险安全切片**。核心主流程 v2 契约已锁定，其余如 `/api/v1/` 前缀迁移或旧包装替换均属破坏性契约变更。 | **D-08**：全端是否及何时统一切换 `/api/v1/` 前缀。<br>**保留项（ADR 0002 / 第 4 轮）**：`common/health.py`、`wallet/wechat_recharge_views.py` 特殊协议体保留不改。<br>**决策 Owner**：前后端负责人 + 仓库 Owner。 |
| **4** | **状态与数据流**<br>*(State & data flow)* | **Slice 4（`3e8f640e`）**：切断 `admin/src/lib/auth.ts`（扩散至 37 调用方）与 `format.ts` 的 `any` 传染源，ESLint `admin` `no-explicit-any` 从 128 降至 118。<br>**Slice 7（`33f7f59b` · QA PASS）**：将 12 条 `addon-refund-decision.test.ts` 测试迁至 `addon-refund-scope.ts` 并退役 `addon-refund-decision.ts`（附删除守卫，543/543 单测）。<br>**Slice 10（`aa6548a4` · QA PASS）**：清零 `boss`（23→0）与 `provider`（4→0）`no-floating-promises`，ESLint 基线收紧至 635。 | 1. **Slice 10（`admin` 余量）**（留待后续排期）：按页分批清理 `admin` 存量 `no-floating-promises`（237 条）。<br>2. **Slice 9**（中风险活跃待办，留待后续排期）：统一 5 处前端订单状态映射至 `order-lifecycle.ts` 判别联合类型，须逐条核对 `"待接单"` vs `"待处理"` 与 `AGENTS.md` 「待开始」的既有测试断言。 | **D-01**：拆分 `orders/views.py`（3,878L / 28 类，受 52 处 `patch('orders.views.<name>')` 跨 28 测试文件制约）；<br>前端三层在途资金/本地存储键（113 处 `localStorage`/`sessionStorage`）与未收口主题键若涉及跨版本用户态，需按端核对后治理。<br>**决策 Owner**：仓库 Owner + 后端/前端负责人。 |
| **5** | **数据访问与缓存**<br>*(Data access & caching)* | **Slice 5(BE)+6（`d79dd841`）**：40 处分步 `json.dumps` 指纹/HMAC（28 模块）迁移至 `common.canonical_json`，`check_canonical_digests.py` 升级 AST 守卫与 6 处棘轮并附字节等价测试；<br>**Slice 8（`50747124`）**：统一 `site_messages` 事务锁与提交后推送入口。 | **无剩余零迁移安全切片**。数据库路由、控制库故障降级快照与行锁并发均强依赖真实 MySQL/Redis 环境。 | **D-03**：打通 `stores/context.py` 无上下文 fail-fast（移除静默回落 `'default'`）与生产常开 `ISOLATED_CONTROL_PLANE`；<br>**未验证边界补课**：Slice 8 在 MySQL 实库下的行锁与并发投递回归（`TestMySQL`）。<br>**决策 Owner**：后端架构负责人 + 仓库 Owner。 |
| **6** | **配置**<br>*(Config)* | **Slice 12（`ba8a2961`）**：收敛碎片化 `*settings*.py` 继承链，保留 39/39 旧模块导入等价（38/39 零有效配置差异，仅 `fronted_acceptance_settings` 因随机 `mkdtemp MEDIA_ROOT` 预期不同），且 `msg_6f731fcc4e06` 复核 37 模块 74 对成对配置 0 导入失败、100% 保留值与 `CELERY_BEAT_SCHEDULE` 等价（`PRODUCTION_SCHEDULE` 全仓 0 外部调用方），并新增守卫禁止新增 5 行以内克隆文件。 | **无剩余安全切片**。其余配置复杂度主要来自运行期功能开关与 License 权益裁决耦合。 | **D-05**：治理 `config/settings.py` 中 143 处 `env_bool()`（含 47 个 `*RECOVERY*` 开关），建立 `stores/entitlements` 统一权益裁决与三层开关体系。<br>**决策 Owner**：产品/架构负责人 + 仓库 Owner（对应 R3 / M5）。 |
| **7** | **错误与重试**<br>*(Errors & retries)* | **Slice 1（`81a171cf`）**：将既有旧错误体/布尔判定防回退基线测试转为 CI 快速阻断步。<br>**Slice 8（`50747124`）**：集中收口 39 个站内通知的投递异常与提交后重推封装。<br>**Slice 10（`aa6548a4` · QA PASS）**：已清零 `boss`（23→0）与 `provider`（4→0）未捕获 Promise（0 `eslint-disable`）。 | **Slice 10（`admin` 后续批次）**：按页分批显式化 `admin` 余量 `no-floating-promises`。 | **D-02**：收口 `CELERY_BEAT_SCHEDULE` 中 27 条 `site_messages.tasks.recover_*` 定时恢复扫描为统一 outbox 调度。<br>**决策 Owner**：后端负责人 + 运维/仓库 Owner。 |
| **8** | **日志与可观测性**<br>*(Logging & observability)* | **Slice 8（`50747124`）**：`site_messages/delivery.py` 已在统一深模块内收敛了 39 个通知路径的投递日志与脱敏异常处理。<br>**只读专项审计（`xa-52-logging-audit @ ba8a2961` · `dispatch:ctx_c49cacea9bbd` · 0 代码改动）**：全面核查 `common/logging_utils.py`、`config/settings.py` `LOGGING`、`wallet/income.py`、`site_messages/tasks.py`、`stores/tasks.py` 及全部 `assertLogs` / 采集器契约。实证表明：全局 `PlainLogFormatter` 与 `JsonLogFormatter` 已自动执行 `redact_sensitive_urls` 脱敏，而涉事点发出的是非资金 `WARNING`/`ERROR` 诊断日志，其模块 `__name__` logger 受 `assertLogs` 测试与采集器 schema 契约严格锁定。 | **无安全等价收敛切片（审计零改动关闭）**。在未定义新的非资金结构化日志契约并迁移对应 `assertLogs` 测试之前，直接替换 logger 名称或格式会破坏测试与采集器契约，因此不再强行拆片，后端谱系洁净封板于 `ba8a2961`。 | 定义新的非资金结构化日志契约（含 `assertLogs` 测试体系同步迁移与 `trace_id`/`request_id`/`store_slug` 规范）。<br>**决策 Owner**：后端与运维负责人。 |
| **9** | **认证与权限**<br>*(Auth & permissions)* | **Slice 4（`3e8f640e`）**：将 `admin/src/lib/auth.ts` 从 `any` 收紧为强类型会话模型，避免权限字段拼写错误静默传播至 37 个后台页面。 | **无剩余低风险安全切片**。鉴权兼容桥接与跨层权限下沉均会大面积牵动测试基座和领域边界。 | **D-07**：退役 `LEGACY_FORCE_AUTH_COMPAT`（涉及 758 个后端文件与 24 个生产/基类文件），并将 `console/permissions.py` 权限表下沉至 L0/L1 以解除 `orders->console` 反向依赖。<br>**决策 Owner**：安全/后端负责人 + 仓库 Owner。 |
| **10** | **命名与目录结构**<br>*(Naming & directory structure)* | **Slice 3（`3be85ff6`）**：建立 `fronted/shared/src/ui/` 单一规范位置；<br>**Slice 7（`33f7f59b` · QA PASS）**：正式退役被替代的 `fronted/shared/src/addon-refund-decision.ts` 并附删除守卫；<br>**Slice 12（`ba8a2961`）**：保持 39/39 旧 settings 入口兼容的同时消除新克隆膨胀。 | **Slice 11**（活跃待办，按 Tab 拆 `admin` 超大页面同目录子组件，不改路由）。 | **保留不动（第 20 轮已拍板）**：`common/` 内惰性逆向依赖、`common/` 根目录既有测试文件与 `admin/boss/provider` 三端不对称目录格局不作无 Deletion Test 支撑的强行搬迁。<br>**决策 Owner**：仓库 Owner。 |
| **11** | **共享基础设施**<br>*(Shared infrastructure)* | **Slice 2（`3d5d0018`）**：`fronted/shared` 纳入 TS + ESLint 基线；<br>**Slice 3 / 4+5(FE) / 5(BE)+6 / 7（`33f7f59b`）**：打通 `@xa/shared` UI、`@xa/money` 常量、`wallet.money`、`common.canonical_json` 与唯一权威 `addon-refund-scope.ts` 共享设施并配守卫。 | 本轮高价值低风险共享基础设施已收敛；后端 `scripts/check_backend_layering.py`（127/127）持续监测。 | **D-04**（`common/money_kernel/`）与 **D-08**（仓库根 `pnpm@9` vs `fronted/` `npm` 双包管理器统一）。<br>**决策 Owner**：前端/工具链负责人 + 仓库 Owner。 |
| **12** | **测试与构建工具链**<br>*(Test / build toolchain)* | **Slice 1（`81a171cf`）**：CI `backend` job 阻断运行 `config.test_architecture_baseline`；<br>**Slice 2 / 3 / 4+5(FE) / 7 / 10(`boss`+`provider`)**：`shared` 全量 typecheck/lint 覆盖，ESLint 基线一路从 **704 → 702 → 692 → 662 → 635**；<br>**Slice 12（`ba8a2961`）**：收敛 39 个碎片化测试 settings 链。 | **Slice 10（`admin` 后续批次）**及按终端局部收紧规则至 `error`（供后续排期）。 | **D-06**：修复 `.github/workflows/ci.yml` 中 `Migration chain`（缺 `ClubOperationConfig pk=1` 种子）与 `backend-mysql`（`store_b` 线程局部连接缺陷）两条 `continue-on-error: true` 门禁，并分批清偿 `scripts/known-failing-tests.txt` 的 1,053 条已知失败基线。<br>**决策 Owner**：CI/测试负责人 + 仓库 Owner。 |

---

## 2. 本轮（#52）收官收敛总结与后续排期队列

在遵守「零数据库迁移、零业务规则改写、每片配独立 QA 与守卫」约束下，本轮本地 `#52` 治理周期已全面收敛：

1. **本轮已收敛并完成独立 QA / 审计结单的切片**：
   - **后端谱系（`ba8a2961`）**：**Slice 1**（`81a171cf`）、**Slice 8**（`50747124`）、**Slice 5(BE)+6**（`d79dd841`）、**Slice 12**（`ba8a2961`）全部 `Done+QA`，且 `xa-52-logging-audit`（`ctx_c49cacea9bbd`）零代码改动结单。
   - **前端谱系（`aa6548a4`）**：**Slice 2**（`3d5d0018`）、**Slice 3**（`3be85ff6`）、**Slice 4+5(FE)**（`3e8f640e`）、**Slice 7**（`33f7f59b` · `msg_6941b929d6bb`）、**Slice 10（`boss`+`provider`）**（`aa6548a4` · `msg_fe3c394f1934` §A）全部 `Done+QA`。
   - **双谱系兼容性**：`ba8a2961` 与 `aa6548a4` 已通过一次性零引用变更合流预演 PASS（见第 4 节）。
2. **保留在活跃待办队列（供后续排期批次推进）**：
   - **Slice 9**（前端订单状态枚举与判别联合类型统一，中风险，需严核文案断言）；
   - **Slice 11**（`admin` 超大页面按 Tab 拆子组件，不改路由，高认知减负价值），以及 **Slice 10（`admin` 余量 237 条 `no-floating-promises`）**。
3. **显式延后至 Owner 拍板（不越界）**：`D-01`..`D-09`（各含明确决策 Owner）及「新非资金结构化日志契约 + `assertLogs` 迁移」均留待对应 Owner 裁定，不在本轮治理切片内夹带实施。

---

## 3. 一次性隔离合流验证方案（Disposable Isolated Combined-Validation Procedure）

由于后端谱系（末端 `ba8a29614955d26df20bc22c5bef58f0df29b9e1`）与前端谱系（`Slice 4+5(FE) @ 3e8f640e`，或待独立 QA 结单后的 `Slice 7 @ 33f7f59b` / `Slice 10` 等已验末端 `$FRONTEND_TIP`）**自 `4265b51d70071344ae4feedaca34358d5f1d9bbe` 起分叉推进，从未在同一个工作树上联合验证**，在 Owner 审批正式合流之前，必须通过**一次性临时导出目录**完成联合验证，全程**不触碰仓库分支、不改写任何 Git 引用（ref）、不执行 `git merge` / `git push`**。

### 3.1 严格前置条件

1. **公共基线与后端末端锁定**：`BASE_SHA=4265b51d70071344ae4feedaca34358d5f1d9bbe`，`BACKEND_TIP=ba8a29614955d26df20bc22c5bef58f0df29b9e1`。
2. **前端末端显式校验**：`FRONTEND_TIP` 必须显式传入并校验为**已完成独立 QA 且结果为 PASS** 的完整提交（如 `3e8f640ef642261f2564e2b57c1cec94a96297a4`，或 QA PASS 后的 `33f7f59bda7f6169ea58106a7485c0c367c8b8c2` / Slice 10 末端）。
3. **证据分离原则**：**独立分支 QA 证据**（仅证明单谱系局部成立）与**合流预演验证证据**（证明双谱系叠加无冲突且全仓门禁通过）必须分节独立记录，禁止混写或互相替代。

### 3.2 操作步骤（含路径互斥预检，零仓库引用变更）

```sh
# 0. 在只读源仓库锁定公共基线、后端末端与待验前端末端（显式校验，禁止未赋值运行）
BASE_SHA="4265b51d70071344ae4feedaca34358d5f1d9bbe"
BACKEND_TIP="ba8a29614955d26df20bc22c5bef58f0df29b9e1"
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

### 3.3 联合验证清单（全部在 `$TMP_COMBINED` 内执行）

| 验证维度 | 执行检查项（在 `$TMP_COMBINED` 根目录） | 合格标准 |
| --- | --- | --- |
| **路径互斥与补丁洁净度** | `comm -12` 比对 `BASE_SHA..BACKEND_TIP` 与 `BASE_SHA..FRONTEND_TIP` 改动路径集为空，再执行 `git apply --check`；核对后端域（`.github/workflows/ci.yml`、`services/backend/**`、`scripts/check_canonical_digests.py`）与前端域（`fronted/**`、`packages/money/**`）严格互斥 | `comm -12` 为空、0 冲突、0 漏片 |
| **后端静态与守卫** | `python3 scripts/check_canonical_digests.py`、`python3 scripts/check_backend_layering.py`、`ruff check`、双端 `makemigrations --check --dry-run` | 0 违例、0 新增迁移 |
| **后端基线与治理套** | `python manage.py test config.test_architecture_baseline --settings=config.test_settings --noinput`，以及 Slice 5(BE)+6、Slice 8、Slice 12 定向测试集合 | 100% PASS（记录实际耗时） |
| **前端类型、Lint 与守卫** | `shared`/`admin`/`boss`/`provider` 4/4 `typecheck`、全端 `eslint-baseline` 校验（不高于 `$FRONTEND_TIP` 基线）、`ui-dedup`、`@xa/money`（`packages/money/**`）边界校验与单实例守卫 | 4/4 typecheck、0 基线回退 |
| **前端全量单测与构建** | 前端全量单元测试（543+ 项）+ 三端构建 + 构建产物 Tailwind 工具类完整度检查 + 契约测试（`scripts/fronted-*-contracts.test.mjs`） | 全量 PASS、3/3 build 完整 |
| **补充真实环境（按环境可用性标注）** | 若本次同时验证边界补课：MySQL 行锁与并发（`TestMySQL` / `TestMulti`）、Redis/容器套件、Node 22 CI、真实浏览器冒烟 | 实测通过；未执行项须明确标注 `Unverified` |

### 3.4 清理与留证收尾

```sh
# 4. 收集完日志与结果摘要后，立即删除一次性导出目录
rm -rf "$TMP_COMBINED"

# 5. 核对源仓库未产生任何分支、标签或工作树变更
git status --short --branch
git branch --list 'xa-52-*' 'Ryuchen/xa-52-*'
```

- **记录规则**：合流预演结果应单独记录在案，写明 `Backend Tip = ba8a29614955d26df20bc22c5bef58f0df29b9e1`、`Frontend Tip = $FRONTEND_TIP`、`comm -12` 校验输出、补丁应用方式、各命令真实输出与仍未验证边界；禁止把独立分支 QA 数据直接混充为合流结果。
- **放行权限**：一次性隔离合流验证通过仅满足技术前置条件；**真实合并分支、推送远端、创建 PR 与部署仍须 Owner 单独批准**。

---

## 4. 已执行的一次性零引用变更合流预演结果（独立于单分支 QA）

> [!IMPORTANT]
> 本节为实际执行第 3 节规程后取得的**合流预演实证**（`msg_fe3c394f1934` Section B · `/tmp/xa-52-combined-evidence.ZLLJXw`），与单分支独立 QA **严格分列**；预演结束后已删除临时导出目录，零仓库引用被更改。

- **输入锚点**：
  - `BASE_SHA`：`4265b51d70071344ae4feedaca34358d5f1d9bbe`
  - `BACKEND_TIP`：`ba8a29614955d26df20bc22c5bef58f0df29b9e1`
  - `FRONTEND_TIP`：`aa6548a48931aaf4731a552bb98bf8f50a2ab753`
- **不相交路径集与快照一致性**：
  - `comm -12` 返回 **0 个重叠路径**（后端变更 `101` 个路径名、前端变更 `131` 个路径名，重命名两侧均无重叠）；
  - 导出合并后共 **5,044/5,044** 个受控 blob 与文件权限模式与两源分支完全一致。
- **全项联合校验结果（全部 PASS，exit 0）**：
  - **后端**：规范摘要守卫 `0` 违例（保留 6 处例外）、模块分层守卫 `127/127`、Ruff `0` 告警、双端 `makemigrations` 试跑 `0` 变更、定向后端治理单测 `115/115` 在 **16.246s** 内通过。
  - **前端**：`4/4` typecheck、`635/635` ESLint、`543/543` 前端单元测试、`3/3` 生产构建且三端构建产物 CSS 均包含全部 `121/121` 共享 UI Tailwind 选择器；**33 项**依赖实库夹具的 `scripts/fronted-*-contracts.test.mjs` 因未设置 live fixtures 而跳过。
- **零污染与清理复核**：
  - 临时导出目录已彻底删除；执行前后核对全部 **48 个 Git 引用**、**16 个 worktree 注册项**及干净源工作树均无任何变化。
- **显式保留的未验证边界**：
  - MySQL / Redis / 容器套件与 MySQL 行级锁并发投递；
  - 33 项依赖实时夹具的前端契约测试；
  - 真实浏览器运行与交互验证；
  - 远端 GitHub Actions runner 与 Node 22 CI 环境；
  - Owner 合流、推送与发布审批门禁。
