# ADR 0001：结构化摘要只走 `common.canonical_json`

日期：2026-12-07
状态：已采纳
相关：[架构治理地图](../README.md) · 任务 A-02、A-11

## 背景

「把一个结构化对象变成规范 JSON，再取 sha256 作为凭证指纹」这件事，在本仓库出现过 **67 种写法、106 个手写点、跨 100 个文件**。

典型形态：

```python
hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
```

这些摘要不是日志，是**凭证**：退款幂等、结算快照、撤单回执、支付凭证都用它比对历史记录。一旦某个文件的写法与别人不同，同一笔业务在两条路径上算出的指纹就不相等，表现为「重复提交被判成新请求」或「历史凭证核对不上」，而且**没有任何报错**——只是数值不同。

真实发生过的风险点：

- `sort_keys` 漏写（`json.dumps` 默认 `False`）；
- `separators` 漏写（默认 `(', ', ': ')`，带空格，与紧凑形式不同字节）；
- `ensure_ascii` 在含中文时翻成 `False`，摘要直接换值；
- 换个文件重写一遍，就多一套「标准」，改口径时要满仓库找。

## 决策

1. **唯一实现**：`services/backend/common/canonical_json.py`，对外两个入口：
   - `canonical_json(payload, ...)` → 规范 JSON 文本
   - `digest(payload, ...)` → 规范 JSON 的 sha256 十六进制摘要（生产代码默认入口）

   另有三个「意图指纹」用 `digest(payload, sorted_keys=False, ascii_safe=False)`：`wallet/adjustment_receipts.py`、`orders/precise_prestart_handoff.py`、`orders/reservation_clock.py`。它们不排序且中文直出，因此**不能**换用默认形式，关键字必须留着。

   曾一度提供 `response_digest(payload)` 包装这组关键字，后来删掉：这三个调用点算的是「意图/请求指纹」，不是响应体摘要，名字对不上，而且多一层转发没有封装任何复杂性。
2. **显式关键字**：`sorted_keys` / `ascii_safe` / `compact` / `stringify_unknown` / `allow_nan`，每个都能表达一种历史写法，且**默认值与 `json.dumps` 不同**（后者的 `sort_keys` 默认 `False`、分隔符默认带空格）。默认取「规范形式」：`sorted_keys=True`、`ascii_safe=True`、`compact=True`。
3. **字节兼容是硬约束**：`common/test_canonical_json.py` 对每种历史写法逐条比对「本模块输出」与「原来那行手写写法输出」，覆盖纯 ASCII、含中文、嵌套字典、列表、Decimal、NaN 六类 payload。改动默认值必须先让这个测试失败，等于强制评审。
4. **机器守卫**：`scripts/check_canonical_digests.py` 扫描非测试、非迁移代码，出现新的手写 `sha256(json.dumps(...))` 即 CI 失败。

## 被否决的方案

| 方案 | 否决理由 |
| --- | --- |
| 只改默认值，让 `json.dumps` 与 `digest` 默认一致 | 做不到：`json.dumps` 的默认是宽松分隔符与不排序，改成一致会把 42 处规范摘要全部换值 |
| 统一迁移到 `sort_keys=True` 而不保留 `ensure_ascii=False` 分支 | 含中文的凭证摘要会全部换值，历史记录无法核对 |
| 为 `ensure_ascii=False` 单独包一层 `response_digest` | 只会被三个「意图指纹」调用，名字语义不符，属于多余转发层 |
| 只建新模块，保留旧调用方 | 违反 Deletion over Accumulation，两套标准长期并存 |
| 把 14 处非 `json.dumps` 机制（文件哈希、`salted_hmac` OTP、DER 公钥哈希、流式哈希）一起合并 | 语义不同，合并会让「摘要」这个概念承担互不相关的职责 |

## 后果

**好的方面**

- 改摘要口径只动一个文件；等价性测试与守卫把「静默换值」变成「测试失败」。
- 新增凭证代码时不用再纠结关键字，直接 `digest(payload)`。
- `sorted_keys=False` / `ascii_safe=False` / `compact=False` 这些历史变体有了名字，评审时一眼看出「这里为什么不用规范形式」。

**要接受的约束**

- 生产代码里不允许再出现 `hashlib.sha256(json.dumps(...))`。需要新的摘要形态（例如换哈希算法）时，改 `canonical_json.py` 并补等价性用例，而不是就地手写。
- 函数名 `digest` 与常见局部变量重名。已在 28 个文件里用 `digest as compute_digest` 别名解决；后续若再撞名，`ruff` 的 `F811`/`F823` 会直接报错，不会静默遮蔽。
- 测试文件**故意保留**字面量写法，作为独立参照物；守卫对测试文件豁免。

## 一致性规则（评审用）

1. 生产代码出现 `sha256(json.dumps(` / `sha1(` / `md5(` 包裹 `json.dumps` → 打回。
2. 需要非默认字节形态时，必须写明关键字并加注释说明与哪批历史凭证对应。
3. `canonical_json.py` 的任何默认值变更，必须同时更新等价性测试并在本 ADR 追加一行变更记录。