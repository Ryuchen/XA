import assert from "node:assert/strict"
import test from "node:test"
import { checkedRefundProgress, matchingRefundDraft, refundReason } from "../src/lib/platform-wechat-refund.ts"

const original = { receipt_id: 7, amount_fen: 123, merchant_refund_no: null, status: "READY" } as const

test("refund progress cannot claim success without matching receipt, fen and channel proof fields", () => {
  const paid = { ...original, status: "SUCCESS", merchant_refund_no: "RCF1", refunded_at: "2026-11-29T00:00:00Z" } as const
  assert.equal(checkedRefundProgress(original, paid).status, "SUCCESS")
  assert.throws(() => checkedRefundProgress(original, { ...paid, amount_fen: 124 }))
  assert.throws(() => checkedRefundProgress(original, { ...paid, receipt_id: 8 }))
  assert.throws(() => checkedRefundProgress(original, { ...paid, refunded_at: undefined }))
})

test("a saved instruction resumes only the same full cash and preceding closed refund", () => {
  const draft = { amount_fen: 123, previous: null, client_request_id: "wx-refund-local", reason: "原路退回" }
  assert.deepEqual(matchingRefundDraft(JSON.stringify(draft), original), draft)
  assert.equal(matchingRefundDraft(JSON.stringify(draft), { ...original, amount_fen: 124 }), null)
  assert.equal(matchingRefundDraft(JSON.stringify(draft), { ...original, status: "CLOSED", merchant_refund_no: "RCF0" }), null)
  assert.equal(refundReason("  原路退回  "), "原路退回")
  assert.equal(refundReason("退".repeat(27)), "")
})
