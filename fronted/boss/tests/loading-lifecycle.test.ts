import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement, useState } from "react"
import { createServer } from "vite"

class DomNode {
  nodeType: number
  ownerDocument: DomDocument
  parentNode: DomNode | null = null
  childNodes: DomNode[] = []
  constructor(nodeType: number, ownerDocument: DomDocument) {
    this.nodeType = nodeType
    this.ownerDocument = ownerDocument
  }
  appendChild(child: DomNode) {
    child.parentNode = this
    this.childNodes.push(child)
    return child
  }
  insertBefore(child: DomNode, ref: DomNode | null) {
    child.parentNode = this
    if (!ref) return this.appendChild(child)
    const index = this.childNodes.indexOf(ref)
    if (index === -1) return this.appendChild(child)
    this.childNodes.splice(index, 0, child)
    return child
  }
  removeChild(child: DomNode) {
    const index = this.childNodes.indexOf(child)
    if (index !== -1) this.childNodes.splice(index, 1)
    child.parentNode = null
    return child
  }
  remove() {
    this.parentNode?.removeChild(this)
  }
  get textContent(): string {
    return this.childNodes.map((child) => child.textContent).join("")
  }
  set textContent(value: string) {
    this.childNodes = value ? [new DomText(value, this.ownerDocument)] : []
  }
}

class DomText extends DomNode {
  data: string
  constructor(data: string, ownerDocument: DomDocument) {
    super(3, ownerDocument)
    this.data = data
  }
  override get textContent() {
    return this.data
  }
  override set textContent(value: string) {
    this.data = value
  }
  get nodeValue() {
    return this.data
  }
  set nodeValue(value: string) {
    this.data = String(value)
  }
}

class DomComment extends DomNode {
  data: string
  constructor(data: string, ownerDocument: DomDocument) {
    super(8, ownerDocument)
    this.data = data
  }
  override get textContent() {
    return ""
  }
}

class DomEvent {
  type: string
  bubbles: boolean
  cancelable: boolean
  defaultPrevented = false
  target: unknown = null
  currentTarget: unknown = null
  detail: unknown
  constructor(type: string, init: { bubbles?: boolean; cancelable?: boolean; detail?: unknown } = {}) {
    this.type = type
    this.bubbles = Boolean(init.bubbles)
    this.cancelable = Boolean(init.cancelable)
    this.detail = init.detail
  }
  preventDefault() {
    this.defaultPrevented = true
  }
  stopPropagation() {}
}

type DomListener = (event: DomEvent) => void

class DomElement extends DomNode {
  tagName: string
  style: Record<string, string> = {}
  classList = {
    contains: () => false,
    add() {},
    remove() {},
    toggle: () => false,
  }
  attributes = new Map<string, string>()
  listeners = new Map<string, Set<DomListener>>()
  constructor(tagName: string, ownerDocument: DomDocument) {
    super(1, ownerDocument)
    this.tagName = tagName.toUpperCase()
  }
  setAttribute(name: string, value: string) {
    this.attributes.set(name, String(value))
  }
  getAttribute(name: string) {
    return this.attributes.get(name) ?? null
  }
  removeAttribute(name: string) {
    this.attributes.delete(name)
  }
  hasAttribute(name: string) {
    return this.attributes.has(name)
  }
  addEventListener(type: string, listener: DomListener) {
    const set = this.listeners.get(type) ?? new Set<DomListener>()
    set.add(listener)
    this.listeners.set(type, set)
  }
  removeEventListener(type: string, listener: DomListener) {
    this.listeners.get(type)?.delete(listener)
  }
  dispatchEvent(event: DomEvent) {
    event.target ??= this
    let current: DomNode | null = this
    while (current) {
      if (current instanceof DomElement) {
        event.currentTarget = current
        for (const listener of current.listeners.get(event.type) ?? []) listener(event)
      }
      current = event.bubbles ? current.parentNode : null
    }
    return !event.defaultPrevented
  }
}

class DomDocument extends DomNode {
  documentElement: DomElement
  body: DomElement
  head: DomElement
  defaultView: Record<string, unknown>
  hidden = false
  title = ""
  activeElement: DomElement
  listeners = new Map<string, Set<DomListener>>()
  constructor(defaultView: Record<string, unknown>) {
    super(9, null as unknown as DomDocument)
    this.ownerDocument = this
    this.defaultView = defaultView
    this.documentElement = new DomElement("html", this)
    this.head = new DomElement("head", this)
    this.body = new DomElement("body", this)
    this.documentElement.appendChild(this.head)
    this.documentElement.appendChild(this.body)
    this.activeElement = this.body
  }
  createElement(tagName: string) {
    return new DomElement(tagName, this)
  }
  createElementNS(_ns: string, tagName: string) {
    return new DomElement(tagName, this)
  }
  createTextNode(value: string) {
    return new DomText(value, this)
  }
  createComment(value: string) {
    return new DomComment(value, this)
  }
  querySelector() {
    return null
  }
  addEventListener(type: string, listener: DomListener) {
    const set = this.listeners.get(type) ?? new Set<DomListener>()
    set.add(listener)
    this.listeners.set(type, set)
  }
  removeEventListener(type: string, listener: DomListener) {
    this.listeners.get(type)?.delete(listener)
  }
}

function makeStorage() {
  const map = new Map<string, string>()
  return {
    get length() {
      return map.size
    },
    key: (index: number) => Array.from(map.keys())[index] ?? null,
    getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => {
      map.set(key, String(value))
    },
    removeItem: (key: string) => {
      map.delete(key)
    },
    clear: () => {
      map.clear()
    },
  }
}

const localStore = makeStorage()
const sessionStore = makeStorage()
const loc = {
  hostname: "sl.xa.localhost",
  host: "sl.xa.localhost",
  origin: "http://sl.xa.localhost",
  port: "",
  pathname: "/boss/",
  search: "",
  hash: "#/orders",
  href: "http://sl.xa.localhost/boss/#/orders",
  assign() {},
  replace() {},
}
const winListeners = new Map<string, Set<DomListener>>()
const win: Record<string, unknown> = {
  location: loc,
  setTimeout: globalThis.setTimeout.bind(globalThis),
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  setInterval: globalThis.setInterval.bind(globalThis),
  clearInterval: globalThis.clearInterval.bind(globalThis),
  addEventListener(type: string, listener: DomListener) {
    const set = winListeners.get(type) ?? new Set<DomListener>()
    set.add(listener)
    winListeners.set(type, set)
  },
  removeEventListener(type: string, listener: DomListener) {
    winListeners.get(type)?.delete(listener)
  },
  dispatchEvent(event: DomEvent) {
    for (const listener of winListeners.get(event.type) ?? []) listener(event)
    return true
  },
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
}
const doc = new DomDocument(win)
Object.assign(win, {
  window: win,
  self: win,
  document: doc,
  localStorage: localStore,
  sessionStorage: sessionStore,
  history: { state: null, replaceState() {} },
  navigator: { onLine: true },
  Node: DomNode,
  Element: DomElement,
  HTMLElement: DomElement,
  HTMLIFrameElement: class extends DomElement {},
  Event: DomEvent,
  CustomEvent: DomEvent,
})
Object.defineProperties(globalThis, {
  window: { configurable: true, value: win },
  document: { configurable: true, value: doc },
  localStorage: { configurable: true, value: localStore },
  sessionStorage: { configurable: true, value: sessionStore },
  location: { configurable: true, value: loc },
  history: { configurable: true, value: win.history },
  navigator: { configurable: true, value: win.navigator },
  Node: { configurable: true, value: DomNode },
  Element: { configurable: true, value: DomElement },
  HTMLElement: { configurable: true, value: DomElement },
  Event: { configurable: true, value: DomEvent },
  CustomEvent: { configurable: true, value: DomEvent },
  IS_REACT_ACT_ENVIRONMENT: { configurable: true, value: true },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@xa/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

const { StoreGate, clearSession, persistSession } = await server.ssrLoadModule("@xa/shared")
const { MemoryRouter } = await server.ssrLoadModule("react-router")
const { useLoad } = await server.ssrLoadModule("/src/business/ui.tsx")
const { OrdersPage } = await server.ssrLoadModule("/src/business/orders.tsx")
const { createRoot } = await import("react-dom/client")

const originalFetch = globalThis.fetch
const settle = () => new Promise<void>((resolve) => setTimeout(resolve, 0))
async function flush() {
  await act(async () => {
    await settle()
    await settle()
    await settle()
  })
}
function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}
function findButton(container: DomNode, label: string) {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing button: ${label}\n${container.textContent}`)
  return found
}
async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await settle()
  })
  await flush()
}

let activeClose: (() => Promise<void>) | null = null
afterEach(async () => {
  await activeClose?.()
  activeClose = null
  globalThis.fetch = originalFetch
  clearSession("boss")
  localStore.clear()
  sessionStore.clear()
  winListeners.clear()
  loc.hostname = "sl.xa.localhost"
  loc.host = "sl.xa.localhost"
  loc.origin = "http://sl.xa.localhost"
  loc.href = "http://sl.xa.localhost/boss/#/orders"
})

function loginBoss(id = 101, token = "boss-tok-1") {
  persistSession("boss", {
    token,
    refresh: "boss-ref-1",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function storeEnvelope(slug = "shenglang") {
  return {
    code: 0,
    msg: "ok",
    data: {
      id: slug === "shenglang" ? 1 : 2,
      slug,
      name: slug === "shenglang" ? "声浪电竞" : "兴安电竞",
      currency_name: slug === "shenglang" ? "浪花" : "店币",
      status: "ACTIVE",
      is_active: true,
      boss_url: "/",
      provider_url: "/player/",
      admin_url: "/admin/",
    },
  }
}

function orderRow(id: number, orderNo: string, status = "GRABBED") {
  return {
    id,
    order_no: orderNo,
    entity_no: orderNo,
    status,
    payment_status: "PAID",
    amount: 1000,
    coin_units_per_coin: 10,
    service_name_snapshot: "王者荣耀排位陪玩",
    game_category_name: "王者荣耀",
    provider_name_snapshot: "小浪",
    fulfillment: "1小时",
    created_at: "2026-12-11T02:00:00Z",
    allowed_actions: [],
  }
}

test("boss OrdersPage lifecycle: bounded initial read, render completion, explicit refresh, filter/store/session change, and error copy", async () => {
  loginBoss(101, "boss-tok-1")

  const orderRequests: string[] = []
  let failOrders = false
  let currentRows = [orderRow(1, "ORD-20261211-001", "GRABBED")]

  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) {
      const slug = loc.hostname.startsWith("xa.") ? "xinan" : "shenglang"
      return new Response(JSON.stringify(storeEnvelope(slug)), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    }
    if (url.includes("/orders/orders/")) {
      orderRequests.push(url)
      if (orderRequests.length > 20) {
        return new Response(JSON.stringify({ code: 500, msg: "loop guard" }), { status: 500 })
      }
      if (failOrders) {
        return new Response(JSON.stringify({ code: 500, msg: "订单列表加载异常" }), { status: 500 })
      }
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { results: currentRows, count: currentRows.length } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const container = doc.createElement("div")
  doc.body.appendChild(container)
  const root = createRoot(container as unknown as Element)
  activeClose = async () => {
    await act(async () => root.unmount())
    container.remove()
  }

  await act(async () => {
    root.render(
      createElement(
        MemoryRouter,
        { initialEntries: ["/orders"] },
        createElement(StoreGate, { role: "boss" }, createElement(OrdersPage)),
      ),
    )
  })
  await flush()

  // 1. Bounded initial read & 2. Render completion
  assert.equal(orderRequests.length, 1, `expected 1 order list read, got ${orderRequests.length}`)
  assert.match(orderRequests[0], /\/orders\/orders\/\?status=all$/)
  assert.match(container.textContent, /ORD-20261211-001/)
  assert.match(container.textContent, /1 笔订单/)

  // Local client-only toggle (只看礼物单) must not trigger any backend re-fetch
  await click(findButton(container, "只看礼物单"))
  assert.equal(orderRequests.length, 1)
  assert.match(container.textContent, /0 笔订单/)
  await click(findButton(container, "只看礼物单 ✓"))
  assert.equal(orderRequests.length, 1)

  // 3. Explicit refresh (via boss:changed event, which invokes load.reload()) must re-fetch ONCE
  currentRows = [
    orderRow(1, "ORD-20261211-001", "GRABBED"),
    orderRow(2, "ORD-20261211-002", "IN_SERVICE"),
  ]
  await act(async () => {
    win.dispatchEvent(new DomEvent("boss:changed"))
  })
  await flush()
  assert.equal(orderRequests.length, 2, `expected reload() to issue 1 refresh, got ${orderRequests.length}`)
  assert.match(container.textContent, /ORD-20261211-002/)
  assert.match(container.textContent, /2 笔订单/)

  // 4a. Query / filter tab change triggers 1 bounded fetch for the new status
  currentRows = [orderRow(3, "ORD-20261211-003", "PENDING")]
  await click(findButton(container, "待接单"))
  assert.equal(orderRequests.length, 3)
  assert.match(orderRequests[2], /\/orders\/orders\/\?status=pending$/)
  assert.match(container.textContent, /ORD-20261211-003/)

  // 4b. Session change triggers a fresh bounded fetch
  currentRows = [orderRow(4, "ORD-20261211-004", "PENDING")]
  await act(async () => {
    loginBoss(102, "boss-tok-2")
  })
  await flush()
  assert.equal(orderRequests.length, 4)
  assert.match(container.textContent, /ORD-20261211-004/)

  // 5. Error state surfaces existing copy and does not spin-retry infinitely; manual retry issues 1 fetch
  failOrders = true
  await act(async () => {
    win.dispatchEvent(new DomEvent("boss:changed"))
  })
  await flush()
  assert.equal(orderRequests.length, 5)
  assert.match(container.textContent, /订单暂时没有加载成功/)
  assert.match(container.textContent, /订单列表加载异常/)

  failOrders = false
  currentRows = [orderRow(5, "ORD-20261211-005", "PENDING")]
  await click(findButton(container, "重新加载"))
  assert.equal(orderRequests.length, 6)
  assert.match(container.textContent, /ORD-20261211-005/)

  // OrderSyncBar manual refresh button also triggers exactly 1 refresh
  currentRows = [orderRow(6, "ORD-20261211-006", "PENDING")]
  await click(findButton(container, "刷新状态"))
  assert.equal(orderRequests.length, 7)
  assert.match(container.textContent, /ORD-20261211-006/)
})

test("boss useLoad hook: store slug and session revision changes invalidate scope and trigger one bounded read", async () => {
  loginBoss(201, "tok-a")
  let reads = 0
  let triggerReload: (() => void) | null = null
  let bumpTick: (() => void) | null = null

  function HookProbe() {
    const [tick, setTick] = useState(0)
    bumpTick = () => setTick((n) => n + 1)
    const state = useLoad(
      async () => {
        reads += 1
        return { read: reads, tickSeen: tick }
      },
      [],
      false,
    )
    triggerReload = state.reload
    if (state.loading) return createElement("p", null, "loading")
    if (state.error) return createElement("p", { role: "alert" }, state.error)
    return createElement("p", null, `ok:${state.data?.read}:${state.data?.tickSeen}`)
  }

  const container = doc.createElement("div")
  doc.body.appendChild(container)
  const root = createRoot(container as unknown as Element)
  activeClose = async () => {
    await act(async () => root.unmount())
    container.remove()
  }

  await act(async () => {
    root.render(createElement(HookProbe))
  })
  await flush()
  assert.equal(reads, 1)
  assert.equal(container.textContent, "ok:1:0")

  // Re-render with new inline loader must not loop
  await act(async () => {
    bumpTick?.()
  })
  await flush()
  assert.equal(reads, 1)

  // Manual reload() must re-fetch once and read latest closure
  await act(async () => {
    triggerReload?.()
  })
  await flush()
  assert.equal(reads, 2)
  assert.equal(container.textContent, "ok:2:1")

  // Store slug change + re-render triggers 1 fresh bounded read
  loc.hostname = "xa.xa.localhost"
  loc.host = "xa.xa.localhost"
  loc.origin = "http://xa.xa.localhost"
  loc.href = "http://xa.xa.localhost/boss/#/orders"
  await act(async () => {
    loginBoss(202, "tok-b")
  })
  await flush()
  assert.equal(reads, 3)
  assert.equal(container.textContent, "ok:3:1")
})

test("boss OrdersPage guest boundary: issues zero order reads and shows login prompt", async () => {
  clearSession("boss")
  let orderReads = 0
  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) {
      return new Response(JSON.stringify(storeEnvelope("shenglang")), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    }
    if (url.includes("/orders/orders/")) {
      orderReads += 1
      return new Response(JSON.stringify({ code: 0, msg: "ok", data: { results: [], count: 0 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const { GuestDataBoundary } = await server.ssrLoadModule("/src/business/ui.tsx")
  const container = doc.createElement("div")
  doc.body.appendChild(container)
  const root = createRoot(container as unknown as Element)
  activeClose = async () => {
    await act(async () => root.unmount())
    container.remove()
  }

  await act(async () => {
    root.render(
      createElement(
        MemoryRouter,
        { initialEntries: ["/orders"] },
        createElement(
          StoreGate,
          { role: "boss" },
          createElement(GuestDataBoundary, null, createElement(OrdersPage)),
        ),
      ),
    )
  })
  await flush()

  assert.equal(orderReads, 0)
  assert.match(container.textContent, /登录后查看具体数据/)
})

test("boss useLoad cancels stale in-flight responses when scope changes", async () => {
  loginBoss(301, "tok-c")
  const pending: Array<{ status: string; resolve: (value: string) => void }> = []
  let setStatusState: ((value: string) => void) | null = null

  function StaleBossProbe() {
    const [status, setStatus] = useState("all")
    setStatusState = setStatus
    const state = useLoad(
      () =>
        new Promise<string>((resolvePromise) => {
          pending.push({ status, resolve: resolvePromise })
        }),
      [status],
      false,
    )
    if (state.loading) return createElement("p", null, "loading")
    return createElement("p", null, `value:${state.data}`)
  }

  const container = doc.createElement("div")
  doc.body.appendChild(container)
  const root = createRoot(container as unknown as Element)
  activeClose = async () => {
    await act(async () => root.unmount())
    container.remove()
  }

  await act(async () => {
    root.render(createElement(StaleBossProbe))
  })
  await flush()
  assert.equal(pending.length, 1)
  assert.equal(pending[0].status, "all")

  await act(async () => {
    setStatusState?.("pending")
  })
  await flush()
  assert.equal(pending.length, 2)
  assert.equal(pending[1].status, "pending")

  await act(async () => {
    pending[1].resolve("fresh-pending")
  })
  await flush()
  assert.equal(container.textContent, "value:fresh-pending")

  await act(async () => {
    pending[0].resolve("stale-all")
  })
  await flush()
  assert.equal(container.textContent, "value:fresh-pending")
})
