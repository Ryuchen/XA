/// <reference types="node" />
import test from "node:test"
import assert from "node:assert/strict"
import { reportPayoutDisplay, reportSettlementLabel } from "./reports.ts"

void test("an exact zero settlement has a known outcome without an income posting", () => {
  const row = {
    status: "APPROVED",
    order_payment_status: "REFUNDED",
    settlement_status: "SETTLED",
    payout_amount: 0,
    coin_units_per_coin: 100,
    precise_income: { posted_income: 0, expected_income: 0, coin_units_per_coin: 100 },
  }

  assert.match(reportPayoutDisplay(row), /^已结算 0 /)
  assert.equal(reportSettlementLabel(row), "已结算（收益为 0）")
  const unverified = { ...row, settlement_status: "REVIEW" }
  assert.equal(reportSettlementLabel(unverified), "收益待核对")
  assert.equal(reportPayoutDisplay(unverified), "收益待核对")
  assert.equal(reportSettlementLabel({ ...row, precise_income: null }), "已退款，收益变动以钱包流水为准")
})
