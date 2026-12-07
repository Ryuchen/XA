# 架构治理：地图、偏离清单与执行记录

状态：**进行中**。本目录记录 XA 代码库的系统性架构治理：现状地图、偏离清单、每轮改动与验收证据。
业务规则仍以 [PRD](../../../prd/README.md) 与用户最新决定为准；进度口径仍以 [16-开发进度](../../16-开发进度.md) 为准。本目录只谈工程结构，不重定义业务。

## 1. 治理目标

按「假如第一天重写，但已知全部真实需求」的标准，逐步把代码库收敛到：

1. **Single Source of Truth**：每种业务规则、数据定义、配置只有一处权威来源。
2. **Canonical Implementation**：同一语义只有一种标准实现，不留平行实现。
3. **Deep Modules**：复杂性封装在内部，对外接口少而稳定。
4. **High Cohesion, Low Coupling**：模块职责清楚，依赖方向固定。
5. **Locality of Change**：改一个业务概念只动一个地方。
6. **Deletion over Accumulation**：新标准落地后迁移调用方并删除旧实现。
7. **Enforceable Architecture**：已确立的规范用脚本、基线、CI 守住。

每个抽象用 Deletion Test 检验：删掉这一层，复杂性会消失，还是会扩散到调用方？

**明确不做**：为统一而合并语义不同的概念；无价值的目录搬迁；为减少行数牺牲可读性；长期新旧并存。

## 2. 技术栈与运行形态

| 层 | 技术 | 位置 |
| --- | --- | --- |
| 后端 | Python 3.13、Django 6.0、DRF 3.15、Channels 4、Celery 5、PyMySQL | `services/backend/` |
| 前端 | React + TypeScript，三端（admin / boss / provider）+ 共享 `fronted/shared` | `fronted/` |
| 数据 | 每店一个独立 MySQL 业务库；平台控制库另立；Redis 负责缓存与队列 | `services/backend/config/` |
| 实时 | Django Channels + Daphne（`config/asgi.py`） | 同上 |
| 工具链 | pnpm 9（根）、npm（fronted）、ruff（后端）、Docker Compose（`deploy/dev.sh`） | 仓库根 |

规模基线（2026-12-07）：后端 2290 个 `.py`（不含 migrations）510312 行；前端 363 个 `ts/tsx` 99320 行；`docs/` 590 篇 Markdown。

## 3. 分层意图（目标态）

| 层 | 职责 | 当前成员 |
| --- | --- | --- |
| L0 基础 | 无业务依赖的工具、日志、健康检查、限流 | `identifiers`、`common` 的一部分 |
| L1 身份与租户 | 谁是谁、属于哪家店、有什么权限 | `stores`、`club_accounts`、`users` |
| L2 领域 | 业务规则与资金规则 | `orders`、`wallet`、`engagement`、`coupons`、`promotions`、`audition`、`chat`、`site_messages`、`announcements`、`banners`、`support`、`media`、`integrations` |
| L3 接口面 | 只做 HTTP 编解码与权限编排，不承载业务判定 | `console` |

依赖方向应从高到低。**现状远未达到**：见第 4 节。

## 4. 当前架构偏离清单

按「影响面 × 可安全改动程度」排序。每项都有量化基线，收口后基线随之下降。

### 4.1 跨 app 依赖无方向（最严重）

实测（已排除测试文件）：

| 指标 | 数值 |
| --- | --- |
| app 数 | 18 |
| 顶层跨 app import | 2348 |
| 函数体内（延迟）跨 app import | 4662 |
| 合计 | 7010 |

18 个 app 之间几乎两两互相引用。典型双向依赖：`orders ↔ wallet`（顶层 752 / 136，延迟 988 / 435）、`orders ↔ stores`（633 / 80）、`console ↔ orders`（297 / 138）、`engagement ↔ orders`（241 / 156）。

延迟 import 有 4662 处，是绕开循环依赖的补救手段。`console/views.py` 一个文件里就有 422 处函数体内 import，说明它把各领域逻辑直接摊在自己身上。

**守卫**：`scripts/check_backend_layering.py` 已建立基线（`scripts/backend-layering-baseline.json`），CI 拦新增依赖边。

### 4.2 基础层混入了上层职责

`common/` 名义是基础层，实际内容混杂：

- `common/media.py` 顶层 import `stores.context`、`stores.hosts`
- `common/private_media.py` 顶层 import `club_accounts`（4 个模块）、`console.permissions`、`stores`（3 个模块）
- `common/` 里还有 5 个 `test_*.py` 测试文件，位置与 `*/tests/` 约定不一致

即 `common` 不是 L0，而是「共享 + 鉴权 + 媒体」的混合体。

### 4.3 视图层承担业务判定

| 文件 | 行数 | 类 / 方法 |
| --- | --- | --- |
| `console/views.py` | 7218 | 38 个类，`OrderViewSet` 单类约 2700 行 / 27 个方法 |
| `console/serializers.py` | 2684 | — |
| `orders/views.py` | 3177 | — |
| `users/views.py` | 2039 | — |
| `wallet/views.py` | 1452 | — |

`console/OrderViewSet` 的 2700 行里同时有状态机、资金核对、转单、加购、售后等多条业务线，违反 Locality of Change。

### 4.4 摘要/指纹计算有 67 份平行实现

全后端共 78 个 `digest` / `fingerprint` 定义，归一化后是 67 种不同写法，本质都是「canonical JSON 后取 sha256」。真实语义只有 3 类：

| 语义族 | 数量 | 差异 |
| --- | --- | --- |
| `sort_keys=True` + `ensure_ascii` 默认 | 43 | 无实质差异，`encode()` / `encode('utf-8')` / `encode('ascii')` 字节相同 |
| `sort_keys=True` + `ensure_ascii=False` | 19 | 含非 ASCII 时摘要不同，必须保留原样 |
| `sort_keys` 未指定 | 13 | 摘要值为列表时 sort_keys 无影响，等价于排序 |
| 其他（非 json.dumps 构造） | 3 | 需逐个确认 |

另有 `stores/provision_claim.py`、`stores/platform_initial_otp.py`、`users/checkin_receipts.py`、`wallet/receipts.py` 等 14 处未使用 `json.dumps`，机制不同，需单独看。

### 4.5 通知投递：39 个文件 + 30 余张同构表

`site_messages/` 有 39 个 `*_notice.py`，全部含 `deliver()`、39/39 用 `select_for_update`、39/39 用 `transaction.atomic`、39/39 建 `Message`、39/39 调 `notify_messages_after_commit`。骨架相同、provenance 校验不同。

`site_messages/models.py` 有 54 个模型，其中大量是结构相同的 `<事件>NoticeDelivery`：

```python
<source> = models.OneToOneField(<某条提交记录>, ...)
message = models.OneToOneField(Message, null=True, blank=True)
skipped_reason = models.CharField(max_length=100, blank=True, default='')
created_at = models.DateTimeField(auto_now_add=True)
```

每加一个通知事件就加一张表和一个文件，是累积式增长。

### 4.6 测试配置文件增殖

`config/` 下 33 个 `*_settings*.py`，多数只有几行：`from .<另一个>_settings import *` 加一两处覆盖，形成继承链（如 `isolated_control_fast_test_settings` → `isolated_control_test_settings` → …）。

`DJANGO_SETTINGS_MODULE` 取值被 20 余个 `config.*settings` 模块分散引用，新增一个测试场景就要新增一个文件。

### 4.7 三轨业务实现（暂不动）

`orders/` 约 400 个文件，分 `ordinary_*`（83 个 / 13936 行）、`points_*`（155 个 / 38425 行）、`precise_*`（20 个 / 7485 行）。同名后缀有 8 组（`post_refund_transfer`、`prestart_release`、`transfer_followup_*` 等）。

**初步判定不是重复实现**：抽样比对函数名重合 0–2 个，行数与逻辑差异大，对应普通店币、积分、精准折扣三种真实支付形态。合并会违反「不合并语义不同的概念」。**列为待确认项，不主动合并**。

## 5. 优化任务池

| 编号 | 任务 | 价值 | 风险 | 状态 |
| --- | --- | --- | --- | --- |
| A-01 | 建立跨 app 依赖基线与 CI 守卫 | 高 | 低 | 已完成 |
| A-02 | canonical 摘要/指纹收口到一处 | 高 | 中 | 待办 |
| A-03 | `common/` 拆分：真基础层 vs 鉴权媒体层 | 高 | 中 | 待办 |
| A-04 | `common/` 里的 5 个测试文件归位 | 中 | 低 | 待办 |
| A-05 | `console/views.py` 按领域拆分 | 高 | 低 | 待办 |
| A-06 | 通知投递骨架提取为深模块 | 高 | 高（需迁移） | 待办 |
| A-07 | 通知表按 kind 收敛 | 高 | 高（需迁移+复核） | 待确认 |
| A-08 | 测试配置改为场景注册表 | 中 | 中 | 待办 |
| A-09 | 消除 `console/views.py` 的 422 处延迟 import | 高 | 中 | 待办（依赖 A-05） |
| A-10 | 三轨 `orders` 是否合并 | 待评估 | 极高 | **待确认** |

## 6. 每轮执行约定

1. 先在隔离 worktree（`.tools/arch-governance`，分支 `arch/governance-<日期>`）做，一次一轮。
2. 一轮必须闭环：改调用方 → 删旧实现 → 跑定向验证 → 更新基线或加守卫 → 记录到本文档。
3. 只建新抽象不迁移调用方的改动，不算完成。
4. 涉及资金、权限、跨店、敏感材料、迁移的改动，按 [AGENTS.md](../../../../AGENTS.md) 安排独立复核。
5. 每轮单独 commit，说明行为变化、验证结果、未覆盖范围。

## 7. 执行记录

### 第 1 轮：跨 app 依赖基线（A-01）

- 新增 `scripts/check_backend_layering.py`：统计 app 间顶层/延迟 import，与基线比对。
- 生成 `scripts/backend-layering-baseline.json`：顶层 2348、延迟 4662。
- 语义：已有依赖边只许减少；新增依赖边或计数增长都会让 CI 失败。确实需要新增时，先在本文档记录理由再 `--update`。
- 验证：临时给 `announcements/models.py` 加一句 `from wallet import models`，脚本退出码 1 并指出具体文件；移除后回到通过。
- 未覆盖：只统计 app 级依赖，不检查模块级循环；`config/`、`scripts/` 不参与。