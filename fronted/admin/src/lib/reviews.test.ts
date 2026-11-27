/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"

function storage() {
  const values = new Map<string, string>()
  return {
    get length() { return values.size },
    key: (index: number) => [...values.keys()][index] ?? null,
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  }
}

test("pending precise adjustment resumes only its original request in the original store", async () => {
  Object.defineProperties(globalThis, {
    window: { value: new EventTarget(), configurable: true },
    location: { value: new URL("https://admin.esports.club/"), configurable: true },
    localStorage: { value: storage(), configurable: true },
    sessionStorage: { value: storage(), configurable: true },
  })
  const { persistSession } = await import("@xa/shared")
  const { pendingReviews, reviewActive, storeReviewKey, trackReview } = await import("./reviews.ts")
  const signIn = (store_slug: string, actor = 41) => persistSession("admin", {
    store_slug, token: "isolated-admin-session", user: { id: actor },
  })
  signIn("shenglang")
  const path = "/admin/wallets/63/adjust/"
  const input = { amount: -1, coin_units_per_coin: 100, balance_kind: "PREPAID", remark: "核对差额",
    client_request_id: "original-adjustment" }
  const id = input.client_request_id
  const description = { description: "钱包调账", path: "/transactions?wallet_id=63" }
  await assert.rejects(trackReview(path, description, id, async () => { throw new Error("断线") },
    { originalPayload: input, resume: false }), /断线/)
  const recorded = pendingReviews()[0]
  assert.deepEqual(recorded.originalPayload, input)

  const mustNotSend = async () => { assert.fail("变化后的请求不应发送") }
  await assert.rejects(trackReview(path, description, id, mustNotSend,
    { originalPayload: { ...input, amount: -2 }, resume: true }), /待核对/)
  await assert.rejects(trackReview(path, description, "changed-id", mustNotSend,
    { originalPayload: input, resume: true }), /待核对/)
  for (const [store, actor] of [["xinan", 41], ["shenglang", 42]] as const) {
    signIn(store, actor)
    assert.deepEqual(pendingReviews(), [])
    await assert.rejects(trackReview(path, description, id, mustNotSend,
      { originalPayload: input, resume: true }), /待核对/)
  }

  signIn("shenglang")
  const restored = pendingReviews()[0]
  assert.deepEqual(restored, recorded)
  await assert.rejects(trackReview(path, description, id, async () => { throw Object.assign(new Error("待复核"), { status: 403 }) },
    { originalPayload: restored.originalPayload!, resume: true }), /待复核/)
  assert.deepEqual(pendingReviews()[0], recorded)
  const transaction = await trackReview(path, description, id, async () => {
    assert.equal(reviewActive(storeReviewKey(path)), true)
    return 83
  }, { originalPayload: restored.originalPayload!, resume: true })
  assert.equal(transaction, 83)
  assert.deepEqual(pendingReviews(), [])
})
