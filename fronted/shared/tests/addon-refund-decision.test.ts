import test from "node:test"
import assert from "node:assert/strict"
import {
  addonRefundProposalPath,
  loadAddonRefundProposal,
  loadAddonRefundProposalTargets,
  ownAddonRefundDecision,
  proposalScope,
  proposalScopeKey,
  readPendingAddonRefundDecision,
  recordAddonRefundDecision,
  type AddonRefundProposal,
} from "../src/addon-refund-scope.ts"

function fixture() {
  const values = new Map<string, string>()
  const storage = {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
    removeItem: (key: string) => { values.delete(key) },
  }
  const proposal: AddonRefundProposal = {
    id: 8,
    order_id: 7,
    payment_id: 5,
    case_id: 15,
    addon_name: "独立加购",
    amount_raw: 500,
    provider_burden_raw: 500,
    provider_income_retained_raw: 300,
    explanation: "退还本次未履行的加购",
    status: "PENDING",
    refund_executed: false,
    decisions: [
      { account_id: 9, role: "BOSS", accepted: null, decided_at: null },
      { account_id: 12, role: "PROVIDER", accepted: true, decided_at: "2026-11-24" },
    ],
    participants: [
      { account_id: 12, share_plan: [{ segment_id: 101, basis: 800, refund_basis: 500, burden: 500 }] },
    ],
  }
  const decision = { paymentId: 5, proposalId: 8, accepted: true }
  const bossScopeKey = proposalScopeKey(proposalScope(proposal, "boss", 9))
  const providerScopeKey = proposalScopeKey(proposalScope(proposal, "provider", 12))
  const options = {
    storage,
    key: "this-store:boss:9:order7",
    orderId: 7,
    accountId: 9,
    role: "boss" as const,
    decision,
    scopeKey: bossScopeKey,
  }
  return { storage, values, proposal, decision, bossScopeKey, providerScopeKey, options }
}

test("signs only the selected payment and proposal using the exact accepted payload", async () => {
  const { storage, proposal, decision, bossScopeKey, options } = fixture()
  const path = addonRefundProposalPath(7, 5, 8)
  const calls: unknown[] = []
  const client = {
    async get<T>(url: string) {
      assert.equal(url, path)
      assert.deepEqual(readPendingAddonRefundDecision(storage, options.key), { ...decision, scopeKey: bossScopeKey })
      calls.push(["GET", url])
      return proposal as T
    },
    async post<T>(url: string, payload: unknown) {
      calls.push(["POST", url, payload])
      proposal.decisions[0]!.accepted = true
      proposal.status = "ACCEPTED"
      return proposal as T
    },
  }
  const result = await recordAddonRefundDecision({ ...options, client })
  assert.equal(result.refund_executed, false)
  assert.deepEqual(calls, [["GET", path], ["POST", path, { accepted: true }]])
  assert.equal(readPendingAddonRefundDecision(storage, options.key), null)
})

test("a lost successful response is recovered by reading the original own decision", async () => {
  const { storage, proposal, decision, bossScopeKey, options } = fixture()
  let posts = 0
  const client = {
    async get<T>() { return proposal as T },
    async post<T>(): Promise<T> {
      posts++
      proposal.decisions[0]!.accepted = true
      throw new Error("回包丢失")
    },
  }
  await assert.rejects(recordAddonRefundDecision({ ...options, client }), /回包丢失/)
  assert.deepEqual(readPendingAddonRefundDecision(storage, options.key), {
    ...decision,
    caseId: 15,
    scopeKey: bossScopeKey,
  })
  await recordAddonRefundDecision({ ...options, client })
  assert.equal(posts, 1)
  assert.equal(readPendingAddonRefundDecision(storage, options.key), null)
})

test("pending recovery keeps the original accepted value and target", async () => {
  const { storage, decision, bossScopeKey, options } = fixture()
  const stored = { ...decision, scopeKey: bossScopeKey }
  storage.setItem(options.key, JSON.stringify(stored))
  const client = {
    async get<T>(): Promise<T> { throw new Error("must not read another target") },
    async post<T>(): Promise<T> { throw new Error("must not reverse the decision") },
  }
  await assert.rejects(recordAddonRefundDecision({ ...options, client, decision: { ...decision, accepted: false } }), /原付款、原方案和原决定/)
  await assert.rejects(recordAddonRefundDecision({ ...options, client, decision: { ...decision, paymentId: 6 } }), /原付款、原方案和原决定/)
  assert.deepEqual(readPendingAddonRefundDecision(storage, options.key), stored)
})

test("provider signs only their own decision and server errors preserve the original intent", async () => {
  const { storage, proposal, decision, providerScopeKey, options } = fixture()
  proposal.decisions[1]!.accepted = null
  const client = {
    async get<T>() { return proposal as T },
    async post<T>(path: string, payload: unknown): Promise<T> {
      assert.equal(path, addonRefundProposalPath(7, 5, 8))
      assert.deepEqual(payload, { accepted: false })
      throw new Error("加购退款金额已变化，请联系客服")
    },
  }
  await assert.rejects(recordAddonRefundDecision({
    ...options,
    role: "provider",
    accountId: 12,
    scopeKey: providerScopeKey,
    decision: { ...decision, accepted: false },
    client,
  }), /金额已变化/)
  assert.deepEqual(readPendingAddonRefundDecision(storage, options.key), {
    ...decision,
    accepted: false,
    caseId: 15,
    scopeKey: providerScopeKey,
  })
  assert.throws(() => ownAddonRefundDecision(proposal, 13, "provider"), /本人确认记录/)
})

test("an unknown refund amount in the latest pending proposal keeps the original decision without posting", async () => {
  const { proposal, storage, decision, bossScopeKey, options } = fixture()
  Object.assign(proposal, { amount_raw: null })
  let posts = 0
  const client = {
    async get<T>() { return proposal as T },
    async post<T>() {
      posts++
      proposal.decisions[0]!.accepted = true
      return proposal as T
    },
  }
  await assert.rejects(recordAddonRefundDecision({ ...options, client }), /方案金额暂无法核对/)
  assert.equal(posts, 0)
  assert.deepEqual(readPendingAddonRefundDecision(storage, options.key), { ...decision, scopeKey: bossScopeKey })
})

test("a provider cannot sign when their latest burden or retained income is unknown", async () => {
  for (const field of ["provider_burden_raw", "provider_income_retained_raw"]) {
    const { proposal, storage, decision, providerScopeKey, options } = fixture()
    proposal.decisions[1]!.accepted = null
    Object.assign(proposal, { [field]: null })
    let posts = 0
    const client = {
      async get<T>() { return proposal as T },
      async post<T>() {
        posts++
        proposal.decisions[1]!.accepted = true
        return proposal as T
      },
    }
    await assert.rejects(recordAddonRefundDecision({
      ...options,
      role: "provider",
      accountId: 12,
      scopeKey: providerScopeKey,
      client,
    }), /方案金额暂无法核对/)
    assert.equal(posts, 0)
    assert.deepEqual(readPendingAddonRefundDecision(storage, options.key), { ...decision, scopeKey: providerScopeKey })
  }
})

test("missing or unknown own decision, wrong proposal and damaged stored intents prevent a POST", async () => {
  for (const variant of ["missing", "wrong", "damaged", "unknownStatus", "unknownDecision"]) {
    const { storage, proposal, options } = fixture()
    if (variant === "missing") proposal.decisions = []
    if (variant === "wrong") proposal.payment_id = 6
    if (variant === "damaged") storage.setItem(options.key, "bad json")
    if (variant === "unknownStatus") Object.assign(proposal, { status: "UNKNOWN" })
    if (variant === "unknownDecision") Object.assign(proposal.decisions[0]!, { accepted: undefined })
    const client = {
      async get<T>() { return proposal as T },
      async post<T>(): Promise<T> { throw new Error("POST must not run") },
    }
    await assert.rejects(recordAddonRefundDecision({ ...options, client }), /本人确认记录|原加购退款方案|原确认凭证/)
    assert.notEqual(readPendingAddonRefundDecision(storage, options.key), null)
  }
})

test("an opposite decision recorded by another tab clears the obsolete local intent without posting", async () => {
  const { proposal, storage, decision, bossScopeKey, options } = fixture()
  proposal.status = "REJECTED"
  proposal.decisions[0]!.accepted = false
  Object.assign(proposal, { amount_raw: null })
  storage.setItem(options.key, JSON.stringify({ ...decision, scopeKey: bossScopeKey }))
  const client = {
    async get<T>() { return proposal as T },
    async post<T>(): Promise<T> { throw new Error("must not repeat an opposite recorded decision") },
  }
  await assert.rejects(recordAddonRefundDecision({ ...options, client }), /本人已记录相反决定/)
  assert.equal(readPendingAddonRefundDecision(storage, options.key), null)
  assert.equal(proposal.decisions[0]!.accepted, false)
})

test("a terminated proposal with no own decision clears the obsolete intent without posting", async () => {
  for (const status of ["ACCEPTED", "REJECTED", "SUPERSEDED"] as const) {
    const { proposal, storage, decision, bossScopeKey, options } = fixture()
    proposal.status = status
    Object.assign(proposal, { amount_raw: null })
    storage.setItem(options.key, JSON.stringify({ ...decision, scopeKey: bossScopeKey }))
    const client = {
      async get<T>() { return proposal as T },
      async post<T>(): Promise<T> { throw new Error("must not post to a terminated proposal") },
    }
    await assert.rejects(recordAddonRefundDecision({ ...options, client }), /方案已结束或被替换/)
    assert.equal(readPendingAddonRefundDecision(storage, options.key), null)
    assert.equal(proposal.decisions[0]!.accepted, null)
  }
})

test("a recorded refusal is read back without changing to agreement or executing a refund", async () => {
  const { proposal, options } = fixture()
  proposal.status = "REJECTED"
  proposal.decisions[0]!.accepted = false
  Object.assign(proposal, { amount_raw: null })
  const client = {
    async get<T>() { return proposal as T },
    async post<T>(): Promise<T> { throw new Error("must only read the existing refusal") },
  }
  const result = await recordAddonRefundDecision({ ...options, decision: { paymentId: 5, proposalId: 8, accepted: false }, client })
  assert.equal(result.status, "REJECTED")
  assert.equal(result.refund_executed, false)
})

test("discovery stays lightweight and a failed historical detail does not prevent choosing another proposal", async () => {
  const { proposal } = fixture()
  const discovery = "/orders/orders/7/addons/refund-proposals/"
  const oldPath = addonRefundProposalPath(7, 4, 6)
  const currentPath = addonRefundProposalPath(7, 5, 8)
  const targets = [
    { payment_id: 5, proposal_id: 8, status: "PENDING", my_accepted: null },
    ...Array.from({ length: 1000 }, (_, index) => ({ payment_id: 4, proposal_id: index + 10, status: "SUPERSEDED", my_accepted: true })),
    { payment_id: 4, proposal_id: 6, status: "REJECTED", my_accepted: false },
  ]
  const calls: string[] = []
  const client = {
    async get<T>(path: string): Promise<T> {
      calls.push(path)
      if (path === discovery) return targets as T
      if (path === currentPath) return proposal as T
      throw new Error("历史付款方案已结束")
    },
  }
  const listed = await loadAddonRefundProposalTargets(client, 7)
  assert.equal(listed.length, 1002)
  assert.deepEqual(calls, [discovery])
  await assert.rejects(loadAddonRefundProposal(client, 7, 4, 6, 9, "boss"), /历史付款方案已结束/)
  assert.equal((await loadAddonRefundProposal(client, 7, 5, 8, 9, "boss")).id, 8)
  assert.deepEqual(calls, [discovery, oldPath, currentPath])
  assert.equal(listed[0]?.status, "PENDING")
})

test("selected detail always uses the new order, target and account scope", async () => {
  const { proposal } = fixture()
  const calls: string[] = []
  const client = {
    async get<T>(path: string): Promise<T> {
      calls.push(path)
      return { ...proposal, id: 20, order_id: 19, payment_id: 12,
        decisions: [{ account_id: 22, role: "PROVIDER", accepted: null, decided_at: null }] } as T
    },
  }
  assert.equal((await loadAddonRefundProposal(client, 19, 12, 20, 22, "provider")).payment_id, 12)
  await assert.rejects(loadAddonRefundProposal(client, 19, 12, 20, 9, "boss"), /本人确认记录/)
  assert.deepEqual(calls, [addonRefundProposalPath(19, 12, 20), addonRefundProposalPath(19, 12, 20)])
})
