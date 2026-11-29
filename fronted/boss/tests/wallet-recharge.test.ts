import assert from "node:assert/strict"
import test from "node:test"
import {
  acceptRecharge,
  armCashier,
  decodeRechargeMarker,
  encodeRechargeMarker,
  rechargeFen,
  reserveCashier,
  resumeCheckout,
  returnCashier,
  terminalRecharge,
} from "../src/business/wallet-recharge-state.ts"

const attempt = { client_request_id: "wx-00000000-0000-4000-a000-000000000001", amount_fen: 123, id: 5 }

test("the cashier accepts exact positive RMB fen within the backend limit", () => {
  assert.equal(rechargeFen("1.23"), 123)
  assert.equal(rechargeFen("0.01"), 1)
  assert.equal(rechargeFen("21474836.47"), 2_147_483_647)
  for (const amount of ["0", ".01", "1.231", "1e2", "-1", "21474836.48"]) {
    assert.equal(rechargeFen(amount), 0)
  }
})

test("a cashier claim rejects another tab and stale prepay after recovery or settlement", () => {
  assert.deepEqual(armCashier(null, "one"), { id: "ready:one", value: true })
  const open = reserveCashier("ready:one", "one")
  assert.deepEqual(open, { id: "open:one", value: true })
  assert.equal(reserveCashier(open.id, "one").value, false)
  assert.equal(armCashier(open.id, "two").value, false)
  assert.equal(armCashier(open.id, "two", "open:other").value, false)
  const resumed = armCashier(open.id, "two", "open:one")
  assert.equal(reserveCashier(resumed.id, "one").value, false)
  const newOpen = reserveCashier(resumed.id, "two")
  assert.equal(returnCashier(newOpen.id, "one").id, "open:two")
  const returned = returnCashier(newOpen.id, "two").id
  assert.equal(returned, "returned:two")
  assert.equal(armCashier(returned, "stale").value, false)
  assert.equal(armCashier(returned, "three", "returned:two").value, true)
  assert.equal(armCashier("final", "three").value, false)
  assert.equal(reserveCashier("final", "two").value, false)
})

test("a lost reply preserves the original request and a known id cannot be changed", () => {
  const start = { ...attempt, id: undefined }
  assert.deepEqual(decodeRechargeMarker(encodeRechargeMarker(start)), start)
  assert.deepEqual(decodeRechargeMarker(encodeRechargeMarker(attempt)), attempt)
  assert.throws(() => decodeRechargeMarker("invalid"))
  assert.deepEqual(acceptRecharge(start, attempt), attempt)
  assert.throws(() => acceptRecharge(attempt, { ...attempt, id: 6 }))
  assert.throws(() => acceptRecharge(attempt, { ...attempt, amount_fen: 124 }))
})

test("only verified retry states allow another cashier request and only terminal results release it", () => {
  for (const status of ["UNSUBMITTED", "UNPAID", "RETRYABLE"] as const) {
    assert.equal(resumeCheckout(status), true)
    assert.equal(terminalRecharge(status), false)
  }
  for (const status of ["PENDING", "PAYABLE", "AWAITING_STAFF"] as const) {
    assert.equal(resumeCheckout(status), false)
    assert.equal(terminalRecharge(status), false)
  }
  for (const status of ["POSTED", "REFUNDED", "CLOSED"] as const) {
    assert.equal(terminalRecharge(status), true)
  }
})
