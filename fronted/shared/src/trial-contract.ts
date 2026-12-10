/** Presentation-only path constants and types for the trial main flow (contract 33 v2). */
export const TRIAL_ORDER_PATHS = {
  quote: "/orders/quote/",
  create: "/orders/create/",
  resolve: "/orders/create/resolve/",
  list: "/orders/orders/",
  detail: (id: number | string) => `/orders/orders/${id}/`,
  evaluate: "/orders/evaluate/",
} as const;

export const TRIAL_WALLET_PATHS = {
  info: "/wallet/info/",
  topup: "/wallet/topup/",
  transactions: "/wallet/transactions/",
  wechatRecharge: "/wallet/wechat-recharges/",
} as const;

export const TRIAL_ADMIN_WALLET_PATHS = {
  rechargeQuote: "/wallets/recharge-quote/",
  recharge: "/wallets/recharge/",
  adjust: (id: number | string) => `/wallets/${id}/adjust/`,
  giftDecision: (id: number | string) => `/recharge-records/${id}/gift-decision/`,
} as const;

export const TRIAL_STORE_PATHS = {
  current: "/stores/current/",
  available: "/stores/available/",
  switch: "/stores/switch/",
} as const;

export type TrialOrderQuote = {
  amount: number;
  coin_units_per_coin?: number;
  funding_selection_enabled?: boolean;
  fields?: Record<string, unknown>;
  balance_sufficient?: boolean;
  pending_timeout_minutes?: number;
};

export type TrialOrderCreate = {
  dispatch_mode: "BOSS_SELECT" | "AUTO_GRAB";
  service_id: number;
  product_id?: number;
  provider_id?: number;
  provider_ids?: number[];
  user_coupon_id?: number;
  game_rounds?: number;
  coin_units_per_coin?: number;
  expected_amount: number;
  expected_quote?: Record<string, unknown>;
  expected_timeout_minutes?: number;
  expected_service?: Record<string, unknown>;
  provider_gender?: "ANY" | "MALE" | "FEMALE";
  remark?: string;
  client_request_id: string;
};

export type TrialOrderResolve = {
  client_request_id: string;
  payload: Record<string, unknown>;
};

export type TrialOrderResolveResult = {
  status: "SEALED" | "COMMITTED";
  fundResult?: Record<string, unknown>;
};

export type TrialOrderList = {
  list: Record<string, unknown>[];
  total: number;
  page: number;
  page_size: number;
};

export type TrialOrderDetail = Record<string, unknown>;

export type TrialWalletInfo = {
  balance: number;
  frozen_amount: number;
  coin_units_per_coin?: number;
  prepaid_balance: number;
  gift_balance: number;
  compensation_balance: number;
};

export type TrialWalletTransaction = {
  id: number;
  tx_type: string;
  amount: number;
  coin_units_per_coin?: number;
  status: string;
  remark?: string;
  created_at: string;
};

export type TrialWalletTransactions = {
  transactions: TrialWalletTransaction[];
  total: number;
  page: number;
  page_size: number;
};

export type TrialAdminWalletRechargeQuote = Record<string, unknown>;

export type TrialAdminWalletRecharge = {
  account_id?: number;
  user_id?: number;
  amount: number;
  gift_amount?: number;
  coin_units_per_coin?: number;
  trade_no: string;
  remark?: string;
  client_request_id: string;
  proof_image?: File;
};

export type TrialAdminWalletAdjust = {
  amount: number;
  balance_kind: "PREPAID" | "GIFT" | "COMPENSATION";
  remark: string;
  coin_units_per_coin?: number;
  client_request_id: string;
};

export type TrialAdminGiftDecision = {
  decision: "APPROVED" | "REJECTED";
  reason?: string;
};
