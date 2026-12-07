# 0002 统一 JSON 响应外壳

- 状态：已采用
- 日期：2026-12-08
- 相关任务：A-12、A-15

## 背景

三端拿到的每个响应都是同一个形状：`code`（业务结果码）、`errorCode`（机器可读的错误标识）、`msg`（给用户看的话），可选 `data`。这个形状本身没问题，问题是**它被手写了 326 次、散在 79 个文件里**。

同一段时间里还长出了几套平行的壳子：

- `_response(payload, status=200)`：5 份，只差一个有没有设 `Pragma`；
- `_error(error)`：3 份，把异常转成错误体；
- `fail(message, status, code=...)`：3 份，各自带一个模块默认码；
- `finalize_response` 重写：7 份，都只为加一行 `Cache-Control: no-store`。

这批重复不会让某个接口坏掉，但它让三类改动变得危险：

1. 要改错误体形状（比如加一个 `requestId` 方便客服对单据），得改 326 处，漏一处从外部看不出来；
2. 要确认某个接口是不是不回缓存，得逐个文件看它有没有自己写 `finalize_response`；
3. 新人（或 Agent）看到五套写法，会再写第六套，因为他不知道哪套是「标准」。

## 决策

`services/backend/common/api_envelope.py` 是响应外壳的唯一实现：

- `ERROR_KEYS = ('code', 'errorCode', 'msg')`——错误体的固定三件套；
- `error_response(status, error_code, message, **extra)`——错误响应，HTTP 状态与 `code` 同值；
- `error_payload(...)`——只要字典、不要响应对象的场合（如 WebSocket 推送）；
- `json_response(payload, status=200)`——普通 JSON 响应，统一加 `Cache-Control: no-store` + `Pragma: no-cache`；
- `fail(message, status=400, *, code)`——面向「校验不过就返回一句人话」的简写，`code` 必须显式给，不设默认；
- `NoStoreCacheMixin`——需要给整类视图压 `Cache-Control: no-store` 时混入，替代各自重写 `finalize_response`。

域内默认错误码（例如 H5 登录模块的 `WECHAT_H5_INVALID`）**保留为各模块自己的一行包装函数**，因为它表达的是「这个域的错误默认归哪一类」，不是响应外壳的职责；它内部的实现已经只有一处。

## 迁移方式

一次性 codemod（`/tmp` 下，不进仓库）只改**能证明等价**的形态：

```
Response({'code': S, 'errorCode': C, 'msg': M, **extra}, status=S)  →  error_response(S, C, M, **extra)
```

前置条件是 `'code'` 与 `status=` 的源码文本**完全相同**——只有这种才保证 HTTP 状态与业务码一致，换掉不改变任何对外行为。codemod 自带 `--verify`：改写后重新解析，逐个站点比对三元实参，数量与内容必须与改写前一一对应。

272 处 / 69 文件符合条件，全部迁移并验证通过。

**剩下 60 处 / 11 文件不符合**，原因是有意的：这些地方的 `code` 与 HTTP 状态不同（例如 `Response({'code': 409, ...}, status=200)`，用 payload 里的 `code` 表达业务结果，HTTP 仍是 200）。把它们统一成 `error_response` 会改对外契约，属于产品决策，不在本轮做。这 60 处进入基线文件 `scripts/canonical-envelope-baseline.json`，只许减不许增。

## 被否决的方案

**让 `error_response` 自己推断 HTTP 状态。** 不行。`code` 与 HTTP 状态不同是既有契约，推断会静默改掉 60 处接口的行为。

**给 `fail()` 保留默认错误码。** 不行。默认码是域概念，放在公共壳子里会让「这个错误属于哪一类」变得靠猜；显式传反而更清楚。

**把 `_response()` / `_fail()` 一律删掉。** 不行。它们里有两个是别的东西：`wallet/store_card_admin._response(request, data)` 带业务审计副作用，`console/referral_config._draft_payload()`（原名 `_response`）返回的是 dict 不是响应对象。名字像不等于语义相同，改名而不合并。

## 后果

- 改错误体形状只剩一处；改「哪些接口不回缓存」只剩 `json_response` 和 `NoStoreCacheMixin` 两个入口。
- `common/test_api_envelope.py` 钉住三件套形态、附加字段、缓存头、`fail()` 漏传 `code` 会抛 `TypeError`。
- `scripts/check_canonical_envelope.py` 进 CI：新增手写错误体或本地 `finalize_response` 会失败，基线内的 60 处只许减。
- 有意的行为差异一处：`stores/license_activation_views.py` 原来只设 `Cache-Control`，统一后多了 `Pragma: no-cache`。这是敏感接口，两个头都该有。

## 一致性规则

1. 错误响应用 `error_response()` / `fail()`，不要手写 `{'code', 'errorCode', 'msg'}`。
2. 普通 JSON 响应用 `json_response()`；敏感视图整类不回缓存用 `NoStoreCacheMixin`。
3. 新模块不要再定义自己的 `_response` / `finalize_response`。
4. 域内默认错误码写成模块内的一行包装，内部实现只许调 `common.api_envelope`。