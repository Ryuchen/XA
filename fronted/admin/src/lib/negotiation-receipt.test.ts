import assert from "node:assert/strict"
import test from "node:test"
import { matchesPreciseNegotiationReceipt } from "./negotiation-receipt.ts"

const intent = { proposal_id: 5, client_request_id: "original-negotiation", refund_units: 100, coin_units_per_coin: 100 }
const result = { status: "COMPLETED", ...intent, order_id: 8 }
const pointsOnly = { ...result, refund_equivalent_units: 100, refund_coin_units: 0, refund_points_hundredths: 500,
  customer_transaction_id: null, wallet_refund_amount: 0, wallet_coin_units_per_coin: 100, points_ledger_id: 19 }

test("a precise points-only result proves the original refund without a wallet transaction", () => {
  assert.equal(matchesPreciseNegotiationReceipt(pointsOnly, intent, 8), true)
  for (const changed of [{ points_ledger_id: 0 }, { refund_points_hundredths: 0 }, { wallet_refund_amount: 1 },
    { wallet_coin_units_per_coin: 10 }, { customer_transaction_id: undefined }, { refund_coin_units: 1 },
    { refund_equivalent_units: 200 }, { coin_units_per_coin: 10 }, { client_request_id: "other" }])
    assert.equal(matchesPreciseNegotiationReceipt({ ...pointsOnly, ...changed }, intent, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt(pointsOnly, intent, 9), false)
  assert.equal(matchesPreciseNegotiationReceipt(null, intent, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt({ ...pointsOnly, customer_transaction_id: 12 }, intent, 8), false)
  const saved = { ...intent, points_only_hundredths: 500 }
  assert.equal(matchesPreciseNegotiationReceipt(pointsOnly, saved, 8), true)
  assert.equal(matchesPreciseNegotiationReceipt({ ...pointsOnly, refund_points_hundredths: 100 }, saved, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt({ ...pointsOnly, customer_transaction_id: 12 }, saved, 8), false)
})

test("a previously supported precise cash receipt still needs a positive original transaction", () => {
  assert.equal(matchesPreciseNegotiationReceipt({ ...result, customer_transaction_id: 12 }, intent, 8), true)
  assert.equal(matchesPreciseNegotiationReceipt({ ...result, customer_transaction_id: 0 }, intent, 8), false)
  const cashIntent = { ...intent, points_only_hundredths: 0 }
  const ordinary = { ...result, customer_transaction_id: 12 }
  const native = { ...ordinary, refund_equivalent_units: 100, refund_coin_units: 70,
    wallet_refund_amount: 70, wallet_coin_units_per_coin: 100 }
  assert.equal(matchesPreciseNegotiationReceipt(ordinary, cashIntent, 8), true)
  assert.equal(matchesPreciseNegotiationReceipt(native, cashIntent, 8), true)
  assert.equal(matchesPreciseNegotiationReceipt(pointsOnly, cashIntent, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt({ ...native, wallet_refund_amount: 0 }, intent, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt({ ...native, wallet_coin_units_per_coin: 10 }, cashIntent, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt({ ...ordinary, refund_equivalent_units: 100 }, cashIntent, 8), false)
  assert.equal(matchesPreciseNegotiationReceipt({ ...native, wallet_refund_amount: 200, refund_coin_units: 200 }, cashIntent, 8), false)
})
