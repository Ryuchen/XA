import { reviewedFundRequest, request } from "./request"
import { TRIAL_ADMIN_WALLET_PATHS, type TrialAdminGiftDecision, type TrialAdminWalletAdjust, type TrialAdminWalletRecharge } from "@xa/shared"

export function rechargeQuote(
  params: { amount: number; coin_units_per_coin?: number },
) {
  return request({ url: TRIAL_ADMIN_WALLET_PATHS.rechargeQuote, params })
}

export function rechargeWallet(payload: TrialAdminWalletRecharge) {
  const data = new FormData()
  data.set("client_request_id", payload.client_request_id)
  data.set("amount", String(payload.amount))
  if (payload.gift_amount != null) data.set("gift_amount", String(payload.gift_amount))
  if (payload.coin_units_per_coin != null) data.set("coin_units_per_coin", String(payload.coin_units_per_coin))
  if (payload.trade_no) data.set("trade_no", payload.trade_no)
  if (payload.remark) data.set("remark", payload.remark)
  if (payload.proof_image) data.set("proof_image", payload.proof_image)
  return request<Record<string, unknown>>({
    url: TRIAL_ADMIN_WALLET_PATHS.recharge,
    method: "POST",
    data,
  })
}

export function adjustWallet(walletId: number | string, payload: TrialAdminWalletAdjust) {
  return reviewedFundRequest(`/admin${TRIAL_ADMIN_WALLET_PATHS.adjust(walletId)}`, {
    amount: payload.amount,
    balance_kind: payload.balance_kind,
    remark: payload.remark,
    ...(payload.coin_units_per_coin != null ? { coin_units_per_coin: payload.coin_units_per_coin } : {}),
    client_request_id: payload.client_request_id,
  }, "capture")
}

export function giftDecision(recordId: number | string, payload: TrialAdminGiftDecision) {
  return request({
    url: TRIAL_ADMIN_WALLET_PATHS.giftDecision(recordId),
    method: "POST",
    data: {
      decision: payload.decision,
      ...(payload.reason ? { reason: payload.reason } : {}),
    },
  })
}