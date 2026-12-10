export type AddonRefundRole = "boss" | "provider"

export type AddonRefundDecision = {
  paymentId: number
  proposalId: number
  accepted: boolean
}

export type PendingAddonRefundDecision = AddonRefundDecision & {
  caseId?: number
  scopeKey?: string
}

export type AddonRefundProposalTarget = {
  payment_id: number
  proposal_id: number
  status: string
  my_accepted: boolean | null
}

export type AddonRefundProposal = {
  id: number
  order_id?: number
  payment_id: number
  case_id?: number
  addon_name: string
  amount_raw: number
  coin_units_per_coin?: 100
  cash_deposit_consent_token?: string
  provider_burden_raw: number
  provider_income_retained_raw: number
  explanation: string
  status: "PENDING" | "ACCEPTED" | "REJECTED" | "SUPERSEDED"
  refund_executed: boolean
  decisions: { account_id: number; role: string; accepted: boolean | null; decided_at: string | null }[]
  participants?: {
    account_id: number
    burden_raw?: number
    addon_pending_deduction_raw?: number | null
    main_pending_deduction_raw?: number | null
    addon_deductions?: { payment_id: number; addon_name: string; segment_id: number; amount_raw: number }[] | null
    wallet_deduction_raw?: number | null
    deposit_deduction_raw?: number | null
    wallet_or_deposit_deduction_raw?: number | null
    share_plan?: {
      segment_id?: unknown
      basis?: unknown
      refund_basis?: unknown
      burden?: unknown
    }[]
  }[]
}

export type ProposalScopeRow = {
  accountId: number
  segmentId: number
  basisRaw: number
  refundBasisRaw: number
  burdenRaw: number
}

export type AddonRefundDecisionStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">
export type AddonRefundDecisionClient = {
  get<T>(path: string): Promise<T>
  post<T>(path: string, payload: unknown): Promise<T>
}

export type AddonRefundDeductions = ReturnType<typeof ownAddonRefundDeductions>

const positiveId = (value: unknown): value is number =>
  Number.isSafeInteger(value) && Number(value) > 0
const nonnegativeInteger = (value: unknown): value is number =>
  Number.isSafeInteger(value) && Number(value) >= 0
const authenticationRejected = (cause: unknown) =>
  !!cause && typeof cause === "object" && "status" in cause &&
  (cause.status === 401 || cause.status === 403)

export function addonRefundProposalPath(orderId: number, paymentId: number, proposalId: number) {
  return `/orders/orders/${orderId}/addons/payments/${paymentId}/refund-proposals/${proposalId}/`
}

export function readPendingAddonRefundDecision(
  storage: AddonRefundDecisionStorage,
  key: string,
): PendingAddonRefundDecision | "invalid" | null {
  try {
    const raw = storage.getItem(key)
    if (!raw) return null
    const value = JSON.parse(raw)
    if (!positiveId(value?.paymentId) || !positiveId(value?.proposalId) ||
        typeof value?.accepted !== "boolean" ||
        (value.caseId !== undefined && !positiveId(value.caseId)) ||
        (value.scopeKey !== undefined && (typeof value.scopeKey !== "string" || !value.scopeKey)))
      return "invalid"
    return value
  } catch {
    return "invalid"
  }
}

export function proposalScope(
  proposal: AddonRefundProposal,
  role: AddonRefundRole,
  accountId: number,
): ProposalScopeRow[] {
  if (!Array.isArray(proposal.participants)) throw new Error("方案受影响履约段暂无法核对，请联系客服。")
  const participants = role === "provider"
    ? proposal.participants.filter(row => row.account_id === accountId)
    : proposal.participants
  if (!participants.length) throw new Error("本方案没有可核对的本人履约段，请联系客服。")
  const accounts = new Set<number>()
  const segments = new Set<string>()
  const result: ProposalScopeRow[] = []
  for (const participant of participants) {
    if (!positiveId(participant.account_id) || accounts.has(participant.account_id))
      throw new Error("方案陪玩归属暂无法核对，请联系客服。")
    if (role === "provider" && proposal.coin_units_per_coin === 100) {
      if (participant.wallet_deduction_raw != null && !nonnegativeInteger(participant.wallet_deduction_raw))
        throw new Error("方案钱包扣款暂无法核对，请联系客服。")
      const combined = participant.wallet_or_deposit_deduction_raw
      if (combined != null &&
          (!positiveId(combined) || (proposal.refund_executed
            ? !nonnegativeInteger(participant.deposit_deduction_raw) || !nonnegativeInteger(participant.wallet_deduction_raw) ||
              participant.deposit_deduction_raw + participant.wallet_deduction_raw !== combined
            : participant.wallet_deduction_raw != null || participant.deposit_deduction_raw != null ||
              !/^[a-f0-9]{64}$/.test(proposal.cash_deposit_consent_token ?? ""))))
        throw new Error("方案押金补足暂无法核对，请联系客服。")
    }
    accounts.add(participant.account_id)
    if (!Array.isArray(participant.share_plan) || !participant.share_plan.length)
      throw new Error("方案受影响履约段暂无法核对，请联系客服。")
    const pending = participant.addon_deductions
    if (role === "provider" && proposal.coin_units_per_coin === 100 && Array.isArray(pending) &&
        pending.some(row => row?.payment_id !== proposal.payment_id)) {
      const combined = participant.wallet_or_deposit_deduction_raw
      const main = participant.main_pending_deduction_raw
      const addon = participant.addon_pending_deduction_raw
      if (pending.some(row => !row || !positiveId(row.payment_id) || !positiveId(row.amount_raw) ||
          !positiveId(row.segment_id) || typeof row.addon_name !== "string" ||
          !participant.share_plan?.some(share => share.segment_id === row.segment_id)) ||
          new Set(pending.map(row => `${row.payment_id}:${row.segment_id}`)).size !== pending.length ||
          !nonnegativeInteger(main) || !nonnegativeInteger(addon) ||
          pending.reduce((sum, row) => sum + row.amount_raw, 0) !== addon ||
          addon + main + (combined ?? participant.wallet_deduction_raw ?? 0) !== participant.burden_raw)
        throw new Error("跨付款待结承担暂无法核对，请联系客服。")
    }
    for (const share of participant.share_plan) {
      if (!positiveId(share.segment_id) || !nonnegativeInteger(share.basis) ||
          !nonnegativeInteger(share.refund_basis) || !nonnegativeInteger(share.burden))
        throw new Error("方案履约段金额暂无法核对，请联系客服。")
      const key = `${participant.account_id}:${share.segment_id}`
      if (segments.has(key)) throw new Error("方案履约段重复，请联系客服核对。")
      segments.add(key)
      result.push({
        accountId: participant.account_id,
        segmentId: share.segment_id,
        basisRaw: share.basis,
        refundBasisRaw: share.refund_basis,
        burdenRaw: share.burden,
      })
    }
  }
  return result.sort((left, right) => left.accountId - right.accountId || left.segmentId - right.segmentId)
}

export function scopeRowKey(row: ProposalScopeRow) {
  return `${row.accountId}:${row.segmentId}`
}

export function ownAddonRefundDeductions(proposal: AddonRefundProposal, role: AddonRefundRole, accountId: number) {
  const person = role === "provider" && proposal.coin_units_per_coin === 100
    ? proposal.participants?.find(row => row.account_id === accountId) : undefined
  const lines = person?.addon_deductions
  const pending = Array.isArray(lines) && lines.some(row => row?.payment_id !== proposal.payment_id) ? lines : []
  return {
    walletDebit: person?.wallet_deduction_raw ?? 0,
    depositDebit: person?.wallet_or_deposit_deduction_raw ? person.deposit_deduction_raw ?? 0 : 0,
    combined: person?.wallet_or_deposit_deduction_raw ?? 0,
    cashConsent: person ? proposal.cash_deposit_consent_token : undefined,
    pending,
    mainPending: person?.main_pending_deduction_raw ?? 0,
  }
}

export function proposalScopeKey(rows: ProposalScopeRow[], deductions?: AddonRefundDeductions) {
  if (!rows.length) throw new Error("方案受影响履约段为空，请联系客服。")
  const segments = rows
    .map(row => `${row.accountId}:${row.segmentId}:${row.basisRaw}:${row.refundBasisRaw}:${row.burdenRaw}`)
    .sort()
    .join("|")
  const wallet = deductions?.combined ? `|wallet-or-deposit=${deductions.combined}:${deductions.cashConsent ?? ""}`
    : deductions?.walletDebit ? `|wallet=${deductions.walletDebit}` : ""
  const pending = deductions?.pending.length
    ? `|pending=${deductions.mainPending}:${deductions.pending.map(row => `${row.payment_id}:${row.segment_id}:${row.amount_raw}`).sort().join(",")}`
    : ""
  return `${segments}${wallet}${pending}`
}

export function scopeSelectionComplete(rows: ProposalScopeRow[], selected: ReadonlySet<string>) {
  return rows.length > 0 && rows.every(row => selected.has(scopeRowKey(row))) && selected.size === rows.length
}

export function ownAddonRefundDecision(
  proposal: AddonRefundProposal,
  accountId: number,
  role: AddonRefundRole,
) {
  const own = proposal.decisions?.filter(decision => decision.account_id === accountId && decision.role === role.toUpperCase()) ?? []
  if (own.length !== 1) throw new Error("本人确认记录暂无法核对，请联系客服。")
  const accepted = own[0]?.accepted
  if (accepted !== null && typeof accepted !== "boolean")
    throw new Error("本人确认记录暂无法核对，请联系客服。")
  return accepted
}

function addonRefundAmounts(proposal: AddonRefundProposal, role: AddonRefundRole) {
  switch (role) {
    case "boss":
      return [proposal.amount_raw]
    case "provider":
      return [proposal.amount_raw, proposal.provider_burden_raw, proposal.provider_income_retained_raw]
  }
}

function addonRefundReceiptStatusMatches(proposal: AddonRefundProposal, accepted: boolean) {
  if (!Array.isArray(proposal.decisions) || proposal.decisions.some(row =>
      row.accepted !== null && typeof row.accepted !== "boolean")) return false
  if (!accepted) return proposal.status === "REJECTED"
  if (proposal.decisions.some(row => row.accepted === false)) return false
  return proposal.status === (proposal.decisions.some(row => row.accepted === null) ? "PENDING" : "ACCEPTED")
}

export function addonRefundAmountsKnown(proposal: AddonRefundProposal, role: AddonRefundRole) {
  if (proposal.coin_units_per_coin !== undefined && proposal.coin_units_per_coin !== 100) return false
  return addonRefundAmounts(proposal, role).every(value => nonnegativeInteger(value))
}

export async function loadAddonRefundProposalTargets(client: Pick<AddonRefundDecisionClient, "get">, orderId: number) {
  const targets = await client.get<AddonRefundProposalTarget[]>(`/orders/orders/${orderId}/addons/refund-proposals/`)
  if (!Array.isArray(targets) || targets.some(row => !row || !positiveId(row.payment_id) || !positiveId(row.proposal_id) ||
      typeof row.status !== "string" || !(row.my_accepted === null || typeof row.my_accepted === "boolean")) ||
      new Set(targets.map(row => `${row.payment_id}:${row.proposal_id}`)).size !== targets.length)
    throw new Error("加购退款方案暂无法读取，请重试。")
  return targets
}

function validateAddonRefundProposal(proposal: AddonRefundProposal, orderId: number, paymentId: number, proposalId: number): asserts proposal is AddonRefundProposal & { case_id: number } {
  if (!proposal || proposal.id !== proposalId || proposal.payment_id !== paymentId ||
      proposal.order_id !== undefined && proposal.order_id !== orderId ||
      !positiveId(proposal.case_id) || typeof proposal.refund_executed !== "boolean" ||
      !["PENDING", "ACCEPTED", "REJECTED", "SUPERSEDED"].includes(proposal.status))
    throw new Error("原加购退款方案暂无法核对，请联系客服。")
}

export async function loadAddonRefundProposal(
  client: Pick<AddonRefundDecisionClient, "get">,
  orderId: number,
  paymentId: number,
  proposalId: number,
  accountId: number,
  role: AddonRefundRole,
) {
  const proposal = await client.get<AddonRefundProposal>(addonRefundProposalPath(orderId, paymentId, proposalId))
  validateAddonRefundProposal(proposal, orderId, paymentId, proposalId)
  ownAddonRefundDecision(proposal, accountId, role)
  return proposal
}

/** The server stores one decision per account and original proposal. */
export async function recordAddonRefundDecision({ client, storage, key, orderId, accountId, role, decision, scopeKey, mode }: {
  client: AddonRefundDecisionClient
  storage: AddonRefundDecisionStorage
  key: string
  orderId: number
  accountId: number
  role: AddonRefundRole
  decision: AddonRefundDecision
  scopeKey?: string
  mode?: "check" | "retry"
}) {
  if (!positiveId(decision.paymentId) || !positiveId(decision.proposalId) || typeof decision.accepted !== "boolean")
    throw new Error("原加购退款决定暂无法核对，请联系客服。")
  const saved = readPendingAddonRefundDecision(storage, key)
  if (saved === "invalid") throw new Error("原确认凭证无法读取，请联系客服核对。")
  if (mode && !saved) throw new Error("原确认凭证已清除，请刷新所选方案。")
  if (saved && (saved.paymentId !== decision.paymentId || saved.proposalId !== decision.proposalId || saved.accepted !== decision.accepted))
    throw new Error("请先核对原付款、原方案和原决定。")
  if (saved?.scopeKey && scopeKey && saved.scopeKey !== scopeKey)
    throw new Error("原决定的受影响履约段已变化，请联系客服核对。")
  if (!saved && !scopeKey)
    throw new Error("请先核对原方案列出的受影响履约段。")

  const pending: PendingAddonRefundDecision = { ...decision, ...(scopeKey ? { scopeKey } : {}) }
  if (!saved) storage.setItem(key, JSON.stringify(pending))
  const path = addonRefundProposalPath(orderId, decision.paymentId, decision.proposalId)
  let proposal: AddonRefundProposal
  try {
    proposal = await loadAddonRefundProposal(client, orderId, decision.paymentId, decision.proposalId, accountId, role)
  } catch (cause) {
    if (!saved && authenticationRejected(cause)) storage.removeItem(key)
    throw cause
  }
  if (saved?.caseId !== undefined && saved.caseId !== proposal.case_id)
    throw new Error("原售后工单轮次已变化，请保留原付款、原方案和原决定。")

  const recorded = ownAddonRefundDecision(proposal, accountId, role)
  if (recorded === decision.accepted) {
    storage.removeItem(key)
    return proposal
  }
  if (typeof recorded === "boolean") {
    storage.removeItem(key)
    throw new Error("本人已记录相反决定，请核对方案或联系客服。")
  }
  if (proposal.status !== "PENDING" || proposal.refund_executed) {
    storage.removeItem(key)
    throw new Error("原方案已结束或被替换，请查看当前方案。")
  }
  if (mode === "check") return proposal
  if (!addonRefundAmountsKnown(proposal, role))
    throw new Error("方案金额暂无法核对，请联系客服。")

  const rows = proposalScope(proposal, role, accountId)
  const deductions = role === "provider" ? ownAddonRefundDeductions(proposal, role, accountId) : undefined
  if (role === "provider") {
    if (!scopeKey || proposalScopeKey(rows) !== scopeKey.split(/\|(?:wallet|pending)/, 1)[0])
      throw new Error("原方案受影响履约段已变化，请保留原决定并联系客服核对。")
    if (proposalScopeKey(rows, deductions) !== scopeKey)
      throw new Error(scopeKey.includes("|pending=") || deductions?.pending.length
        ? "原方案待结承担已变化，请保留原决定并联系客服核对。" : scopeKey.includes("|wallet-or-deposit=")
        ? "原方案押金补足已变化，请保留原决定并联系客服核对。"
        : "原方案钱包扣款已变化，请保留原决定并联系客服核对。")
  } else if (!scopeKey || proposalScopeKey(rows) !== scopeKey) {
    throw new Error("原方案受影响履约段已变化，请保留原决定并联系客服核对。")
  }

  const confirmedTarget: PendingAddonRefundDecision = { ...decision, caseId: proposal.case_id, scopeKey }
  storage.setItem(key, JSON.stringify(confirmedTarget))
  const requestedAmounts = addonRefundAmounts(proposal, role)
  try {
    proposal = await client.post<AddonRefundProposal>(path, {
      accepted: decision.accepted,
      ...(deductions?.combined ? { cash_deposit_consent_token: deductions.cashConsent } : {}),
    })
  } catch (cause) {
    if (!saved && authenticationRejected(cause)) storage.removeItem(key)
    throw cause
  }
  try {
    validateAddonRefundProposal(proposal, orderId, decision.paymentId, decision.proposalId)
    const receiptDeductions = role === "provider" ? ownAddonRefundDeductions(proposal, role, accountId) : undefined
    if (proposal.case_id !== confirmedTarget.caseId || proposal.refund_executed ||
        !addonRefundAmountsKnown(proposal, role) ||
        addonRefundAmounts(proposal, role).some((value, index) => value !== requestedAmounts[index]) ||
        !addonRefundReceiptStatusMatches(proposal, decision.accepted) ||
        proposalScopeKey(proposalScope(proposal, role, accountId), receiptDeductions) !== scopeKey ||
        ownAddonRefundDecision(proposal, accountId, role) !== decision.accepted)
      throw new Error("receipt mismatch")
  } catch {
    throw new Error("决定提交结果尚待核对，请保留原付款、原方案和原履约段重试。")
  }
  storage.removeItem(key)
  return proposal
}
