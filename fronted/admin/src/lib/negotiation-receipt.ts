import { HUNDREDTH_COIN_UNIT } from "@xa/money"

const positiveInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0

export function matchesPreciseNegotiationReceipt(
  result: Record<string, unknown> | null,
  intent: { proposal_id: number; client_request_id: string; refund_units?: number; coin_units_per_coin?: number; points_only_hundredths?: number },
  orderId: number,
): boolean {
  if (!result || intent.coin_units_per_coin !== HUNDREDTH_COIN_UNIT || !positiveInteger(intent.refund_units) ||
      result.status !== "COMPLETED" || result.proposal_id !== intent.proposal_id ||
      result.client_request_id !== intent.client_request_id || result.order_id !== orderId ||
      result.coin_units_per_coin !== intent.coin_units_per_coin || result.refund_units !== intent.refund_units)
    return false
  if (positiveInteger(result.customer_transaction_id)) {
    if (intent.points_only_hundredths) return false
    const pointsFields = ["refund_equivalent_units", "refund_coin_units", "refund_points_hundredths",
      "wallet_refund_amount", "wallet_coin_units_per_coin", "points_ledger_id"]
    if (pointsFields.every(field => result[field] === undefined)) return true
    return positiveInteger(result.refund_coin_units) && result.refund_coin_units <= intent.refund_units &&
      result.wallet_refund_amount === result.refund_coin_units &&
      result.wallet_coin_units_per_coin === HUNDREDTH_COIN_UNIT && result.refund_equivalent_units === intent.refund_units
  }
  return intent.points_only_hundredths !== 0 && result.customer_transaction_id === null &&
    result.refund_equivalent_units === intent.refund_units &&
    result.refund_coin_units === 0 && result.wallet_refund_amount === 0 &&
    result.wallet_coin_units_per_coin === HUNDREDTH_COIN_UNIT && positiveInteger(result.points_ledger_id) &&
    positiveInteger(result.refund_points_hundredths) &&
    (intent.points_only_hundredths === undefined || result.refund_points_hundredths === intent.points_only_hundredths)
}
