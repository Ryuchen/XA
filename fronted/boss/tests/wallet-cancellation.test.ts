import assert from "node:assert/strict"
import test from "node:test"
import { matchesWalletCancellation } from "../src/business/wallet-cancellation"

const legacyResult = {
  id: 17,
  status: "CANCELLED",
  payment_status: "REFUNDED",
  client_request_id: "cancel-original",
  amount: 10000,
  wallet_credit: { amount: 10000, coin_units_per_coin: 10, transaction_id: 23 },
}

test("普通取消按各自原单位核对已退本金", () => {
  assert.equal(matchesWalletCancellation(legacyResult, 17, "cancel-original"), true)
  assert.equal(matchesWalletCancellation({
    ...legacyResult,
    coin_units_per_coin: 100,
    amount: 100000,
    wallet_credit: { amount: 100000, coin_units_per_coin: 100, transaction_id: 24 },
  }, 17, "cancel-original"), true)
  assert.equal(matchesWalletCancellation({
    ...legacyResult,
    wallet_credit: { amount: 100000, coin_units_per_coin: 100, transaction_id: 24 },
  }, 17, "cancel-original"), true)
})

test("其他原号及缺失的真实退款凭证保留原取消请求", () => {
  assert.equal(matchesWalletCancellation(legacyResult, 18, "cancel-original"), false)
  assert.equal(matchesWalletCancellation(legacyResult, 17, "cancel-other"), false)
  for (const changed of [
    { payment_status: "PAID" },
    { coin_units_per_coin: null },
    { wallet_credit: null },
    { wallet_credit: { amount: 10000, coin_units_per_coin: 10, transaction_id: 0 } },
    { wallet_credit: { amount: 9999, coin_units_per_coin: 10, transaction_id: 23 } },
  ]) assert.equal(matchesWalletCancellation({ ...legacyResult, ...changed }, 17, "cancel-original"), false)
})
