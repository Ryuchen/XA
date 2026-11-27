import { positiveId, validCoinRefund, validScope, verifyProposalScope, type AddonProposalTarget } from "./addon-first-proposal.ts"
type Data = Record<string, any>
type Signature = { account_id: number; role: string; accepted: true; decided_at: string }
export interface AddonExecutionIntent {
  target: AddonProposalTarget
  proposalId: number
  amountRaw: number
  explanation: string
  acceptedAt: string
  signatures: Signature[]
}
const time = (value: unknown): value is string => typeof value === "string" && Number.isFinite(Date.parse(value))
function signatures(value: unknown, target: AddonProposalTarget): Signature[] {
  if (!Array.isArray(value) || value.length !== target.accounts.length + 1 ||
    value.some(item => !positiveId(item?.account_id) || item.accepted !== true || !time(item.decided_at)) ||
    new Set(value.map(item => item.account_id)).size !== value.length ||
    value.filter(item => item.role === "BOSS" && !target.accounts.includes(item.account_id)).length !== 1 ||
    !target.accounts.every(account => value.some(item => item.role === "PROVIDER" && item.account_id === account))) throw new Error("老板或受影响陪玩的已签决定待核对，暂不能执行。")
  return value.map(item => ({ account_id: item.account_id, role: item.role, accepted: true as const, decided_at: item.decided_at })).sort((a, b) => a.account_id - b.account_id)
}
function signed(proposal: Data, target: AddonProposalTarget) {
  verifyProposalScope(proposal, target)
  if (!validScope(target) || proposal.status !== "ACCEPTED" || !time(proposal.accepted_at) || !validCoinRefund(proposal.amount_raw, target.coinUnitsPerCoin) || typeof proposal.explanation !== "string" || proposal.explanation.trim().length < 2) throw new Error("方案状态、已签金额或工单范围待核对，暂不能执行。")
  return signatures(proposal.decisions, target)
}
export function captureAddonExecution(proposal: Data, target: AddonProposalTarget): AddonExecutionIntent {
  const accepted = signed(proposal, target)
  if (proposal.execution_available !== true || proposal.refund_executed !== false) throw new Error("服务端未确认该方案当前可执行，请重新读取。")
  return { target, proposalId: proposal.id, amountRaw: proposal.amount_raw, explanation: proposal.explanation, acceptedAt: proposal.accepted_at, signatures: accepted }
}
export function sameSignedProposal(proposal: Data, intent: AddonExecutionIntent) {
  const current = signed(proposal, intent.target)
  if (proposal.id !== intent.proposalId || proposal.amount_raw !== intent.amountRaw || proposal.explanation !== intent.explanation ||
    proposal.accepted_at !== intent.acceptedAt || JSON.stringify(current) !== JSON.stringify(intent.signatures)) throw new Error("重读方案与原付款、方案或已签金额不一致，请核对原方案。")
  return proposal
}
export function parseAddonExecution(raw: string | null, current: AddonProposalTarget): AddonExecutionIntent | null {
  if (raw === null) return null
  try {
    const value = JSON.parse(raw)
    if (validScope(value?.target) && value.target.orderId === current.orderId && value.target.paymentId === current.paymentId &&
      value.target.caseId === current.caseId && value.target.coinUnitsPerCoin === current.coinUnitsPerCoin &&
      positiveId(value.proposalId) && validCoinRefund(value.amountRaw, current.coinUnitsPerCoin) &&
      typeof value.explanation === "string" && value.explanation.trim().length >= 2 && time(value.acceptedAt) &&
      JSON.stringify(signatures(value.signatures, value.target)) === JSON.stringify(value.signatures)) return value
  } catch { /* Never replace an unreadable execution result. */ }
  throw new Error("原方案执行记录无法核对，请保留浏览器记录并联系管理员。")
}

export function verifiedAddonExecution(proposal: Data, intent: AddonExecutionIntent) {
  sameSignedProposal(proposal, intent)
  const proof = proposal.execution_receipt
  if (proposal.refund_executed !== true || !positiveId(proof?.refund_id) || !positiveId(proof.buyer_transaction_id) ||
    proof.coin_units_per_coin !== intent.target.coinUnitsPerCoin ||
    proof.amount_raw !== intent.amountRaw || !time(proof.executed_at)) throw new Error("原方案退款及返款流水凭证尚未核实，原执行记录继续保留。")
  return proposal
}
/** Read-only reconciliation does not require a locally saved attempt or the creator's request ID. */
export function readExecutedAddonProposal(proposal: Data, target: AddonProposalTarget) {
  const accepted = signed(proposal, target)
  return verifiedAddonExecution(proposal, { target, proposalId: proposal.id, amountRaw: proposal.amount_raw,
    explanation: proposal.explanation, acceptedAt: proposal.accepted_at, signatures: accepted })
}
/** Historical receipts get their scope from the authorized case history, never from the proposal alone. */
export function readAddonReceiptTarget(proposal: Data, current: AddonProposalTarget, history: unknown): AddonProposalTarget {
  if (proposal?.payment_id !== current.paymentId || proposal.case_id !== current.caseId ||
    typeof proposal.case_request_id !== "string" || !proposal.case_request_id.trim()) throw new Error("历史方案的原工单及付款归属待核对。")
  if (proposal.case_request_id === current.caseRequestId) {
    if (!validScope(current)) throw new Error("当前工单范围待核对。")
    verifyProposalScope(proposal, current)
    return current
  }
  if (!Array.isArray(history)) throw new Error("原工单历史尚未读取，历史退款凭证待核对。")
  const openings = history.filter(entry => entry?.status === "OPEN" && entry.client_request_id === proposal.case_request_id)
  if (openings.length !== 1 || openings[0].addon_payment_id !== current.paymentId ||
    !Array.isArray(openings[0].affected_provider_account_ids) || !Array.isArray(openings[0].affected_segment_ids)) throw new Error("历史方案缺少唯一且匹配原付款的开案记录。")
  const original: AddonProposalTarget = { ...current, caseRequestId: openings[0].client_request_id,
    accounts: [...openings[0].affected_provider_account_ids], segments: [...openings[0].affected_segment_ids] }
  if (!validScope(original)) throw new Error("原工单历史的人员及履约段范围待核对。")
  verifyProposalScope(proposal, original)
  return original
}
interface ExecutionIo {
  read: () => Promise<unknown>
  save: (intent: AddonExecutionIntent) => void
  send: (intent: AddonExecutionIntent) => Promise<Data>
  clear: () => void
}
function fromList(rows: unknown, intent: AddonExecutionIntent): Data {
  if (!Array.isArray(rows)) throw new Error("原付款的方案列表回执待核对。")
  const proposal = rows.find(row => row?.id === intent.proposalId)
  if (!proposal) throw new Error("当前未读到原方案，请保留原执行记录核对。")
  return sameSignedProposal(proposal, intent)
}
export async function checkAddonExecution(intent: AddonExecutionIntent, io: Pick<ExecutionIo, "read" | "clear">) {
  const proposal = verifiedAddonExecution(fromList(await io.read(), intent), intent)
  io.clear()
  return proposal
}
export type ExactAddonExecutionOutcome =
  | { status: "verified"; receipt: Data }
  | { status: "not-executed" | "unknown"; message: string }
/** This receipt proves an original refund only. It never grants execution eligibility. */
function inspectExactReceipt(data: Data, target: AddonProposalTarget, proposalId: number, expectedAmount?: number): ExactAddonExecutionOutcome {
  if (!validScope(target) || !positiveId(proposalId) || expectedAmount !== undefined && !validCoinRefund(expectedAmount, target.coinUnitsPerCoin) ||
    data?.order_id !== target.orderId || data.payment_id !== target.paymentId ||
    data.proposal_id !== proposalId || data.case_id !== target.caseId || data.case_request_id !== target.caseRequestId) throw new Error("精确退款凭证与原订单、付款、方案或工单轮次不一致，请保留原记录。")
  if (data.refund_executed === false && data.execution_receipt === null) return { status: "not-executed", message: "服务端尚未记录原方案退款。原执行记录继续保留；此查询不表示当前可以执行。" }
  if (data.refund_executed === true && data.execution_receipt === null) return { status: "unknown", message: "原方案已有退款记录，返款流水凭证仍待核对。原执行记录继续保留。" }
  const proof = data.execution_receipt
  if (data.refund_executed !== true || !positiveId(proof?.refund_id) || !positiveId(proof.buyer_transaction_id) ||
    proof.coin_units_per_coin !== target.coinUnitsPerCoin ||
    !validCoinRefund(proof.amount_raw, target.coinUnitsPerCoin) ||
    expectedAmount !== undefined && proof.amount_raw !== expectedAmount || !time(proof.executed_at)) throw new Error("精确退款凭证的金额、退款或返款流水信息无法核对，请保留原记录。")
  return { status: "verified", receipt: { id: data.proposal_id, order_id: data.order_id, payment_id: data.payment_id,
    case_id: data.case_id, case_request_id: data.case_request_id, refund_executed: true, execution_receipt: proof } }
}
export function inspectExactAddonExecution(data: Data, intent: AddonExecutionIntent): ExactAddonExecutionOutcome {
  return inspectExactReceipt(data, intent.target, intent.proposalId, intent.amountRaw)
}
/** A known proposal number can be read without local state; its case scope must still be independently known. */
export function lookupExactAddonReceipt(data: Data, proposalId: number, current: AddonProposalTarget, history: unknown): ExactAddonExecutionOutcome {
  if (data?.order_id !== current.orderId || data.payment_id !== current.paymentId || data.case_id !== current.caseId || data.proposal_id !== proposalId || typeof data.case_request_id !== "string") throw new Error("该凭证不属于本工单指定的订单、付款和方案。")
  let original = current
  if (data.case_request_id !== current.caseRequestId) {
    const openings = Array.isArray(history) ? history.filter(entry => entry?.status === "OPEN" && entry.client_request_id === data.case_request_id) : []
    if (openings.length !== 1 || openings[0].addon_payment_id !== current.paymentId) throw new Error("历史轮次缺少唯一且匹配原付款的授权开案记录。")
    original = { ...current, caseRequestId: openings[0].client_request_id,
      accounts: openings[0].affected_provider_account_ids, segments: openings[0].affected_segment_ids }
  }
  return inspectExactReceipt(data, original, proposalId)
}
export async function checkExactAddonExecution(intent: AddonExecutionIntent, io: { readExact: () => Promise<Data>; clear: () => void }) {
  const outcome = inspectExactAddonExecution(await io.readExact(), intent)
  if (outcome.status === "verified") io.clear()
  return outcome
}
/** Only an explicit execution request plus a fresh standard-list eligibility check can retry an unexecuted key. */
export async function resumeAddonExecution(intent: AddonExecutionIntent, io: ExecutionIo & { readExact: () => Promise<Data> }): Promise<ExactAddonExecutionOutcome> {
  const outcome = await checkExactAddonExecution(intent, io)
  if (outcome.status !== "not-executed") return outcome
  return { status: "verified", receipt: await executeAddonExecution(intent, io) }
}
/** First writes always re-read. An explicit original-key retry can recover a guarded historical read. */
export async function executeAddonExecution(intent: AddonExecutionIntent, io: ExecutionIo, retrySubmitted = false) {
  let rows: unknown
  let guardedRead = false
  try { rows = await io.read() }
  catch (cause) {
    const status = (cause as { status?: number } | null)?.status
    if (!retrySubmitted || status === undefined || !([0, 400, 408, 429].includes(status) || status >= 500)) throw cause
    guardedRead = true
  }
  if (!guardedRead) {
    const proposal = fromList(rows, intent)
    if (proposal.refund_executed === true) {
      const verified = verifiedAddonExecution(proposal, intent)
      io.clear()
      return verified
    }
    if (proposal.execution_available !== true || proposal.refund_executed !== false) throw new Error("服务端未确认原方案当前可执行，暂不能提交。")
  }
  io.save(intent)
  const proposal = verifiedAddonExecution(await io.send(intent), intent)
  io.clear()
  return proposal
}
