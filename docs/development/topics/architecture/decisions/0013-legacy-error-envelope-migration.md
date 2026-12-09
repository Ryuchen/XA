# ADR 0013：旧错误体分批迁移，状态码与业务码一致

- 状态：已采纳
- 日期：2026-12-09

## 背景

历史上错误响应存在两种写法：

1. `Response({'code': 400, 'msg': ...})`，不传 HTTP 状态，或传了别的值；
2. `json_response({'code': 404, ...}, 404)` 这类“外壳函数 + 手写 body”。

结果是同一种错误，有时 HTTP 200 + body 4xx，有时 HTTP 4xx + body 4xx。前端 `shared/src/client.ts`
本来就按 `!response.ok || body.code !== 0` 判错，所以第 1 种是“碰巧能用”，但网关、监控、SDK 和
代理层看到的状态码是错的，跨端契约也不一致。

## 决策

1. 全部错误体改走 `error_response()` / `fail()` / `error_from_status()`；成功体保持 `{"code": 0, ...}`。
2. HTTP 状态码必须与 body 的 `code` 一致；`errorCode` 是业务码，按前端真正需要分支的接口显式传，
   其余接口用 `error_from_status()` 按 HTTP 状态给缺省名（`BAD_REQUEST`、`CONFLICT` 等）。
3. 迁移按应用分批，每批改完即跑该应用的用例，与 `scripts/known-failing-tests.txt` 逐条对比；
   新出现的失败必须是“旧契约断言”，改断言并在提交信息里写明。
4. 守卫 `scripts/check_canonical_envelope.py` 增加“`code`+`msg` 缺 `errorCode`”的旧错误体检查，
   成功体（`code` 为常量 0）除外；基线清零后，任何新写的旧错误体直接失败。

## 被否决的方案

- 为每个旧接口另编一个业务码：2047 处错误体大多前端不按码分支，硬编会让码表失去意义，也把迁移成本
  从“改写法”变成“改契约”，需要产品逐条确认。
- 只改写法、不修状态码：那样 HTTP 200 + body 4xx 的接口仍然误导调用方，等于把错误留在原地。

## 一致性规则

- 新接口写错误一律 `error_response(status, 'BUSINESS_CODE', '给用户看的话')`；不需要前端分支的用
  `error_from_status(status, '给用户看的话')`。
- 测试断言状态码与 body 的 `code` 相同；不再写 `(200, 409)` 这种组合。
- 前端按 `errorCode` 分支的接口清单见 `fronted/shared/src/client.ts` 与各页面；迁移中已确认的码：
  `REFUND_PLAN_CHANGED`、`FUND_RESULT_UNAVAILABLE`、`WALLET_UNIT_CHANGED`、`WITHDRAW_*`、
  `DEPOSIT_REFUND_REFUSED`、`REFUND_REQUEST_CONFLICT`、`CHECKIN_DATE_CHANGED` 等。
