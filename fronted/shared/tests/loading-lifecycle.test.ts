import assert from "node:assert/strict"
import { after, afterEach, test } from "node:test"
import { act, createElement, useState } from "react"
import { useResource } from "../src/hooks.ts"
import { createDomFixture } from "./dom-fixture.ts"

const fixture = await createDomFixture()
afterEach(() => fixture.cleanup())
after(() => fixture.teardown())

test("provider control (useResource): bounded initial read, inline re-render stability, explicit reload, scope change, and error settlement", async () => {
  let reads = 0
  let failNext = false
  let triggerReload: (() => Promise<unknown>) | null = null
  let setScopeState: ((value: string) => void) | null = null
  let bumpRender: (() => void) | null = null

  function Probe() {
    const [scope, setScope] = useState("session-1")
    const [tick, setTick] = useState(0)
    setScopeState = setScope
    bumpRender = () => setTick((n) => n + 1)
    const resource = useResource(async () => {
      reads += 1
      if (failNext) throw "non-error-failure"
      return { scope, count: reads, tickSeen: tick }
    }, [scope])
    triggerReload = resource.reload
    if (resource.loading) return createElement("p", null, "loading")
    if (resource.error) return createElement("p", { role: "alert" }, resource.error.message)
    return createElement("p", null, `${resource.data?.scope}:${resource.data?.count}`)
  }

  const { container } = await fixture.mount(createElement(Probe), 3)

  assert.equal(reads, 1)
  assert.equal(container.textContent, "session-1:1")

  // Unrelated re-render with a fresh inline loader closure must not re-fetch.
  await act(async () => {
    bumpRender?.()
  })
  await fixture.flush(3)
  assert.equal(reads, 1)
  assert.equal(container.textContent, "session-1:1")

  // Explicit reload issues one bounded read using the latest closure.
  await act(async () => {
    await triggerReload?.()
  })
  await fixture.flush(3)
  assert.equal(reads, 2)
  assert.equal(container.textContent, "session-1:2")

  // Dependency/session change triggers one fresh read.
  await act(async () => {
    setScopeState?.("session-2")
  })
  await fixture.flush(3)
  assert.equal(reads, 3)
  assert.equal(container.textContent, "session-2:3")

  // Failure settles cleanly with fallback copy and zero spin-retry.
  failNext = true
  await act(async () => {
    await triggerReload?.()
  })
  await fixture.flush(3)
  assert.equal(reads, 4)
  assert.equal(container.textContent, "读取失败，请重试")
})
