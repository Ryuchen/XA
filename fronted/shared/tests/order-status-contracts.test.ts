import assert from "node:assert/strict"
import { test } from "node:test"
import {
  BOSS_ORDER_PAYMENTS,
  ORDER_PAYMENTS,
  ORDER_ROUTES,
  ORDER_SOURCES,
  ORDER_STATES,
  isOrderStatus,
  isPaymentStatus,
  orderLifecycle,
  orderStatusLabel,
  orderStatusText,
  paymentStatusLabel,
  paymentStatusText,
  type OrderStatus,
  type OrderSurface,
  type PaymentStatus,
} from "../src/order-lifecycle.ts"
import { bossOrderStatusText } from "../src/business.ts"

test("shared ORDER_STATES, ORDER_PAYMENTS, ORDER_SOURCES and ORDER_ROUTES preserve exact Chinese labels", () => {
  assert.deepEqual(ORDER_STATES, {
    PENDING: "待接单",
    GRABBED: "已接单",
    IN_SERVICE: "服务中",
    COMPLETED: "已完成",
    CANCELLED: "已取消",
  })
  assert.deepEqual(ORDER_PAYMENTS, {
    UNPAID: "未支付",
    PAID: "已支付",
    PARTIALLY_REFUNDED: "部分退款",
    REFUNDED: "已退款",
  })
  assert.deepEqual(ORDER_SOURCES, {
    STAFF_MANUAL: "客服代下单",
    BOSS_H5: "老板 H5 下单",
    RESERVATION: "预约转单",
    GIFT: "礼物单",
  })
  assert.deepEqual(ORDER_ROUTES, {
    STAFF: "客服派单",
    PUBLIC: "公开接单",
  })
})

test("orderLifecycle preserves status, payment and dispatch labels for all states", () => {
  const statusExpected = [
    ["PENDING", "待接单"],
    ["GRABBED", "已接单"],
    ["IN_SERVICE", "服务中"],
    ["COMPLETED", "已完成"],
    ["CANCELLED", "已取消"],
  ] as const

  for (const [status, expected] of statusExpected) {
    assert.equal(orderLifecycle({ status }).status, expected)
  }

  const paymentExpected = [
    ["UNPAID", "未支付"],
    ["PAID", "已支付"],
    ["PARTIALLY_REFUNDED", "部分退款"],
    ["REFUNDED", "已退款"],
  ] as const

  for (const [payment_status, expected] of paymentExpected) {
    assert.equal(orderLifecycle({ payment_status }).payment, expected)
  }

  assert.equal(
    orderLifecycle({ payment_status: "PAID", payment_display: { kind: "DIRECT_TEST" } }).payment,
    "支付状态待核对",
  )
  assert.equal(orderLifecycle({}).status, "待核对")
  assert.equal(orderLifecycle({ status: "UNKNOWN_STATUS" }).status, "待核对（UNKNOWN_STATUS）")
})

test("bossOrderStatusText preserves boss contextual status labels", () => {
  assert.equal(
    bossOrderStatusText({ status: "PENDING", payment_status: "UNPAID" }, "待接单"),
    "支付状态待核对",
  )
  assert.equal(
    bossOrderStatusText({ status: "PENDING", payment_status: "PAID", payment_display: { kind: "DIRECT_TEST" } }, "待接单"),
    "支付状态待核对",
  )
  assert.equal(
    bossOrderStatusText({ status: "PENDING", payment_status: "PAID", pending_deadline_expired: true }, "待接单"),
    "已到接单期限，等待处理",
  )
  assert.equal(
    bossOrderStatusText({ status: "PENDING", payment_status: "PAID", dispatch_route: "STAFF" }, "待接单"),
    "等待客服安排",
  )
  assert.equal(
    bossOrderStatusText({ status: "PENDING", payment_status: "PAID", dispatch_route: "PUBLIC" }, "待接单"),
    "待接单",
  )
  assert.equal(
    bossOrderStatusText({ status: "GRABBED", payment_status: "PAID" }, "已接单"),
    "已接单",
  )
  assert.equal(
    bossOrderStatusText({ status: "IN_SERVICE", payment_status: "PAID" }, "服务中"),
    "服务中",
  )
  assert.equal(
    bossOrderStatusText({ status: "COMPLETED", payment_status: "PAID" }, "已完成"),
    "已完成",
  )
  assert.equal(
    bossOrderStatusText({ status: "CANCELLED", payment_status: "REFUNDED" }, "已取消"),
    "已取消",
  )
})

test("typed orderStatusText, paymentStatusText, orderStatusLabel and paymentStatusLabel enforce surface contracts", () => {
  const surfaces: OrderSurface[] = ["shared", "admin", "boss", "provider"]
  for (const surface of surfaces) {
    assert.equal(orderStatusText("PENDING", surface), "待接单")
    assert.equal(orderStatusText("GRABBED", surface), "已接单")
    assert.equal(orderStatusText("IN_SERVICE", surface), "服务中")
    assert.equal(orderStatusText("COMPLETED", surface), "已完成")
    assert.equal(orderStatusText("CANCELLED", surface), "已取消")
  }

  assert.equal(BOSS_ORDER_PAYMENTS.UNPAID, "待支付确认")
  assert.equal(paymentStatusText("UNPAID", "boss"), "待支付确认")
  assert.equal(paymentStatusText("UNPAID", "shared"), "未支付")
  assert.equal(paymentStatusText("UNPAID", "admin"), "未支付")
  assert.equal(paymentStatusText("UNPAID", "provider"), "未支付")

  for (const surface of surfaces) {
    assert.equal(paymentStatusText("PAID", surface), "已支付")
    assert.equal(paymentStatusText("PARTIALLY_REFUNDED", surface), "部分退款")
    assert.equal(paymentStatusText("REFUNDED", surface), "已退款")
  }

  assert.equal(isOrderStatus("IN_SERVICE"), true)
  assert.equal(isOrderStatus("UNKNOWN"), false)
  assert.equal(isPaymentStatus("PARTIALLY_REFUNDED"), true)
  assert.equal(isPaymentStatus("UNKNOWN"), false)

  assert.equal(orderStatusLabel("PENDING", "boss"), "待接单")
  assert.equal(orderStatusLabel("CUSTOM", "boss", "CUSTOM"), "CUSTOM")
  assert.equal(orderStatusLabel(undefined, "shared"), "待核对")
  assert.equal(paymentStatusLabel("UNPAID", "boss"), "待支付确认")
  assert.equal(paymentStatusLabel("UNPAID", "provider"), "未支付")
  assert.equal(paymentStatusLabel("CUSTOM", "provider", "CUSTOM"), "CUSTOM")
  assert.equal(paymentStatusLabel(null, "shared"), "待核对")
})
