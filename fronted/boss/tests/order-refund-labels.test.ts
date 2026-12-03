import assert from "node:assert/strict"
import { register } from "node:module"
import test from "node:test"

register("./alias-hooks.mjs", import.meta.url)
const { bossRefundLabels } = await import("../src/business/orders.tsx")

const hourlyOrder = {
  escort_mode: "DOUBLE",
  quantity_unit: "小时",
  reservation_origin: { id: 21, can_open: true },
  payment_status: "PARTIALLY_REFUNDED",
}
const unknownSummary = {
  amount: null,
  remaining_amount: null,
  records: [{ id: 7, amount: null, wallet_credit: null }],
}

function labels(order: Record<string, unknown>, refund: Record<string, unknown>) {
  const result = bossRefundLabels({ ...order, refund_summary: refund })
  return [result.card, result.total, result.remaining, ...result.records.map(row => row.amountLabel)]
}

test("双陪小时原席实退按摘要单位展示明细、累计和余款", () => {
  for (const units of [10, 100]) {
    const factor = units / 10
    assert.deepEqual(labels(hourlyOrder, {
      coin_units_per_coin: units,
      amount: 5000 * factor,
      remaining_amount: 35000 * factor,
      records: [{ id: 7, amount: 5000 * factor, wallet_credit: { amount: 5000, coin_units_per_coin: 10 } }],
    }), ["已退 500 浪花", "500 浪花", "3,500 浪花", "500 浪花"])
  }
})

test("已核实的零额保留为 0", () => {
  assert.deepEqual(labels(hourlyOrder, {
    coin_units_per_coin: 10,
    amount: 0,
    remaining_amount: 40000,
    records: [{ id: 7, amount: 0 }],
  }), ["已退 0 浪花", "0 浪花", "4,000 浪花", "0 浪花"])
})

test("原席证据待核时仅该条和累计、余款待核", () => {
  for (const quantity_unit of ["小时", "份"]) {
    assert.deepEqual(labels({ ...hourlyOrder, quantity_unit }, {
      ...unknownSummary,
      records: [...unknownSummary.records, { id: 8, amount: 0 }],
    }), ["退款待核对", "待核对", "待核对", "待核对", "0 浪花"])
  }
})

test("预约来源缺失仍显示双陪原席待核", () => {
  for (const reservation_origin of [undefined, null, {}, { id: null }]) {
    assert.deepEqual(labels({ ...hourlyOrder, reservation_origin }, unknownSummary),
      ["退款待核对", "待核对", "待核对", "待核对"])
  }
})

test("非双陪小时和非原席待核信号沿用既有显示", () => {
  const usual = ["已退 0 浪花", "— 浪花", "— 浪花", "— 浪花"]
  assert.deepEqual(labels({ ...hourlyOrder, escort_mode: "SINGLE" }, unknownSummary), usual)
  assert.deepEqual(labels({ ...hourlyOrder, quantity_unit: "局" }, unknownSummary), usual)
  assert.deepEqual(labels(hourlyOrder, {
    ...unknownSummary,
    records: [{ id: 7, amount: null }],
  }), usual)
})
