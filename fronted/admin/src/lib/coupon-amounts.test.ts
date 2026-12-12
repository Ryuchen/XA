import assert from "node:assert/strict"
import { test } from "node:test"
import { couponAmountDraft, couponAmountPayload } from "./coupon-amounts.ts"

void test("unchanged integer display does not rewrite a historical coupon threshold or cap", () => {
  const draft = couponAmountDraft({ id: 7, discount_type: "DIRECT", threshold: 570,
    max_discount: 199, amount: 490, coin_units_per_coin: 100 }, 100)
  assert.deepEqual([draft.threshold, draft.max_discount, draft.amount], [5, 1, 4])
  const unchanged = couponAmountPayload({ ...draft, name: "更名" }, draft, new Set())
  assert.equal(unchanged.threshold, undefined)
  assert.equal(unchanged.max_discount, undefined)
  assert.equal(unchanged.amount, undefined)
  assert.equal(unchanged.coin_units_per_coin, 100)
  assert.equal(couponAmountPayload({ ...draft, amount: 6 }, draft, new Set(["amount"])).amount, 600)
  assert.equal(couponAmountPayload(draft, draft, new Set(["amount"])).amount, 400)
})

void test("configuration requires a known book unit and exact whole-coin edits", () => {
  const draft = couponAmountDraft({ discount_type: "THRESHOLD", threshold: 0, amount: 0, max_discount: 0 }, 10)
  assert.equal(couponAmountPayload({ ...draft, threshold: 9, amount: 2 }, draft, new Set()).threshold, 90)
  assert.throws(() => couponAmountPayload({ ...draft, amount: "0.09" }, draft, new Set()), /整数店币/)
  assert.throws(() => couponAmountDraft({ ...draft, id: 7 }, 100), /金额单位待核对/)
})
