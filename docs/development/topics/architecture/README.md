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

### 第 1 轮：跨 app 依赖基线（A-01）

- 新增 `scripts/check_backend_layering.py`：统计 app 间顶层/延迟 import，与基线比对。
- 生成 `scripts/backend-layering-baseline.json`：顶层 2348、延迟 4662。
- 语义：已有依赖边只许减少；新增依赖边或计数增长都会让 CI 失败。确实需要新增时，先在本文档记录理由再 `--update`。
- 验证：临时给 `announcements/models.py` 加一句 `from wallet import models`，脚本退出码 1 并指出具体文件；移除后回到通过。
- 未覆盖：只统计 app 级依赖，不检查模块级循环；`config/`、`scripts/` 不参与。

### 第 2 轮：canonical 摘要收口（A-02、A-11）

**做法**：新建 `services/backend/common/canonical_json.py` 作为唯一实现，用一次性 codemod 把 106 处手写 `sha256(json.dumps(...))` 全部改写成 `digest(...)`，再逐个调用方核对，最后加守卫。

**为什么不能只改默认值就完事**：`json.dumps` 与 `digest()` 的默认值在三个关键字上不同（`sort_keys`、`separators`，以及 `ensure_ascii` 的显式与否不影响但要说清）。直接按字面翻译会让凭证摘要静默换值。codemod 因此做了三件事：

1. 只改写「关键字全是字面量且都在白名单内」的点，变量参数一律跳过人工处理。
2. 每条改写结果当场与原文按 6 种 payload（纯 ASCII、含中文、嵌套字典、列表、`None`/`True`、NaN）逐字节比对，不一致就不改。
3. 文件里若已把 `digest` 当变量或函数名用过（28 个文件如此），导入改用 `digest as compute_digest`，避免遮蔽。

**结果**：

| 指标 | 收口前 | 收口后 |
| --- | --- | --- |
| 手写 `sha256(json.dumps(...))` | 106 处 / 100 文件 | 0 处（生产代码） |
| 结构化摘要实现 | 67 种写法 | 1 处（`common/canonical_json.py`） |
| 字节等价性证据 | 无 | 13 个等价性用例，覆盖 10 种关键字组合 |

**顺带修掉的测试基础设施缺陷（A-11）**：`config/test_runner.py` 原先在 `setup_databases()` 之后无条件查门店目录行。当整个套件都是 `SimpleTestCase`（不建库）时，Django 不创建测试库，查询直接报 `no such table: stores_store` —— 表现为「单独跑一个不碰数据库的单测文件必然崩溃」。改为只在确实建了库（`old_config` 非空）时引导。

**验证**：

- `ruff check .` 通过（改完后 88 处未使用导入由 `--fix` 清除）。
- `python -m compileall` 全通过。
- `common.test_canonical_json`：13 项通过。
- `scripts/check_canonical_digests.py`：通过；临时在 `announcements/models.py` 写回一行手写摘要，脚本退出码 1 并指出文件行号。
- 全量 SQLite 套件：见下方「未覆盖」。

**未覆盖**：MySQL/双店专项本轮未跑（本轮不涉及行锁与跨店口径）；全量 SQLite 套件作为行为基线单独执行，结果记在下一轮开头。

### 第 3 轮：JSON 响应外壳归一（A-12）

**做法**：新建 `services/backend/common/api_envelope.py`（`error_response` / `error_payload` / `json_response` / `fail` / `NoStoreCacheMixin`），用一次性 codemod 迁移能证明等价的形态，再删掉平行的 `_response` / `finalize_response` / 跨文件导入，最后加守卫。

**只迁能证明等价的部分。** codemod 只改 `Response({'code': S, 'errorCode': C, 'msg': M, **extra}, status=S)` 里 `'code'` 与 `status=` 的**源码文本完全相同**的站点；该脚本自带 `--verify`，改写后重新解析、逐站点比对三元实参。272 处 / 69 文件通过验证。

**代价与风险点**：`ast` 的 `col_offset` 是 UTF-8 **字节**偏移，含中文的行直接当字符串下标会把改写区间切歪（症状是替换把后面的 docstring 吞掉半行）；另外所有偏移必须按原始源码计算、从后往前套用，否则多处改写会互相挪位。这两点都写进了 ADR 0002，后续 codemod 直接复用结论。

**结果**：

| 指标 | 收口前 | 收口后 |
| --- | --- | --- |
| 手写错误体字典 | 326 处 / 79 文件 | 60 处 / 11 文件（进基线，只许减） |
| `_response(payload, status=200)` | 5 份 | 0 份（另有 3 个同名局部函数语义不同，改名保留） |
| `_error(error)` | 3 份 | 0 份 |
| `finalize_response` 重写 | 7 份 | 0 份（改混入 `NoStoreCacheMixin`） |

**一处有意行为差异**：`stores/license_activation_views.py` 原来只设 `Cache-Control`，统一后多一个 `Pragma: no-cache`（敏感接口两个头都该有）。

**验证**：`common.test_api_envelope` 6 项通过；`ruff check .` 通过；`compileall` 通过；`scripts/check_canonical_envelope.py` 卡在基线上（临时写回一处手写错误体会失败）。全量套件见开头基线说明。

**未覆盖 / 待确认**：剩下 60 处是 `code` 与 HTTP 状态不一致的响应（A-15），统一会改对外契约，需产品确认后再动。`fail()` 的域内默认码保留为各模块一行包装，理由是「默认归哪类错误」是域概念。

**关于 commit 粒度**：第 2 轮和第 3 轮改了同一批文件（先改摘要再改响应壳），本轮合并为一个 commit。若强行拆开，第一个 commit 里的文件会引用第二个 commit 才引入的模块，历史上任意一个中间提交都跑不起来——那比「两轮一个 commit」更糟。从第 4 轮起每轮单独提交。

### 第 4 轮：平台后台准入收口（A-16）

**做法**：新建 `services/backend/stores/platform_gate.py`：`is_admin_host + platform_may` 判定只在这里写一次，对外是 `can_access(request, action)`、`allowed_for(account, request, action)`、`denied_response()` 和 `PlatformAdminGateMixin`（子类用 `gate_action` 换权限）。

**为什么是这两个函数而不是一个**：多数视图的判定对象是 `request.platform_account`，但 H5 合约和平台总账先把 token 换成 `actor`（还带锁），判定对象不是 request 上的那个。`allowed_for(account, request, action)` 覆盖后者，`can_access` 就是它的特例——两个函数内部只走一份判定。

**行为变化**：`_PlatformLicenseBase.denied()` 原先回两键 `{'code': 403, 'msg': ...}`，统一后回三键（多 `errorCode: PLATFORM_FORBIDDEN`）。这是加字段、不改状态码，随「错误体只走 `error_response`」一并对齐；仍在用两键的老接口（门店域名、门店媒体、平台总账）**只换判定、不动响应体**，改响应体属于对外契约变更，另立任务。

**结果**：

| 指标 | 收口前 | 收口后 |
| --- | --- | --- |
| `is_admin_host + platform_may` 手写判定 | 6 处 / 6 文件 | 0 处（`check_platform_gate.py` 守住） |
| 被拒 403 的拼法 | 3 种 | 判定走 `denied_response()`；仅响应体尚未统一的 4 处保留原样 |

**验证**：`stores.test_platform_store_management`、`test_platform_store_setup`、`test_platform_compliance`、`test_logo_upload`、`test_license_activation_api`、`test_h5_contracts`、`test_platform_salary` 共 77 项，改动后与干净 HEAD 基线**同为 77 跑 / 13 失败 / 3 跳过**（失败全是既有：门店初始化需要真实门店库、平台总账需要锁行）。`ruff`、`compileall` 通过。临时把一处判定写回手写形式，`check_platform_gate.py` 退出码 1。

**同步评估的邻近项**：
- A-13（图片 URL 拼接）：读代码后否掉，理由见 4.8。
- A-04（`common/` 的测试文件「归位」）：不改。本仓库主流就是「测试贴着被测模块放」（`wallet/serializers.py` 旁有测试、`stores/test_*.py` 一堆），`common/test_*.py` 正好测 `common/*.py`，符合约定；唯一越界的是 `common/test_access_redaction.py`（测的是 `config/serve.py`），下一轮挪到 `config/`。

### 第 5 轮：领域异常构造收口（A-14 余项）

**做法**：新建 `services/backend/common/errors.py::DomainError`，构造只写一份：

```python
class DomainError(Exception):
    status = 400
    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        if status is not None: self.status = status
        if code is not None: self.code = code
```

各域异常改成「继承 + 声明默认值」，例如 `class SetupError(DomainError, ValueError): status = 409; code = 'SETUP_UNAVAILABLE'`。保留原基类（`DomainError, ValueError`）是为了不破坏既有的 `except ValueError` 兜底。

**两处刻意的不一致**：
- `code` **没有**类级默认值。只有状态码的异常（`OrderQueryError` 等）历史上根本没有 `code` 属性，调用点靠 `getattr(exc, 'code', 默认码)` 兜底；给基类 `code = None` 会让这些兜底静默拿到 `None`。
- 5 个形状确实不同的异常不迁移：`H5ContractError`（DRF `APIException`，字段 `status_code`/`default_code`）、`H5OrderAdmissionDenied`（参数序 `status_code, error_code, message`）、`StorePayrollError`（自存 `message`）、`PasswordSmsError`（字段 `error_code`）、`WeChatPayResponseError`（无 message，`(status, code)` 位置参数）。合并只会让调用点各自加 `if`。

**结果**：

| 指标 | 收口前 | 收口后 |
| --- | --- | --- |
| 复制 `__init__` 的域内异常 | 18 个 / 18 文件 | 0（一律「继承 + 类属性」） |
| 参数顺序 | 多数 `(message, status, code)`，`PlatformAuthError` 是 `(message, code, status)` | 统一 `(message, status, code)`；4 处按位置传 `code` 的调用点改成关键字 |

**过程中的两次事故（说明为什么这类改写要干跑 + 回退）**：
1. 第一版脚本对「没有默认值」的类（`PointsUsageChangeError`）生成了空类体，`IndentationError`；回退后加 `pass` 兜底并干跑核对清单。
2. 脚本把 `from common.errors import DomainError` 插进了 `common/errors.py` 自己（自导入 → 循环导入），且把 `DomainError` 类本身误改写了一遍。教训：改写脚本必须显式跳过「被新建的模块」和「目标类所在的模块」，并在写盘前 `ast.parse` 自检、写盘后立刻跑一次 Django 启动。

**验证（按 app 与干净 HEAD 基线逐条对比）**：

| app | 用例数 | 本树 失败/错误 | 基线 失败/错误 | 失败清单 |
| --- | --- | --- | --- | --- |
| `stores` | 760 | 26 / 25 | 26 / 25 | 逐条相同 |
| `console` | 711 | 9 / 10 | 9 / 10 | 逐条相同 |
| `wallet` | 823 | 13 / 28 | 13 / 28 | 逐条相同 |

（失败项都是既有环境性问题：门店初始化需要真实门店库、MySQL 专项拿不到库等，与本次改动无关。）

**顺带修掉第 3 轮留下的四个真实回归**（`stores` 全量跑出 72 个错误、基线只有 25 个，逐条比对抓到的）：

1. **`error_response(error)` 少了两个参数**。四个闭店/保证金/返还视图原有一个本地 `_error(error)`，内部是
   `_response({'code': error.status, 'errorCode': error.code, 'msg': str(error)}, error.status)`，
   第 3 轮把它删了、调用点直接改成 `error_response(error)` —— 但 `error_response` 要三个位置参数，
   于是这些错误分支全部 `TypeError`（接口 500）。恢复成 `common.api_envelope.error_from(exc)`
   一处实现，12 个调用点改用它。
2. **中间件里返回了 DRF 的 `Response`**。`stores/middleware.py`、`stores/admin_entry.py` 里原本是
   `JsonResponse(...)`，第 3 轮批量换成 `error_response(...)`；DRF 的 `Response` 必须经过视图的
   内容协商才渲染，中间件直接返回会让 Django 在 `render()` 处报 `.accepted_renderer not set`，
   实际表现是「门店域名服务暂不可用」和「门店尚未营业」这两条兜底响应变成 500 HTML 页。
   新增 `common.api_envelope.django_error_response(...)`（同一个 `error_payload`，Django 侧 `JsonResponse`），
   中间件改用它；视图内仍用 `error_response`。
3. **正则只替换了后缀，把别人的标识符改坏了**。第 3 轮用「`_response(` → `json_response(`」这类文本替换，
   把 DRF 分页器的 `paginator.get_paginated_response(data)` 改成 `get_paginatedjson_response(data)`
   （6 处、5 个授权列表接口），把本地函数 `_committed_response` 改成 `_committedjson_response`
   （3 处）。前者每次请求都 `AttributeError` → 500，且**没有测试覆盖到这些列表接口**，
   直到第 5 轮跑 `orders` 全量才由关联用例撞出来。已全部改回原名。
4. 同上一次替换还波及 `stores/platform_closure_readiness.py` 等四处把局部 `_error(error)` 删干净后
   忘了删 `import`，`ruff` 已在第 3 轮清掉，这里只作记录。

教训写进本文「扫描方法」：**批量替换函数调用必须核对被替换函数的签名、调用上下文，以及替换是否只命中完整标识符**
（文本替换要加词边界；`get_paginated_response` 是 DRF 的，不是本仓库的），并在同一轮跑受影响 app 的全量。
第 3 轮只对比了调用点数量、只跑了 `orders wallet engagement users` 的定向模块，
`stores` 与 `orders` 全量直到第 5 轮才跑，四个回归因此躲过了三轮验证。

第 5 轮验证（本树 vs `.baseline-wt` 干净 HEAD，逐 app 对比 `FAIL/ERROR` 名称集合，全部为空 diff）：

| 范围 | 本树 | 基线 | 结论 |
| --- | --- | --- | --- |
| stores | 760 项 / 26F+25E | 760 / 26F+25E | 一致（修 4 回归后从 72E 降回 25E） |
| console | 711 / 9F+10E | 711 / 9F+10E | 一致 |
| wallet | 823 / 13F+28E | 823 / 13F+28E | 一致 |
| orders | 3647 / 619F+207E | 3647 / 619F+199E | 修复第 3 轮崩溃后一致 |
| users | 321 / 17F | 321 / 17F | 一致 |
| engagement | 650 / 99F | 650 / 99F | 一致 |
| integrations | 88 / 45F | 88 / 45F | 一致 |
| coupons 113/1F、chat 113/7F、audition 35/9F、club_accounts 36/0、site_messages 16/0、support 11/2F | 各自与基线逐条相同 | | 一致 |
| 全量 `test_settings` | 7407 项 / 778F+331E | 7388 项 / 778F+331E | 失败、错误数完全相同；用例数 +19 待查（见「遗留」） |
| `ruff check .` | 0 | — | 通过 |

### 第 6 轮：错误外壳收尾（`{'code', 'msg'}` 手写体清零）

`common.api_envelope` 定的错误体是 `{'code': HTTP 状态码, 'errorCode': 业务码, 'msg': 中文提示}` 三个键。
`stores/media.py`、`stores/admin_entry.py`、`stores/middleware.py` 里还有 **20 处**手写 `{'code': N, 'msg': ...}`
旧外壳——少了 `errorCode`，前端读 `errorCode` 拿不到业务码，一处接口换提示语时也没法按码分支。
这些位置都是中间件/路由兜底（未知域名、门店路由参数被拒、登录票据跨店），不在 DRF 视图里，
所以第 3 轮没扫到。

做法：全部改走 `django_error_response(status, ERROR_CODE, 提示语)`，每个错误补一个稳定的业务码
（`STORE_NOT_FOUND`、`STORE_ROUTE_INVALID`、`STORE_UNAVAILABLE`、`STORE_DIRECTORY_UNAVAILABLE`、
`LOGIN_STORE_ROUTE_INVALID`、`LOGIN_STORE_MISMATCH`、`LOGIN_TICKET_INVALID`、`LOGIN_TICKET_STORE_MISMATCH`、
`WECHAT_AUTH_STORE_MISMATCH`、`WECHAT_AUTH_REQUEST_INVALID`、`WECHAT_LOGIN_REQUEST_INVALID`、
`WECHAT_LOGIN_UNAVAILABLE`、`WECHAT_LOGIN_STORE_ROUTE_INVALID`、`PLATFORM_MEDIA_STORE_ROUTE_INVALID`、
`PLATFORM_IDENTITY_STORE_ROUTE_INVALID`、`STORE_STATUS_CHANGED`、`ADMIN_LOGIN_INVALID`）。
`django_error_response` 同时补上 `Cache-Control: no-store`（错误响应一律不回缓存，原来只有一处手写）。
补两条契约测试锁住「能脱离 DRF 渲染」「三键齐全」「异常带 status/code 时按异常转」。

非标准外壳保留并注明理由：`common/health.py` 的 `{'status': ...}` 是健康探针协议，
`wallet/wechat_recharge_views.py` 的 `{'code': 'FAIL', 'message': ...}` 是微信 MP 服务器消息协议，
两者都不是本仓库的 API 错误壳，不并入。

验证：`stores` 838 项（含 common、config）26F+25E，与基线逐条相同；`ruff` 全绿。

### 第 7 轮：`fail` 归一 + 防回归基线

**一处语义两个帮手**：`common/api_envelope.error_response(status, code, msg)` 和 `fail(msg, status, code=)`
产出同一个错误体，但 `fail` 不设 no-store（业务视图里 219 处），等于漏了「错误响应不回缓存」。
现在 `fail` 只做参数顺序转换、委托给 `error_response`，实现只有一份，缓存头一并修好；补一条
「两者同构」的契约测试。

**1700 处旧错误体不硬改，改成只减不增**：视图里手写的 `Response({'code': N, 'msg': ...})` 统计到
**1728 处 / 122 个文件**。它们缺 `errorCode`，但前端只在需要分支的接口读 `errorCode`（108 处引用），
一次性替换等于给 1728 个接口临时编业务码，风险高于收益。改成棘轮基线：

- `services/backend/config/architecture_baseline.json`：每个文件记一个处数；
- `services/backend/config/test_architecture_baseline.py`：新增一处即失败，改提示语不影响；
  同时守住两条零容忍规则——视图里不得再出现 Django `JsonResponse`（`common/` 与微信 MP 协议除外），
  不得再出现纯转发的 `_response(payload)` / `_error(status, msg)`；
- CI 在 `ruff check` 之后单独跑这一步（不连数据库、约 9 秒）。

**新增接口的规矩**：需要前端按业务码分支的用 `error_response`/`fail`（带 `errorCode`）；
纯展示用途、无分支需求的沿用旧体，但**不许再加新的**。收紧基线时手工把 JSON 里的数字改小。

验证：`fail` 改造后 `stores` 760 项 26F+25E、`wallet` 823 项 13F+28E、`orders` 3647 项 619F+199E，
三项均与基线逐条相同；守卫 3 项通过；`ruff` 全绿。

「用例数 +19」待查：两树同样在 `--settings=config.test_settings` 下跑全量，唯一结构性差异是第 3、5 轮里
把 `common/test_access_redaction.py` 移到 `config/`、把 `users/api_contracts.py` 的 `PasswordSmsError` 留在原形状，
不足以解释 19；已记为待查项，判据以「失败向量逐条相同 + 13 个 app 逐条相同」为准。
`ruff check .`、`compileall`、Django `django.setup()` 通过；`config.test_access_redaction`（本轮从 `common/` 挪到 `config/`，见下）2 项通过。

**顺带收尾（A-04 余项）**：`common/test_access_redaction.py` 测的是 `config/serve.py` 的 `RedactedServer`（只是用了 `common` 的 formatter 作依赖），`git mv` 到 `config/test_access_redaction.py`，模块名随之改为 `config.test_access_redaction`。

### 第 8 轮：开关口径归一（A-17）

**同一类输入，四种判法**：查询串/请求体里的布尔开关，迁移前各视图自己判：

| 写法 | 所在位置 | 认哪些值 |
| --- | --- | --- |
| `_truthy(v)` | `console/views.py`（11 处调用） | `'1' / 'true' / 'yes'`（小写） |
| `v in ('1', 'true', 'True')` | `coupons/views.py`、`console/views.py`（3 处） | 只认这 3 个字面量，`'TRUE'`、`'yes'` 都不认 |
| `str(v).lower() in ('true', '1')` | `console/options.py` | `'1' / 'true'` |
| `v in ('true', 'false', '1', '0')` | `console/dictionaries.py` | 认 4 个，其余报「启用状态无效」 |

前端换个大小写、或某个页面传 `yes`，筛选结果就变，从外部看不出是哪套在生效。

**做法**：新建两个模块，一个存字面量、一个给两档判断口径。

- `services/backend/common/booleans.py`：`TRUE_TOKENS` / `FALSE_TOKENS` / `parse_token()`。
  不依赖 Django/DRF，配置加载期也能引用，所以 `config/settings.py::env_bool` 也改用它——
  环境变量的布尔解析从此只有一份（原来 settings 里手写 `in {'1','true','yes','on'}`）。
- `services/backend/common/params.py`：`truthy(value, default=False)` 宽松档、
  `parse_flag(value)` 严格档（返回 `True/False/None`，认不出给 None）。

**为什么严格档不直接抛错**：两个调用方的错误体形状不同且都是既有契约——`console/dictionaries.py`
抛的是非字段错误 `['启用状态无效']`，`console/views.py` 的 `low_rating` 抛的是字段错误
`{'low_rating': ...}`。让 `parse_flag` 只做判断、由调用方按自己的形状报错，才不用改对外契约。

**顺带收口：薪酬退款核算闸门的三层兜底**（`console/payroll_calculation.py::refund_accounting_enabled`）。
原来是 settings → 进程环境变量 → `PAYROLL_REFUND_ACCOUNTING_INTERNAL_TESTING` 三层，
后两层还各有一份手写布尔解析，且 `PAYROLL_REFUND_ACCOUNTING_ENABLED` 在 `config/settings.py` 里根本没定义。
现在只在 `config/settings.py` 定义一次（`env_bool`，默认关，附打开前的并发验证要求），运行期只认 settings；
15 个测试文件的 `PAYROLL_REFUND_ACCOUNTING_INTERNAL_TESTING=True` 一并改名，旧名字删除。

**`env_bool` 的语义要说清**：环境变量**没设置**才用 `default`；设置了但写法认不出（含空串）按「关」处理——
拼错一个变量名不该把闸门打开。这一点与迁移前一致，已在测试里钉住。

**防回归**（并入 `config/test_architecture_baseline.py`，零容忍）：

- 除 `common/booleans.py` 外，源码里不许再出现 `in {'1' / 'true'` 这类对照表；
- 不许再定义本地 `_truthy` / `_is_truthy`。

**验证**：新增 `common/test_params.py` 7 项；`console` 713 项 9F+10E、`coupons` 113 项 1F、
`wallet` 823 项 13F+28E、`stores` 760 项 26F+25E、`orders` 三个薪酬相关模块 70 项 28F——
失败集合与基线**逐条相同**；守卫 5 项通过；`ruff` 全绿。

### 第 9 轮：测试隔离配置收口（A-18）

**同一份「隔离测试配置」抄了七遍**：`config/test_settings.py`、`multitenant_test_settings.py`、
`multitenant_mysql_test_settings.py`、`ordinary_followup_mysql_test_settings.py`、
`fronted_acceptance_settings.py`、`fronted_mysql_test_settings.py`、`container_test_settings.py`、
`order_test_settings.py`、`chat/two_store_test_settings.py`、
`console/test_platform_payroll_mysql_settings.py` 各自写一遍「内存 Channel 层 + 门店 cache key」。

抄漏的后果已经出现了：`config/test_settings.py` 只覆盖了 `CHANNEL_LAYERS`，
`STORE_CHANNEL_LAYER` 留在生产 settings 的 `channels_redis.core.RedisChannelLayer` 上——
单测名义上「不连 Redis」，实际只要哪条代码路径构造门店 Channel 层就会去连 Redis。

**做法**：`services/backend/config/test_isolation.py` 一处定义，两个形状分开命名，
避免再次混用：

| 帮手 | 返回 | 配给 |
| --- | --- | --- |
| `in_memory_channel_backend()` | `{'BACKEND': ...InMemory...}` | `STORE_CHANNEL_LAYER` |
| `in_memory_channel_layers()` | `{'default': {...InMemory...}}` | `CHANNEL_LAYERS`（单店） |
| `store_channel_layers()` | `{'default': StoreChannelLayer}` | `CHANNEL_LAYERS`（多店） |
| `store_isolated_cache()` | LocMem + `stores.cache.make_key` | `CACHES`（多店） |
| `plain_isolated_cache(location=None)` | LocMem | `CACHES`（单店） |
| `sqlite_memory_databases(*aliases)` | `{alias: sqlite :memory:}` | `DATABASES`（测试库） |

**顺带收口测试库本身**：`config/test_settings.py`、`migration_test_settings.py`、
`multitenant_test_settings.py`、`isolated_control_test_settings.py`、`chat/two_store_test_settings.py`
原来各写一份 `{'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}`，别名集合还不一样
（2/3/4 个别名）。现在统一走 `sqlite_memory_databases(*aliases)`，别名集合仍在调用处明示——
别名是场景的一部分，不该被顺手「统一」成同一个集合。带文件路径的 sqlite（跨进程场景）
保持原样，不套这个帮手。

**过程证据（两个都在验证中被抓到，说明只读代码判断不了这类问题）**：

1. 第一版把 `in_memory_channel_layer()`（单层后端形状）同时赋给 `CHANNEL_LAYERS`，
   导致 `channels.get_channel_layer()` 返回 `None`，`stores.tests_admin_entry.NeutralAdminSocketTest`
   报 `'NoneType' object has no attribute 'group_add'`。基线树同一用例通过 → 定为本次引入，
   把帮手拆成 `*_backend()` / `*_channel_layers()` 后恢复。
2. `config/test_settings.py` 的门店层原本继承生产 Redis 后端，脚本打印实测值才看出来。

**验证**（与基线逐条相同）：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| `stores` + `users` | 1081 | 31F+37E，`FAIL/ERROR` 名称逐条相同（冒烟与最终两轮都跑） |
| `console` + `chat` + `engagement` | 1476（基线 1474） | 104F+21E，`FAIL/ERROR` 名称逐条相同 |
| `orders`（全量） | 3647 | 619F+199E，与第 7 轮记录的 818 条逐条相同 |
| Channel 相关五模块 | 32 | 全部 `OK`（12 skip），两树相同 |
| 守卫 | 7 | `OK` |

用例数差 2 已定位：`console.test_payroll_refund_ledger.PayrollRefundConfigurationTest` 第 8 轮重写后
由 1 项变 3 项（`test_default_is_off` / `test_override_settings_turns_it_on` /
`test_env_bool_uses_shared_token_table`），基线树仍是旧的那 1 项。

新增守卫 `config/test_architecture_baseline.py::TestIsolationSettingsTest`：测试 settings 里
不许再手写 Channel/cache 字面量（`config/transport_test_settings.py` 例外——它验证真实 Redis 传输，
故意用带前缀的 Redis 后端），也不许再写 `STORE_CHANNEL_LAYER = CHANNEL_LAYERS['default']`
（替换 `CHANNEL_LAYERS` 之前取值，会把生产后端固化进门店层）。

### 第 10 轮：私有媒体读取判定按 app 登记（4.2 的媒体部分）

`common/private_media.py` 原来用 200 行 if/elif 分派「谁可以看这份材料」；模块级 import 了
`console.permissions`（其余 `orders/users/wallet/chat` 的依赖是函数内延迟导入），
所以本轮收益是判定归位与去导入期耦合 1 处，不是「消除 5 个 app 依赖」。

现在机制与判定分开：

| 层 | 位置 | 职责 |
| --- | --- | --- |
| 机制 | `common/private_media.py` | 签发 15 分钟链接、指纹、`MEDIA_ROOT` 约束、图片嗅探、音频分段、`PRIVATE_FIELDS` |
| 登记 | `common/media_access.py` | `register_readers` / `reader_for` / `registered_labels`，未登记即拒绝 |
| 判定 | `orders|users|wallet|chat/media_access.py` | 各 app 规则，由 `AppConfig.ready()` 导入登记 |

`may_read()` 只剩账号状态前置检查（未激活 / 不可登录 / 会员失效 → 拒绝），然后交给登记函数；
签名统一 `reader(account, obj, application_voice=None)`。

**验证中抓到的两个错**（都是迁移手法本身引入的）：

1. `read_provider_report` 少写 `application_voice=None` 参数 → 调用即 `TypeError`，
   `common.test_private_media` 的 18 个用例同时报错；
2. 转写 SA05 试听逻辑时把 `profile.is_verified` 抄成 `profile.user.is_verified`
   （`is_verified` 在 `EscortProfile` 上，不在 `CustomUser` 上）→ 只有
   `users.test_voice_multistore` 的多店用例能抓到，单文件用例全部通过。
   教训：移动鉴权代码必须逐条与原文 diff，不能只跑「相关」用例。

**验证**：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| 媒体相关 7 个模块 | 185（115 skip） | 全部 `OK` |
| `common` + `users` + `wallet` + `chat` | 1335（基线 1294） | 25F+40E，修完后 `FAIL/ERROR` 名称逐条相同 |
| 守卫 | 10 | `OK`（新增 3 项：登记完整、common 不 import 业务 app、判定函数必须在本 app） |

新增行为基线 `common/test_media_access.py`（14 项）：用桩对象逐条钉住「什么账号能看什么材料」，
覆盖原来没有直接用例的 `ordersegmentreportimage`、`orderroommessageimage`、`providerreportimage`、
`providerregistration`、`cashdeposittopup` 等分支。

### 第 11 轮：`console/views.py` 切出订单视图（4.3 的第一刀）

`console/views.py` 原有 38 个类、7190 行，其中 `OrderViewSet` 一个类占 2676 行。这里装的是
后台的全部接口，任何一处改动都要在一个七千行文件里定位。

现在按领域切开，第一批只动最大的一块：

| 文件 | 内容 |
| --- | --- |
| `console/views_orders.py`（2804 行） | `OrderViewSet` + 三个解析帮手（`_legacy_user_for_account`、`_business_account`、`_capacity_reject_reason`）+ `STAFF_DIRECT_VERIFY_LIMIT` |
| `console/views.py`（4452 行） | 其余 37 个类；顶部 `from .views_orders import OrderViewSet` 保留旧 import 路径 |

`orders/staff_audition_views.py` 里 `from console.views import OrderViewSet` 的延迟导入保持不变。

**同轮修掉的测试耦合**：19 个测试文件用 `patch('console.views.<名字>')` 打桩订单视图里的
模块级别名（`notify_order_update`、`_push_message_safe`、`get_wallet` 等）。代码搬走后这些
名字不再属于 `console.views`，打桩会静默失效或直接报错。按「谁调用谁定义」把打桩目标改到
`console.views_orders`；仍留在 `console/views.py` 的名字（`apply_ban`、`_provider_active_orders`、
`get_platform_wallet`）保持不动。改完 `console` 套件失败条目与基线逐条相同。

**新增守卫**（`config/test_architecture_baseline.py::TestConsoleViewsSplit`）：

- `console/views.py` 里不得再出现 `class OrderViewSet(`；
- 必须保留 `from .views_orders import OrderViewSet` 的 re-export；
- `console/views.py` 行数不得超过 4600（当前 4452），新视图按领域另开模块。

**其余守卫**：旧式错误体基线从 `console/views.py: 320` 拆成 `console/views.py: 206` +
`console/views_orders.py: 114`（总数不变，只换文件归属）。

**验证**：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| `console` | 713 | 9F+10E，`FAIL/ERROR` 名称与新基线逐条相同（基线 711 / 19F） |
| `orders` | 3647 | 618F+200E，名称与基线逐条相同（其中 1 项 FAIL→ERROR 已修回 FAIL） |
| `wallet` | 823 | 13F+28E，名称与基线逐条相同 |
| `users`+`chat`+`stores`+`engagement` | 1844 | 126F+48E，名称与基线逐条相同 |
| 守卫 | 13 | `OK` |
| `manage check` / `ruff check .` | — | 无问题 |

### 第 12 轮：`console/views.py` 剩余 37 个类按领域拆完

第 11 轮切走订单视图后还剩 37 个类、4452 行。这一轮按领域拆成 6 个模块，`console/views.py`
只剩 re-export：

| 模块 | 类 | 行数 |
| --- | --- | --- |
| `console/views_people.py` | Ban/User/Escort/Evaluation/Role/PermissionTree/AdminMembership/AuditLog | 1168 |
| `console/views_wallet.py` | Wallet/RechargeRecord/DisposeRecord/Transaction/ProviderReport/CommissionConfig/WithdrawRequest/WithdrawConfig | 1497 |
| `console/views_catalog.py` | ServiceItem/GameCategory/ServiceCategory/BossType/EscortLevel/Promotion/SupportCard | 296 |
| `console/views_growth.py` | Coupon/UserCoupon/Announcement/Banner/Achievement/CheckinRuleConfig/CheckinGift/CheckinProgress | 456 |
| `console/views_engagement.py` | AuditionLink/AuditionSignup/Message/ChatSession | 707 |
| `console/views_dashboard.py` | DashboardView/PlayerDashboardView | 279 |

模块级帮手跟着使用者走：封禁链路（`_do_ban`/`_do_unban`/`_ban_history`/`_actor_has_perm`/
`_summarize_orders`/`_provider_active_orders`/`_customer_active_orders`/`_BAN_BLOCKING_ORDER_SAMPLE`）
进 `views_people`；`_legacy_user_id_from_account_id`、`_withdraw_claim_is_current` 进 `views_wallet`；
`_confirm_checkin_editor` 进 `views_growth`；`User = get_user_model()` 每个模块各取一次。
切分后 `console/views.py` 里没人引用的 `_capacity_reject_reason` 副本随文件删除（定义在
`views_orders.py`）。

**切分方法**（可复用）：用 `symtable` 取每个类/函数作用域里 `is_global() and is_referenced()`
的符号，而不是 `ast` 的 `Name(Load)`——后者会把循环变量、局部 import 当成模块级依赖
（第 11 轮踩过，36 个 F821）。基类名（`APIView`、`ReadOnlyModelViewSet`）在类作用域里抓不到，
生成后用 `ruff --select F821` 的 JSON 结果补 import，补完 `ruff check` 必须干净。

**新增守卫**（`TestConsoleViewsSplit` 重写）：

- `console/views.py` 不得出现任何 `class` 定义；
- 7 个领域模块里定义的每个类，必须在 `console.views` 上重新导出（旧 import 路径不断）；
- `console/views.py` 行数 ≤ 120（当前 55）。

**验证**（第 12 轮）：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| `console` | 713 | 9F+10E，名称与同基线一致 |
| `wallet` | 823 | 13F+28E，名称与同基线一致 |
| `orders` | 3647 | 618F+200E，名称与基线逐条一致 |
| `users`+`chat`+`stores`+`engagement` | 1844 | 126F+48E，名称与基线逐条一致 |
| 守卫 | 13 | `OK` |
| `manage check` / `ruff check .` | — | 无问题 |

**连带改动**：`wallet/test_wallet_precision_audit.py` 改打桩 `console.views_wallet.get_platform_wallet`；
`console/test_provider_ban_dispatch_race.py` 改打桩 `console.views_people._provider_active_orders` /
`apply_ban`。全仓库已没有 `console.views.<模块级别名>` 的引用。

### 第 13 轮：`console/serializers.py` 按领域拆开，与视图模块同构

`console/serializers.py` 有 49 个类、2684 行，和已拆开的视图模块是同一批领域。这一轮按同样的
边界切开，`console/serializers.py` 只剩 re-export：

| 模块 | 类 | 行数 |
| --- | --- | --- |
| `console/serializers_orders.py` | 订单、订单陪玩、身份、日志 | 557 |
| `console/serializers_people.py` | 用户、陪玩、角色、会员、封禁、评价、审计 | 648 |
| `console/serializers_catalog.py` | 服务项目与配置字典 | 293 |
| `console/serializers_wallet.py` | 钱包、流水、报单、提现 | 551 |
| `console/serializers_growth.py` | 券、公告、横幅、成就、签到 | 316 |
| `console/serializers_engagement.py` | 会话、消息、试音 | 297 |

模块级帮手：

- `_check_content_field` / `_official_name_allowed` / `_record_content_field` 被陪玩与服务项目
  两组共用，单独放 `console/serializer_content.py`（33 行）；`stores/platform_setup_catalog.py`、
  `console/gameplay.py`、`console/views_catalog.py` 的导入改指这里。
- `normalize_escort_skills` 进 `serializers_people`；`_order_provider_identity` 进
  `serializers_orders`；`report_order_approval_block_reason`、`pending_report_order_block_q` 进
  `serializers_wallet`（`views_dashboard`、`views_wallet`、`console/test_report_order_block.py`、
  `orders/tests/test_negotiation_settlement.py` 的导入同步改指）。

拆分前先跑了一遍「类之间引用」检查：只有订单一组内部互相引用、横幅两个类互相引用，没有跨领域
引用，所以不需要在领域模块之间建立 import 边——这也是能安全切分的前提。

**验证**：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| `console` | 713 | 9F+10E，名称与基线逐条相同 |
| `stores` | 760 | 26F+25E（本轮改动只是把 3 处导入指向新模块；与基线的逐条对照在第 14 轮补齐，见下） |
| `wallet`+`users`+`chat`+`engagement` | 1887 | 113F+51E，名称与基线逐条相同 |
| `orders` | 3647 | 618F+200E，名称与基线逐条相同 |
| 守卫 | 16 | `OK` |
| `manage check` / `ruff check .` | — | 无问题 |

**新增守卫**（`TestConsoleSerializersSplit`）：`console/serializers.py` 不得有类定义、6 个领域模块
的每个类必须在 `console.serializers` 重新导出、行数 ≤120。

### 第 14 轮：`users/views.py` 按领域拆成 4 个模块

`users/views.py` 有 33 个类/函数、2033 行，混着登录、资料、陪玩运营和签到四件事。按引用关系
切开后，四块之间没有互相引用：

| 模块 | 内容 | 行数 |
| --- | --- | --- |
| `users/views_auth.py` | 账号登录、令牌刷新、微信登录错误 | 77 |
| `users/views_profile.py` | 老板/陪玩本人资料、头像、技能与资格选项 | 851 |
| `users/views_escort.py` | 排班、接单状态、统计、通行证 | 491 |
| `users/views_checkin.py` | 签到、补签、奖励结算、老板端成就 | 656 |

模块级常量跟着用它的模块走：`WECHAT_API_TIMEOUT` 进 auth、`MONTHLY_CHECKIN_REWARDS` 进
checkin、`ROLE_REVERSE_MAP` 进 profile（只有它引用）、`User = get_user_model()` 各模块自取。
`_account_for_legacy_user`（未被引用）删除。

`users/views.py` 只剩 48 行 re-export；`urls.py` 和外部 `from users.views import X` 不用改。
测试里 13 处 `patch('users.views.…')` 改指实际定义模块：`_daily_paid_amount`、
`timezone.localdate`（签到链路）指 `views_checkin`；`get_platform_wallet`、`EscortSchedule`、
`pass_purchase_data`、`ProviderPassPurchase` 指 `views_escort`。

**新增守卫**（`TestUsersViewsSplit`）：`users/views.py` 不得有类定义、4 个领域模块每个类必须
在 `users.views` 重新导出、行数 ≤120。旧式错误体基线按新文件重排（总数 1728 不变：
auth 2 / profile 39 / escort 30 / checkin 14，原 `users/views.py: 85` 移除）。

**验证**：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| `users`+`chat`+`engagement` | 1084 | 100F+23E，名称与基线逐条相同 |
| `stores` | 760 | 26F+25E，名称与基线逐条相同 |
| `wallet` | 823 | 13F+28E，名称与基线逐条相同 |
| `console` | 713 | 9F+10E，名称与基线逐条相同 |
| 守卫 | 19 | `OK` |
| `ruff check .` / `manage check` | — | 无问题 |

> 记一笔教训：第 13 轮做 `stores` 对照时基线的结果文件其实没有生成（`comm` 对着不存在的文件
> 也会「无差异」），那一条「逐条一致」当时不成立；第 14 轮重新跑了同一组用例才真正对上。

### 第 15 轮：视图模块的依赖提到顶部，函数内 import 从 571 处降到 305 处

第 11–14 轮拆完之后，视图模块里还留着大量函数内 `import`（拆开前 `console/views.py` 422 处）。
这一轮把能提的提到文件顶部，能提的判据是「提上去以后模块仍能独立导入，且没有同名不同源」：

| 模块 | 函数内 import |
| --- | --- |
| `console/views_catalog.py` | 15 → 0 |
| `console/views_dashboard.py` | 13 → 0 |
| `console/views_engagement.py` | 33 → 0 |
| `console/views_growth.py` | 32 → 0 |
| `console/views_wallet.py` | 104 → 0 |
| `users/views_auth.py` | 1 → 0 |
| `users/views_checkin.py` | 17 → 0 |
| `users/views_escort.py` | 23 → 0 |
| `users/views_profile.py` | 28 → 0 |
| `console/views_orders.py` | 258（不动） |
| `console/views_people.py` | 47（不动） |

一共 266 处提到顶部（含原本就在顶部的 import 一并去重合并）。

**两个模块没提，原因记在这里**：

- `console/views_orders.py`：同名不同源大量存在——`preview`、`apply`、`options`、
  `record_locked`、`request_key`、`verify_payment_shares` 分别从不同模块导入、给不同方法用，
  提到顶部会互相覆盖（`ruff` 报 F811/F823，其中 `preview` 直接变成 F823 引用未赋值）。
  要提得先给这些替身改名字，属于下一步的活。
- `console/views_people.py`：`console/test_closure_new_activity.py` 打的是源模块
  `console.closure_recharge_accounts.account_create_closure_refusal`，靠的正是函数内导入的
  延迟绑定；提到顶部后替身失效，两个用例失败。按 ADR 0008，正确做法是打消费方，但这块
  打桩面还没盘完，本轮先不动。

**顺手抓到的一个真问题**：`users/views_escort.py` 里既有模块级 `from stores.conf import
settings`（这是 `StoreSettings()`，会按门店取集成配置），又有一个函数内 `from django.conf
import settings`。两个同名对象，提到顶部会互相覆盖。已把后者改名为 `django_settings`，并在
`_income_stats` 里只改这一处引用——不这么改，钱包开关会读到门店配置对象而不是 Django 设置。

**连带改动**：`wallet/test_store_card_product.py` 的打桩从
`wallet.recharge_posting.post_recharge_assets` 改成 `console.views_wallet.post_recharge_assets`
（消费者查名处）。

**防回归**：`config/test_architecture_baseline.py` 新增 `TestViewModuleImports`，按模块记下函数内
import 的当前上限（如 `console/views_orders.py: 258`），只许减少不许增加；提到顶部的模块上限
是 0。守卫总数 20。

**约定**：见 [ADR 0008](decisions/0008-view-module-imports.md)——视图模块依赖写顶部；测试打桩
打在消费方模块，不打源模块。

**验证**：

| 范围 | 用例 | 结果 |
| --- | --- | --- |
| `console` | 713 | 9F+10E，名称与基线逐条相同 |
| `wallet` | 823 | 13F+28E，名称与基线逐条相同 |
| `stores` | 760 | 26F+25E，名称与基线逐条相同 |
| `users`+`chat`+`engagement` | 1084 | 100F+23E，名称与基线逐条相同 |
| `orders` | 3647 | 619F+199E，名称与基线逐条相同 |
| `ruff check .` / `manage check` | — | 无问题 |

### 第 16 轮：`console/views_orders.py` 的函数内 import 从 258 处降到 15 处

第 15 轮把六个模块的函数内 import 清零，剩下 `console/views_orders.py` 258 处没动。这一轮用
脚本（`services/backend/hoist_tmp.py`，用完即删）把它降到 15 处，删掉 236 行函数内 import。

做法：

- 函数内 import 与顶层同源：直接删掉那条，函数体引用不用改；
- 函数内 import 顶层没有的：提到顶层，函数体引用不用改；
- **同一函数里同名不同源**（`transfer()` 的 `record_locked` 来自
  `orders.transfer_limit` 和 `orders.ordinary_post_refund_transfer`；`dispatch_quote()` 的
  `parse_funding_selection`、`single_grab_enabled` 等）：**整条保留，不上提**。函数内 import
  在运行时才绑定，静态分析看不出实际走哪个分支，上提或按「名字+来源」全局改名都会改变运行语义
  （试过：`transfer()` 里 `record_locked` 用错模块，运行时 `TypeError: ... unexpected keyword
  argument 'terminated_segment'`）。

**留下的 15 处**就是上面这类同名不同源的 import，共 6 个函数（`get_queryset`、`dispatch_quote`、
`transfer`、`_quick_dispatch`、`refund_preview` 等）。要彻底清掉得先把这些函数拆小或把本地变量
改名，那是另一轮的事。

**连带改动（测试打桩从源模块改到消费方，见 ADR 0008）**：

- `console/test_dispatch_discount_api.py`：`orders.discount_selection.lock_selected_discount` →
  `console.views_orders.lock_selected_discount`；
- `orders/tests/test_room_transfer_confirmation.py`：`orders.room_completion_review.invalidate_for_transfer_locked`
  → `console.views_orders.invalidate_for_transfer_locked`；
- `orders/tests/test_segment_settlement_credit.py`：`orders.segment_native_wallet.prepare` →
  `console.views_orders.prepare`；
- `orders/tests/test_points_transfer_revision.py`：`orders.points_transfer_revision.record_latest_revision_locked`
  → `console.views_orders.record_latest_revision_locked`。

**验证**：

| 范围 | 用例数 | 结果 |
| --- | --- | --- |
| `console` | 713 | 9F+10E，名称与基线逐条相同 |
| `orders` | 3647 | 619F+199E，名称与基线逐条相同 |
| 上面 4 个模块单独复跑 | 75 | 全过 |
| `ruff check .` / `manage check` | — | 无问题 |

中间踩过的坑记两条，免得下一轮重犯：把「同一函数里既 import 又赋值」的本地变量一起改名会
`F823 Local variable referenced before assignment`；别名只能改写 `ast.Name` 的读取位置，赋值
左边不能动。

### 第 17 轮：`orders/views.py` 的函数内 import 从 273 处降到 4 处

沿用第 16 轮的脚本和规则（`hoist_tmp.py` 临时脚本，用完删除）：

- 顶层没有的：提到顶部，函数体不动（226 条）；
- 与顶层同源的：删掉函数内那条；
- **顶层已有同名但不同源**：函数内那条保留。这一条是踩出来的——第一版直接跳过插入、把函数内
  的删了，引用就指到顶层另一个模块的同名对象上，`orders.tests.test_release_flow` 里下单直接
  报 `门店会员规则尚未配置`（400）。保留之后恢复正常。
- **同一函数里同名不同源**（`_post_impl` 的 `verify_payment_shares`）：整条保留；
- **同名还在函数里被赋值或作参数**（`checkout_entitlement` 这类）：保留，否则 `F823`。

剩 4 处，就是上面三类保留下来的。

**验证**：

| 范围 | 用例数 | 结果 |
| --- | --- | --- |
| `orders.tests.test_points_transfer_revision` + `test_room_transfer_confirmation` + `test_segment_settlement_credit` | 44 | 全过（9 skip） |
| `orders.tests.test_grab_team_flow` + `test_discount_purchase_api` + `test_points_checkout_integration` + `test_group_dispatch`（改完打桩后） | 117 | 全过（36 skip） |
| `orders` 全量 | 3647 | 619F+199E，名称与基线逐条相同 |
| `ruff check .` / `manage check` | — | 无问题 |

注意：`orders/tests/test_release_flow.py` 的多数用例在基线里本来就有失败（`门店会员规则尚未配置`），
做模块级冒烟对比时要先查基线名单，别当成自己的回归。

### 第 18 轮：`console/views_people.py` 的函数内 import 清零

第 15 轮留下 47 处没动，卡在一个测试上：`console/test_closure_new_activity.py` 打的是源模块
`console.closure_recharge_accounts.account_create_closure_refusal`，靠视图里的延迟 import 才生效。
按 ADR 0008 把两处打桩改到消费方 `console.views_people.account_create_closure_refusal`，然后照
第 16 轮的脚本上提：43 条进顶部、删 49 行，函数内 import 归零。

**验证**：`console` 713 用例 9F+10E，与基线逐条相同；守卫上限 47→0。

### 第 17 轮的补记：视图 import 上提会「吃掉」按源模块打的桩

第 17 轮跑完整 `orders` 全量时冒出 8 条新失败，全部是同一类：测试按**源模块**打桩
（`patch('orders.grab_pool_snapshot.initialize_entry')`、`patch('orders.discount_selection.lock_selected_discount')`、
`patch('orders.points_service_payment.record_locked')`），而 `orders/views.py` 现在在文件顶部就把
这些函数绑到自己的命名空间，源模块上的补丁到不了视图。改成打 `orders.views.<名字>` 后，
4 个模块 117 用例全过。

教训：**每轮视图 import 上提之后，要扫一遍该端测试里对源模块的打桩**。扫描办法是按
「补丁指向的名字是否出现在视图模块顶层」逐个比对，只看补丁列表不看名字来源会漏。

### 第 20 轮：`orders/views.py` 暂不拆，并把剩余池子清点一遍

`orders/views.py`（3916 行、31 个类）是唯一还没拆的大视图文件。这轮先做只读盘点：

- 测试按 `orders.views.<名字>` 打的桩共 **55 处、17 个名字**，分布在 33 个文件；
  其中 `_schedule_auto_cancel` 14 处、`notify_order_update` 8 处、`ensure_provider_dispatch_locks` 6 处。
- 更麻烦的是扇出：`notify_order_update` 被 **9 个视图类**调用、`ensure_provider_dispatch_locks`
  被 5 个类调用。按领域拆开后，同一个名字会在三四个模块里各有一份绑定，
  一处 `patch('orders.views.notify_order_update')` 只能拦住其中一个模块，
  其余模块照常发通知——测试会「通过但没验到」，这比拆文件本身危险。
- 结论：**暂不拆**，记为待确认。要拆必须先决定打桩口径（改成按模块显式打桩，或改用可注入的通知端口），
  这是测试策略决定，不是纯搬家。证据见上，记进任务池 A-05。

**全量回归**：`manage.py test`（`config.test_settings`，含双店库）在分支上 7458 用例、779F+332E，
基线工作树同样的跑法 7388 用例、778F+331E。多出的 70 个用例正是各轮新增的防回归守卫；
失败名单逐条比对只多 2 条，都是「打桩还指向源模块」：

- `stores/test_business_certificates.py` 把 `patch('orders.financial_lock.lock_order_money')` 改成 `patch('orders.views.lock_order_money')`——第 17 轮把这个函数提到了 `orders/views.py` 顶部；
- `stores/test_license_consumption_points.py` 把 `patch('engagement.services.confirm_gift_vip_consumption')` 改成 `patch('orders.views.confirm_gift_vip_consumption')`——同一原因。

改完两个模块 56 用例全过，再跑全量：**7458 用例、778F+331E，失败名单与基线 1109 条逐条相同（多 0、少 0）**。这类问题正是 ADR 0008 说的「import 上提把打桩变成静默失效」，
以后每轮上提 import 都要在全量回归里核失败名单，不能只看 app 级数量。

同轮其它池子的复查结论：

- **A-14 重复函数体已收敛**：按 AST 归一化后扫全后端，≥5 条语句的重复函数体只剩 1 组
  （`orders/management/commands/seed_stage_test_data.py::_seed_status_logs` 与
  `reset_and_seed.py::_seed_status_logs`），是两条开发期造数命令里的同一段，属于可删的重复，
  但造数命令不进生产、合并收益极低，保留并记在这里。
- **A-03 反向依赖**仍在：`common/compliance.py`、`common/catalog_images.py`、`common/rich_text.py`、
  `common/logging_utils.py` 在函数内 import `stores.context.current_store` 等业务对象。
  它们都是惰性 import（不在模块顶部），拆掉要引入「门店上下文」的注册钩子，
  按 Deletion Test 这层间接是为规则而规则，暂不改，保留为已知偏离。

### 第 19 轮：`orders/serializers.py` 按用途拆成四个模块

1799 行的 `orders/serializers.py` 里 9 个序列化器，`OrderSerializer` 一个类就 1142 行，订单读、
下单、评价三类字段挤在一起。拆成：

| 模块 | 内容 | 行数 |
| --- | --- | --- |
| `orders/serializers_catalog.py` | 服务项目两个序列化器 | 214 |
| `orders/serializers_orders.py` | 订单读：列表/详情、期望服务与报价、`reservation_origin` | 1818 |
| `orders/serializers_create.py` | 下单序列化器 | 312 |
| `orders/serializers_evaluations.py` | 评价两个序列化器 | 118 |
| `orders/serializers.py` | 门面，只 re-export + `__all__` | 30 |

跨模块引用单向：`serializers_orders` → `serializers_catalog`，`serializers_create` → `serializers_orders`。
守卫 `TestOrdersSerializersSplit`（门面无类定义、每个序列化器都能从门面拿到同一对象、门面 ≤120 行），
守卫总数 23。

**踩到的坑**：`orders/tests/test_dispatch_route.py` 6 处 `patch('orders.serializers.timezone.now')`，
拆分后 `timezone` 在 `serializers_orders` 里，打桩要跟着改到 `orders.serializers_orders.timezone.now`，
否则 `AttributeError: module 'orders.serializers' has no attribute 'timezone'`。

**验证**：`orders` 3647 用例 619F+199E，与基线逐条相同；架构守卫 23 项通过；`ruff check`、`manage check` 无问题。

### 第 21 轮：旧错误体 2047 处清零，状态码与业务码一致

**改了什么**：`Response({'code': N, 'msg': ...})` 和 `json_response(..., status)` 这类手写错误体，
全部改走 `common.api_envelope`：需要前端按业务码分支的用 `error_response(status, 'CODE', msg)`，
其余用 `error_from_status(status, msg)`（业务码按 HTTP 状态给缺省名）。成功体 `code: 0` 不动。

**顺手修掉的错误**：原先大量接口返回 HTTP 200 + body 4xx（或状态与 body 对不上），
网关、监控和第三方 SDK 看到的状态是错的；迁移后两者一致。前端 `shared/src/client.ts`
本来就按 `!response.ok || body.code !== 0` 判错，行为不变，对外状态变正确。

**分五批**：

| 提交 | 范围 | 处数 |
| --- | --- | --- |
| `749a0927` | announcements、audition、chat、club_accounts、common、coupons、engagement、site_messages、support | 114 |
| `7fc649c8` | users、wallet | 281 |
| `c8a093ae` | stores | 334 |
| `4e463e56` | console | 482 |
| `7034b482` | orders（含 17 处带 errorCode 但漏 status 的外壳）+ 其余漏 status 外壳 | 836 |

**守卫**：`scripts/check_canonical_envelope.py` 增加「`code`+`msg` 缺 `errorCode`」检查
（成功体除外），基线从 60 处降到 0；以后再手写旧错误体直接失败。

**踩到的坑**：AST 的 `col_offset` 是按 UTF-8 字节算的，迁移脚本按字符切会让含中文的行错位；
`console.exceptions` 的 DRF 统一异常处理不能给普通校验错误自动补 `errorCode`——仓库里有用例
明确断言「非业务异常不带 errorCode」，否则前端会把通用 `CONFLICT` 当成业务码分支。

**验证**：每批跑该应用用例并对比 `scripts/known-failing-tests.txt`；orders 全量 784 项失败/错误里，
775 项在基线内，9 项是旧契约断言（状态 200→409/400、整字典比对缺 errorCode），已改断言并重跑通过。
`ruff check`、`manage.py check`、守卫报告（0 处）通过。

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
