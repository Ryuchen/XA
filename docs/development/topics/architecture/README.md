# 架构治理：地图、偏离清单与执行记录

本目录保存早期架构地图和当时的测量值。后续提交及组合验证见[架构治理索引](../../architecture-governance/README.md)。按目标版本重测后再安排剩余工作。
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
- `common/private_media.py` 顶层 import `club_accounts`（4 个模块）、`stores`（2 个模块 infra）
  ——第 10 轮后不再模块级 import 其他业务 app；读取判定改由 app 登记（见第 10 轮记录）
- `common/` 里还有 5 个 `test_*.py` 测试文件，位置与 `*/tests/` 约定不一致

即 `common` 不是 L0，而是「共享 + 鉴权 + 媒体」的混合体。

### 4.3 视图层承担业务判定

| 文件 | 行数 | 类 / 方法 |
| --- | --- | --- |
| `console/views.py` | 55 | 0 个类：只做 re-export（第 12 轮改成门面） |
| `console/views_orders.py` | 2804 | `OrderViewSet` |
| `console/views_wallet.py` | 1497 | 8 个类（钱包、报单、流水、提现） |
| `console/views_people.py` | 1168 | 8 个类（账号、陪玩、封禁、评价、角色、审计） |
| `console/views_engagement.py` | 707 | 4 个类（试音、消息、会话） |
| `console/views_growth.py` | 456 | 8 个类（券、公告、横幅、成就、签到） |
| `console/views_catalog.py` | 296 | 7 个类（服务项目与配置字典） |
| `console/views_dashboard.py` | 279 | 2 个类（首页汇总） |
| `console/serializers.py` | 66 | 0 个类：只做 re-export（第 13 轮改成门面） |
| `orders/views.py` | 3177 | — |
| `users/views.py` | 2039 | — |
| `wallet/views.py` | 1452 | — |

`console/OrderViewSet` 的 2700 行里同时有状态机、资金核对、转单、加购、售后等多条业务线，违反 Locality of Change。
第 11-12 轮按领域切到 7 个 `console/views_*.py`，`console/views.py` 只剩 55 行 re-export，守卫保证不再长回来。

### 4.4 摘要/指纹计算曾有 67 份平行实现（A-02 已收口）

**收口前**：全后端 78 个 `digest` / `fingerprint` 定义，归一化后 67 种写法，106 处直接手写 `hashlib.sha256(json.dumps(...))`，跨 100 个文件。

**收口后**：结构化摘要只有一处实现 `services/backend/common/canonical_json.py`，对外两个入口：

| 入口 | 用途 |
| --- | --- |
| `canonical_json(payload, ...)` | 返回规范 JSON 文本（需要文本而非摘要时用） |
| `digest(payload, ...)` | 规范 JSON 的 sha256 十六进制摘要（生产代码默认入口） |

`wallet/adjustment_receipts.py`、`orders/precise_prestart_handoff.py`、`orders/reservation_clock.py` 三处算的是「意图指纹」，用 `digest(payload, sorted_keys=False, ascii_safe=False)`——不排序、中文直出，故意不走默认形式。

关键字与 `json.dumps` 的对应关系（**默认值不同，改写时务必对照**）：

| `digest()` 关键字 | 默认 | 等价的 `json.dumps` 写法 |
| --- | --- | --- |
| `sorted_keys` | `True` | `sort_keys=True`（注意 `json.dumps` 自身默认是 `False`） |
| `ascii_safe` | `True` | `ensure_ascii=True`（默认）；`False` 对应 `ensure_ascii=False` |
| `compact` | `True` | `separators=(',', ':')`（默认）；`False` 对应 `json.dumps` 缺省分隔符 `(', ', ': ')` |
| `stringify_unknown` | `False` | `default=str` |
| `allow_nan` | `True` | `allow_nan=True`（默认）；`False` 对应 `allow_nan=False` |

**字节兼容由测试钉死**：`services/backend/common/test_canonical_json.py` 对纯 ASCII、含中文、嵌套字典、列表、Decimal、NaN 等 payload，逐条比对「本模块输出」与「原来那行手写 json.dumps 输出」。改这个模块的任何默认值都会让测试失败，这就是历史凭证仍能复算的依据。

**残余（有意保留，不算偏离）**：

- `common/canonical_json.py` 自身与其等价性测试：唯一实现与参照物。
- 3 个测试文件里仍有字面量 `sha256(json.dumps(...))`：它们要独立于被测实现，才能发现口径漂移。
- 14 处非 `json.dumps` 机制（文件哈希、`salted_hmac` OTP、DER 公钥哈希、流式哈希、f-string 拼接）：语义不同，**不合并**。

**守卫**：`scripts/check_canonical_digests.py` 扫描非测试、非迁移代码，发现新的手写结构化摘要即失败。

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

**第 9 轮已收口其中一类重复**：隔离测试用的 Channel 层与缓存字典现在只在
`config/test_isolation.py` 定义，10 个 settings 模块改为取用（见 7.9）。文件数量本身
（33 个）**未变**，仍是待确认项：合并测试场景需要先定「哪些场景必须独立成 settings」。

### 4.7 三轨业务实现（暂不动）

`orders/` 约 400 个文件，分 `ordinary_*`（83 个 / 13936 行）、`points_*`（155 个 / 38425 行）、`precise_*`（20 个 / 7485 行）。同名后缀有 8 组（`post_refund_transfer`、`prestart_release`、`transfer_followup_*` 等）。

**初步判定不是重复实现**：抽样比对函数名重合 0–2 个，行数与逻辑差异大，对应普通店币、积分、精准折扣三种真实支付形态。合并会违反「不合并语义不同的概念」。**列为待确认项，不主动合并**。

## 5. 优化任务池

| 编号 | 任务 | 价值 | 风险 | 状态 |
| --- | --- | --- | --- | --- |
| A-01 | 建立跨 app 依赖基线与 CI 守卫 | 高 | 低 | 已完成 |
| A-02 | canonical 摘要/指纹收口到一处 | 高 | 中 | 已完成 |
| A-03 | `common/` 拆分：真基础层 vs 鉴权媒体层 | 高 | 中 | 部分完成：媒体判定已归位（第 10 轮），`common/compliance.py`、`common/catalog_images.py`、`common/rich_text.py`、`common/logging_utils.py` 仍反向依赖业务 |
| A-04 | `common/` 里的 5 个测试文件归位 | 中 | 低 | 待办 |
| A-05 | 大视图/序列化器文件按领域拆分 | 高 | 低 | 已拆分（`orders/views.py` 除外，见第 20 轮）。`console` 视图 38 类（第 11-12 轮）、`console` 序列化器 49 类（第 13 轮）、`users/views.py` 33 项（第 14 轮）、`orders/serializers.py` 9 类（第 19 轮）。`orders/views.py`（3916 行、31 个类）**待确认**：55 处 `patch('orders.views.<名字>')`，且 `notify_order_update` 被 9 个类调用，拆开后单点打桩会静默失效 |
| A-06 | 通知投递骨架提取为深模块 | 高 | 高（需迁移） | 待办 |
| A-07 | 通知表按 kind 收敛 | 高 | 高（需迁移+复核） | 待确认 |
| A-08 | 测试配置改为场景注册表 | 中 | 中 | 待办 |
| A-09 | 消除视图模块里的延迟 import（原 `console/views.py` 422 处） | 高 | 中 | 已完成：266 处提到顶部（第 15 轮）、`console/views_orders.py` 258→15（第 16 轮）、`orders/views.py` 273→4（第 17 轮）、`console/views_people.py` 47→0（第 18 轮）。剩余 19 处是同一函数内同名不同源或既是局部变量又被 import 的，需先拆函数 |
| A-10 | 三轨 `orders` 是否合并 | 待评估 | 极高 | **待确认** |
| A-11 | 修掉「单独跑一个 SimpleTestCase 文件就崩」的测试引导缺陷 | 中 | 低 | 已完成 |
| A-12 | JSON 响应外壳归一：`errorCode` 手写字典、`_response`、`fail`、`finalize_response` 多份实现收敛到 `common/` | 高 | 中 | 已完成（60 处进基线，见 A-15） |
| A-15 | 60 处响应的 `code` 与 HTTP 状态不同（如 `code: 409` 配 `status=200`），统一要改对外契约 | 中 | 中（需产品确认） | **待确认** |
| A-19 | 私有媒体读取判定按 app 登记（`common/private_media.py` 不再 import 业务 app） | 高 | 中 | 已完成（第 10 轮） |
| A-13 | 序列化器里的图片 URL 拼接（`get_image_url` ×4、`_file_url`/`_abs_url`） | 低 | 低 | 已评估，不改（见下） |
| A-14 | 77 组重复函数体 | 中 | 中 | 已完成：≥5 语句的重复函数体只剩两条造数命令里的 1 组（第 20 轮复查） |
| A-16 | 平台后台准入：`is_admin_host + platform_may` 判定散在 6 个文件 | 高 | 低 | 已完成（第 4 轮） |

### 4.8 A-13 评估结论：不改

初查以为有 4 套图片 URL 拼接，实际读代码后是 9 个**一行包装**，全都已经转调 `common`（或既有）的 `build_media_url(request, field)`：

- `chat/serializers.py:46`、`banners/serializers.py:17` 的 `get_image_url`
- `users/views.py:1145`、`wallet/serializers.py:168`、`console/serializers.py:1575` 的 `_file_url`
- `console/serializers.py:367` 的 `_abs_url`

它们只差参数形态（有的从 `self.context` 取 request，有的显式传）。按 Deletion Test：删掉包装层，`build_media_url` 的调用会散回十几个调用点，复杂性从「一个短名字」扩散成「每处都要拼 request」，这不划算。**结论：保留，不视为技术债。** 唯一仍要盯的是别再有第二条实现（比如某处自己拼 `settings.MEDIA_URL`），这条已经由「为什么不走 `build_media_url`」的评审口径覆盖。

### 4.9 平台后台准入另一处（A-16，第 4 轮已收口）

「本域独立授权平台超管 + 某权限」的判定在 6 个文件里各写了一遍，被拒时的 403 响应也有三种拼法。见第 4 轮记录。

### 4.10 领域异常构造（A-14 余项，第 5 轮已收口）

18 个域内异常的 `__init__` 是同一段复制：`super().__init__(message)` + 存 `status`/`code`。见第 5 轮记录与 [ADR 0003](decisions/0003-domain-errors.md)。

## 6. 每轮执行约定

1. 先在隔离 worktree（`.tools/arch-governance`，分支 `arch/governance-<日期>`）做，一次一轮。
2. 一轮必须闭环：改调用方 → 删旧实现 → 跑定向验证 → 更新基线或加守卫 → 记录到本文档。
3. 只建新抽象不迁移调用方的改动，不算完成。
4. 涉及资金、权限、跨店、敏感材料、迁移的改动，按 [AGENTS.md](../../../../AGENTS.md) 安排独立复核。
5. 每轮单独 commit，说明行为变化、验证结果、未覆盖范围。

## 7. 执行记录

第 1 轮至第 21 轮的详细改动、验收证据与提交记录已独立归档至 [rounds-log.md](rounds-log.md)，以保持本页聚焦地图、偏离清单与决策口径。

## 8. 决策记录

每个收口掉的「唯一权威实现」配一份 ADR，写清背景、决策、被否决的方案和一致性规则，避免后人重新长出一套平行实现。

| 编号 | 主题 | 状态 |
| --- | --- | --- |
| [0001](decisions/0001-canonical-digest.md) | 结构化摘要只走 `common/canonical_json` | 已采纳 |
| [0002](decisions/0002-api-envelope.md) | JSON 响应外壳只走 `common/api_envelope` | 已采纳 |
| [0003](decisions/0003-domain-errors.md) | 领域异常只保留一份构造（`common/errors.DomainError`） | 已采纳 |
| [0013](decisions/0013-legacy-error-envelope-migration.md) | 旧错误体迁移：状态码与业务码一致，缺省码按 HTTP 状态 | 已采纳 |

### 待确认与下一轮候选（第 7 轮结束时盘点）

需要先定口径才能动，不擅自开工。2026-12-09 用户已就第 2、3、4 项拍板，记录如下。

1. **A-0 三份订单快照解析器**：第 7 轮记录写的是 `orders/fee_engine.py`、`console/settlement_rules.py`、
   `wallet/closure_statements.py`，但当前代码里查不到这三个文件（全库搜索与提交历史都没有）。
   先重新定位到现在的实现，再谈是否归一；归一是财务口径，仍待确认。
2. **遗留的 `{'code': N, 'msg': ...}` 错误体**：**用户已定：迁移**，迁移时把发现的错误（
   含 `code` 与 HTTP 状态不一致等）一并修掉，不只为凑格式做机械替换。**2026-12-09 已完成**：
   2047 处旧错误体全部迁移，守卫基线清零，口径见 [ADR 0013](decisions/0013-legacy-error-envelope-migration.md)。
3. **疑似零调用函数**（`orders/ordinary_transfer_referral_refund.py::required_for_refund`、
   `users/login_sessions.py::session_for`）：**用户已定：留存**。两者是需要保留的契约，暂不接线、不删。
4. **`common/` 依赖业务应用、应用间依赖环**（守卫基线：18 个应用、127 条依赖边、97 处函数内延迟导入）：
   **用户已定：保留现状，不整改**。守卫只拦新增，不再申报专项。
5. **全量用例数比基线多出的一批用例**：已查清。对照基线提交 `11627421`，当前分支新增
   74 个 `def test_`、删除 1 个，净增 73；全量收集从 7388 涨到 7461，增长全部来自本轮治理
   主动加的用例（守卫用例、`common/test_api_envelope.py`、CI 装配与响应外壳用例等），
   不是重复收集，也不需要用户决定。

已完成轮次（每轮独立 commit、逐 app 对比基线；本轮次的正文见上文各节）：

| 提交 | 内容 |
| --- | --- |
| `01236ad6` | 规范摘要（106 处 → `common/canonical_json.py`）+ JSON 响应外壳收口 |
| `9d2cb1e6` | 平台后台准入判定收口（6 个文件 → `stores/platform_permissions.py`） |
| `dd3988d3` | 领域异常统一 `DomainError` + 修掉 4 个真实回归 |
| `f7941761` | 中间件/路由兜底错误体统一走 `api_envelope` |
| `7f5732c8` | `fail` 归一 + 旧错误体只减不增基线守卫 |
| `749a0927` | 旧错误体迁移：7 个小应用（announcements、audition、chat、club_accounts、common、coupons、engagement、site_messages、support），114 处 |
| `7fc649c8` | 旧错误体迁移：users、wallet（281 处），顺带修掉 HTTP 200 配 body 4xx |
| `c8a093ae` | 旧错误体迁移：stores（334 处） |
| `4e463e56` | 旧错误体迁移：console（482 处），DRF 统一异常处理默认带 errorCode |
| 本批 | 旧错误体迁移：orders（635 处）+ 已带 errorCode 的 61 处漏 status 外壳 |
| `ae9e346f` | 开关写法收口（`common/booleans` + `common/params`）+ 薪酬闸门三层兜底合并 |
| `cc3f4e96` | 记账本节的盘点与待确认项 |
| `95dffb3c` | 轮次索引补记 |
| `04c43a01` | 测试隔离配置收口（12 个 settings 模块 → `config/test_isolation.py`） |
| `27cc7bba` | 索引补第 8、9 轮提交号 |
| `6624b0d8` | 视图模块函数内 import 上提（六个模块清零）+ ADR 0008 + 守卫 |
| `7050309e` | `console/views_orders.py` 函数内 import 258→15 |
| `a9065fb4` | `orders/views.py` 函数内 import 273→4 |
| `de17bb49` | `console/views_people.py` 函数内 import 47→0 |
| `de17bb49` 之后 | `orders/serializers.py` 按用途拆 4 模块 + ADR 0009 + 守卫（3 项） |
| `de17bb49` 之后 | 分层守卫改按依赖关系判断（ADR 0010）：拆文件不再误报新增耦合 |
| `de17bb49` 之后 | 响应外壳守卫基线改按 app 聚合（ADR 0011），拆文件不再误报回退 |
| `de17bb49` 之后 | 全量用例按已知失败基线判门禁（ADR 0012），新失败才阻断 |
