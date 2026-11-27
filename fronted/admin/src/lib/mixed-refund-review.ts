import { ApiError, HUNDREDTH_COIN_UNIT } from "@xa/shared"
import { adminClient, request } from "../api/request"
import { clearReview, pendingReviews, reviewDescriptor, storeReviewKey, trackReview } from "./reviews"

type MixedRefund = {
  path: string
  order_id: number
  client_request_id: string
  plan_token: string
  reason: string
  wallet_credit_amount: number
  coin_units_per_coin: 100
}

export function pendingMixedRefund(orderId: number): MixedRefund | null {
  for (const review of pendingReviews()) {
    const value = review.originalPayload as MixedRefund | undefined
    if (value?.order_id !== orderId || value.coin_units_per_coin !== HUNDREDTH_COIN_UNIT ||
        typeof value.path !== "string" || review.key !== storeReviewKey(value.path) ||
        (value.path !== `/admin/orders/${orderId}/refund/` && !/^\/admin\/aftersales\/\d+\/refund\/$/.test(value.path)) ||
        value.client_request_id !== review.requestId || !value.client_request_id ||
        typeof value.plan_token !== "string" || typeof value.reason !== "string" ||
        !Number.isSafeInteger(value.wallet_credit_amount) || value.wallet_credit_amount <= 0) continue
    return value
  }
  return null
}

export async function reviewedMixedRefund(intent: MixedRefund, resume: boolean) {
  const descriptor = reviewDescriptor(intent.path)
  if (!descriptor) throw new Error("原退款入口待核对。")
  const isCase = intent.path.startsWith("/admin/aftersales/")
  const readOrder = `/orders/${intent.order_id}/`
  try {
    await trackReview(intent.path, {...descriptor, path: `/orders?detail=${intent.order_id}`},
      intent.client_request_id, async () => {
        const result = await adminClient.requestEnvelope(intent.path, {method: "POST", data: {
          client_request_id: intent.client_request_id, plan_token: intent.plan_token,
          ...(isCase ? {resolution: intent.reason} : {reason: intent.reason}),
        }})
        const order = isCase ? (await request({url: readOrder})).data : result.data
        const records: {client_request_id: string; wallet_credit: {
          coin_units_per_coin: number; amount: number; transaction_id: number
        } | null}[] = order?.refund_summary?.records
        const credit = records?.find(record => record.client_request_id === intent.client_request_id)?.wallet_credit
        if (order?.id !== intent.order_id || credit?.coin_units_per_coin !== HUNDREDTH_COIN_UNIT ||
            credit.amount !== intent.wallet_credit_amount || !Number.isSafeInteger(credit.transaction_id) ||
            credit.transaction_id <= 0) throw new Error("退款入账回执待核对，请保留原操作。")
      }, {originalPayload: intent, resume})
  } catch (error) {
    if (error instanceof ApiError && error.errorCode === "REFUND_PLAN_CHANGED")
      clearReview(storeReviewKey(intent.path), intent.client_request_id)
    throw error
  }
}
