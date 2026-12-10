import assert from "node:assert/strict"
import test from "node:test"
import { completedNegotiationMarker, matchesPreciseNegotiationReceipt, nativeRefundAmounts, negotiationExecutionPayload, reserveNegotiationIntent } from "./negotiation-receipt.ts"

const intent = { proposal_id: 5, client_request_id: "original-negotiation", refund_units: 100, coin_units_per_coin: 100 }
const result = { status: "COMPLETED", ...intent, order_id: 8 }
const pointsOnly = { ...result, refund_equivalent_units: 100, refund_coin_units: 0, refund_points_hundredths: 500,
  customer_transaction_id: null, wallet_refund_amount: 0, wallet_coin_units_per_coin: 100, points_ledger_id: 19 }

void test("a precise points-only result proves the original refund without a wallet transaction", () => {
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

void test("a previously supported precise cash receipt still needs a positive original transaction", () => {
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

void test("native mixed receipts must prove both of the exact assets saved from the original proposal", () => {
  const saved = {...intent, refund_units: 200, native_points_refund: {refund_coin_units: 100, refund_points_hundredths: 1333}}
  const mixed = { ...result, refund_units: 200, refund_equivalent_units: 200, refund_coin_units: 100,
    refund_points_hundredths: 1333, wallet_refund_amount: 100, wallet_coin_units_per_coin: 100,
    customer_transaction_id: 12, points_ledger_id: 19 }
  assert.equal(matchesPreciseNegotiationReceipt(mixed, saved, 8), true)
  for (const changed of [{points_ledger_id: undefined}, {points_ledger_id: null}, {points_ledger_id: 0},
    {refund_points_hundredths: 1332}, {refund_coin_units: 99, wallet_refund_amount: 99}]) {
    assert.equal(matchesPreciseNegotiationReceipt({...mixed, ...changed}, saved, 8), false)
  }
  assert.equal(matchesPreciseNegotiationReceipt({...mixed, refund_coin_units: 0, wallet_refund_amount: 0,
    customer_transaction_id: null}, saved, 8), false)
  const pure = {...intent, native_points_refund: {refund_coin_units: 0, refund_points_hundredths: 500}}
  assert.equal(matchesPreciseNegotiationReceipt(pointsOnly, pure, 8), true)
  assert.equal(matchesPreciseNegotiationReceipt({...pointsOnly, refund_points_hundredths: 501}, pure, 8), false)
  const cashOnly = {...saved, native_points_refund: {refund_coin_units: 100, refund_points_hundredths: 0}}
  assert.equal(matchesPreciseNegotiationReceipt({...mixed, refund_points_hundredths: 0, points_ledger_id: null}, cashOnly, 8), true)
  assert.equal(matchesPreciseNegotiationReceipt({...mixed, refund_points_hundredths: 0}, cashOnly, 8), false)
})

void test("a new native execution repeats the originally signed amount and reads with the original identifiers", () => {
  const original = {proposal_id: 5, client_request_id: "original-negotiation"}
  const amounts = {refund_coin_units: 100, refund_points_hundredths: 1333}
  assert.deepEqual(nativeRefundAmounts(amounts, 200), amounts)
  for (const invalid of [{...amounts, refund_coin_units: 201}, {...amounts, refund_points_hundredths: -1},
    {refund_coin_units: 0, refund_points_hundredths: 0}, {refund_coin_units: 100}, null]) {
    assert.equal(nativeRefundAmounts(invalid, 200), null)
  }
  const saved = {...intent, refund_units: 200, native_points_refund: amounts}
  assert.deepEqual(negotiationExecutionPayload(saved, "GET"), original)
  assert.deepEqual(negotiationExecutionPayload(saved, "POST"), {...original, refund_units: 200, coin_units_per_coin: 100})
  assert.deepEqual(negotiationExecutionPayload(intent, "POST"), original)
})

void test("initial confirmation cannot replace the original request already saved in another tab", () => {
  const data = new Map<string, string>()
  const storage = {getItem: (key: string) => data.get(key) ?? null, setItem: (key: string, value: string) => data.set(key, value)}
  const first = {...intent, native_points_refund: {refund_coin_units: 50, refund_points_hundredths: 666}}
  const second = {...first, client_request_id: "second-tab", native_points_refund: {...first.native_points_refund, refund_coin_units: 60}}
  assert.equal(reserveNegotiationIntent(storage, "same-case", first), "saved")
  assert.equal(reserveNegotiationIntent(storage, "same-case", second), "pending")
  assert.deepEqual(JSON.parse(data.get("same-case")!), first)
  data.set("broken-case", "malformed original")
  assert.equal(reserveNegotiationIntent(storage, "broken-case", first), "pending")
  assert.equal(data.get("broken-case"), "malformed original")
  data.delete("same-case")
  const completed = completedNegotiationMarker(first.proposal_id)
  assert.equal(reserveNegotiationIntent(storage, "same-case", second, completed), "completed")
  assert.equal(storage.getItem("same-case"), null)
  assert.equal(reserveNegotiationIntent(storage, "same-case", {...second, proposal_id: 6}, completed), "saved")
})
