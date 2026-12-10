import assert from "node:assert/strict"
import test from "node:test"
import { matchesStaffWalletCancellation } from "./order-cancellation"

const payload = { reason: "确认取消待接单", client_request_id: "staff-cancel-1" }
const refund = { id: 33, amount: 10000, client_request_id: payload.client_request_id }
const result = {
  id: 19, status: "CANCELLED", payment_status: "REFUNDED", amount: 10000, cancel_reason: payload.reason,
  refund_summary: { id: refund.id, amount: refund.amount, records: [refund] },
}

void test("客服可按原单位恢复已退款的取消请求", () => {
  assert.equal(matchesStaffWalletCancellation(result, 19, payload), true)
  assert.equal(matchesStaffWalletCancellation({
    ...result, amount: 100000, coin_units_per_coin: 100,
    refund_summary: { id: refund.id, amount: 100000, records: [{ ...refund, amount: 100000 }] },
  }, 19, payload), true)
})

void test("客服取消的退款证明须匹配原请求、原因和原订单", () => {
  assert.equal(matchesStaffWalletCancellation(result, 18, payload), false)
  assert.equal(matchesStaffWalletCancellation(result, 19, { ...payload, reason: "其他原因" }), false)
  assert.equal(matchesStaffWalletCancellation(result, 19, { ...payload, client_request_id: "other-request" }), false)
  for (const changed of [
    { status: "PENDING" },
    { payment_status: "PAID" },
    { refund_summary: null },
    { refund_summary: { ...result.refund_summary, records: [refund, refund] } },
    { refund_summary: { ...result.refund_summary, amount: 9999 } },
  ]) assert.equal(matchesStaffWalletCancellation({ ...result, ...changed }, 19, payload), false)
})
