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
  constructor(type: string, init: { bubbles?: boolean; cancelable?: boolean } = {}) {
    this.type = type
    this.bubbles = Boolean(init.bubbles)
    this.cancelable = Boolean(init.cancelable)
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
  hostname: "admin.xa.localhost",
  host: "admin.xa.localhost",
  port: "",
  pathname: "/",
  search: "",
  hash: "#/dashboard",
  href: "http://admin.xa.localhost/#/dashboard",
  assign() {},
  replace() {},
}
const winListeners = new Map<string, Set<DomListener>>()
const win: Record<string, unknown> = {
  location: loc,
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
}
const doc = new DomDocument(win)
Object.assign(win, {
  window: win,
  self: win,
  document: doc,
  localStorage: localStore,
  sessionStorage: sessionStore,
  Node: DomNode,
  Element: DomElement,
  HTMLElement: DomElement,
  HTMLIFrameElement: class extends DomElement {},
  Event: DomEvent,
})
Object.defineProperties(globalThis, {
  window: { configurable: true, value: win },
  document: { configurable: true, value: doc },
  localStorage: { configurable: true, value: localStore },
  sessionStorage: { configurable: true, value: sessionStore },
  location: { configurable: true, value: loc },
  Node: { configurable: true, value: DomNode },
  Element: { configurable: true, value: DomElement },
  HTMLElement: { configurable: true, value: DomElement },
  Event: { configurable: true, value: DomEvent },
  IS_REACT_ACT_ENVIRONMENT: { configurable: true, value: true },
})

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@xa/shared"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

const sharedMod = await server.ssrLoadModule("@xa/shared")
const businessMod = await server.ssrLoadModule("/src/components/business.tsx")
const authMod = await server.ssrLoadModule("/src/lib/auth.ts")
const requestMod = await server.ssrLoadModule("/src/api/request.ts")
const { createRoot } = await import("react-dom/client")

const originalFetch = globalThis.fetch
const settle = () => new Promise<void>((resolvePromise) => setTimeout(resolvePromise, 0))
async function flush() {
  await act(async () => {
    for (let i = 0; i < 6; i++) await settle()
  })
}

let activeClose: (() => Promise<void>) | null = null
afterEach(async () => {
  await activeClose?.()
  activeClose = null
  globalThis.fetch = originalFetch
  sharedMod.clearSession("admin")
  localStore.clear()
  sessionStore.clear()
  winListeners.clear()
})

function loginAdmin(username = "admin1", token = "tok-1", storeSlug = "shenglang") {
  sharedMod.persistSession("admin", {
    store_slug: storeSlug,
    token,
    refresh: "ref-1",
    user: { id: 10, username, role: "admin", permissions: ["order:view"] },
  })
}

test("admin profile & groupAccess lifecycle: bounded reads, completion, explicit reload, store/session change, and error copy", async () => {
  loginAdmin("admin1", "tok-1", "shenglang")

  const profileRequests: string[] = []
  const groupRequests: string[] = []
  let failProfile = false
  let profileNickname = "声浪超管"

  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/admin/auth/profile")) {
      profileRequests.push(url)
      if (profileRequests.length > 20) {
        return new Response(JSON.stringify({ code: 500, msg: "loop guard" }), { status: 500 })
      }
      if (failProfile) {
        return new Response(JSON.stringify({ code: 500, msg: "权限服务暂时不可用" }), { status: 500 })
      }
      const session = sharedMod.getSession("admin")
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            id: session.user?.id ?? 10,
            username: session.user?.username ?? "admin1",
            nickname: profileNickname,
            role: "admin",
            permissions: ["order:view", "dashboard:view"],
            is_superuser: false,
            roles: [{ id: 1, code: "ADMIN", name: "门店管理员" }],
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/admin/user-groups/")) {
      groupRequests.push(url)
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { list: [{ id: 1, name: "VIP" }], total: 1, page: 1, page_size: 1 } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  let reloadProfile: (() => Promise<void>) | null = null
  let bumpUi: (() => void) | null = null
  let storeStatus = "ACTIVE"

  function AdminProfileHarness() {
    const auth = authMod.useAdminAuth()
    const [uiTick, setUiTick] = useState(0)
    bumpUi = () => setUiTick((n) => n + 1)
    const slug = sharedMod.getStoreSlug()

    // Mirrors AdminApplication profile + groupAccess callers in fronted/admin/src/App.tsx
    const profile = businessMod.useLoad(async () => {
      if (!auth.token) return null
      const value = (await requestMod.request({ url: "/auth/profile" })).data
      sharedMod.updateProfile("admin", value)
      return value
    }, [auth.token ? auth.revision : "signed-out"])

    const groupAccess = businessMod.useLoad(async () => {
      if (!auth.token || !profile.data || storeStatus !== "ACTIVE") return false
      const result = await requestMod.request({ url: "/user-groups/", params: { page_size: 1 } })
      return Array.isArray(result.data?.list)
    }, [slug, storeStatus, Boolean(profile.data), auth.sessionId])

    reloadProfile = profile.reload
    if (profile.loading && !profile.data) return createElement("p", null, "loading-profile")
    if (profile.error && !profile.data) {
      return createElement("div", { role: "alert" }, `暂时无法读取后台权限:${profile.error}`)
    }
    return createElement(
      "div",
      null,
      `ready:${profile.data?.nickname || ""}:groups=${String(groupAccess.data)}:tick=${uiTick}:err=${profile.error}`,
    )
  }

  const container = doc.createElement("div")
  doc.body.appendChild(container)
  const root = createRoot(container as unknown as Element)
  activeClose = async () => {
    await act(async () => root.unmount())
    container.remove()
  }

  await act(async () => {
    root.render(createElement(AdminProfileHarness))
  })
  await flush()

  // 1. Bounded reads & 2. Render completion
  assert.equal(profileRequests.length, 1, `expected 1 profile read, got ${profileRequests.length}`)
  assert.equal(groupRequests.length, 1, `expected 1 groupAccess read, got ${groupRequests.length}`)
  assert.match(container.textContent, /^ready:声浪超管:groups=true:tick=0:err=$/)

  // Unrelated re-render with fresh inline loaders must NOT re-fetch
  await act(async () => {
    bumpUi?.()
  })
  await flush()
  assert.equal(profileRequests.length, 1)
  assert.equal(groupRequests.length, 1)
  assert.match(container.textContent, /^ready:声浪超管:groups=true:tick=1:err=$/)

  // 3. Explicit refresh re-fetches once and keeps snapshot while refreshing
  profileNickname = "声浪超管-已刷新"
  await act(async () => {
    await reloadProfile?.()
  })
  await flush()
  assert.equal(profileRequests.length, 2)
  assert.match(container.textContent, /^ready:声浪超管-已刷新:groups=true:tick=1:err=$/)

  // 4a. Session change triggers a fresh bounded fetch
  profileNickname = "兴安新会话"
  await act(async () => {
    loginAdmin("admin2", "tok-2", "shenglang")
  })
  await flush()
  assert.equal(profileRequests.length, 3)
  assert.equal(groupRequests.length, 2)
  assert.match(container.textContent, /^ready:兴安新会话:groups=true/)

  // 4b. Store change triggers a fresh bounded fetch
  profileNickname = "兴安门店"
  await act(async () => {
    loginAdmin("admin2", "tok-2", "xinan")
  })
  await flush()
  assert.equal(profileRequests.length, 4)
  assert.equal(groupRequests.length, 3, `text=${container.textContent}`)
  assert.match(container.textContent, /^ready:兴安门店:groups=true/)

  // 5. Error state settles cleanly with existing copy and zero spin-retry
  failProfile = true
  await act(async () => {
    loginAdmin("admin3", "tok-3", "xinan")
  })
  await flush()
  assert.equal(profileRequests.length, 5)
  assert.equal(container.textContent, "暂时无法读取后台权限:权限服务暂时不可用")

  // Recovery retry succeeds once, then refresh failure preserves snapshot while surfacing error
  failProfile = false
  profileNickname = "恢复成功"
  await act(async () => {
    await reloadProfile?.()
  })
  await flush()
  assert.equal(profileRequests.length, 6)
  assert.match(container.textContent, /^ready:恢复成功:groups=true/)

  failProfile = true
  await act(async () => {
    await reloadProfile?.()
  })
  await flush()
  assert.equal(profileRequests.length, 7)
  assert.match(container.textContent, /^ready:恢复成功:groups=true:tick=1:err=权限服务暂时不可用$/)
})

test("admin useLoad cancels stale in-flight responses when scope changes", async () => {
  loginAdmin("admin1", "tok-1", "shenglang")
  const pending: Array<{ scope: string; resolve: (value: string) => void }> = []
  let setScopeState: ((value: string) => void) | null = null

  function StaleProbe() {
    const [scope, setScope] = useState("a")
    setScopeState = setScope
    const state = businessMod.useLoad(
      () =>
        new Promise<string>((resolvePromise) => {
          pending.push({ scope, resolve: resolvePromise })
        }),
      [scope],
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
    root.render(createElement(StaleProbe))
  })
  await flush()
  assert.equal(pending.length, 1)
  assert.equal(pending[0].scope, "a")

  await act(async () => {
    setScopeState?.("b")
  })
  await flush()
  assert.equal(pending.length, 2)
  assert.equal(pending[1].scope, "b")

  // Resolve newer scope first, then older stale scope; older response must be ignored.
  await act(async () => {
    pending[1].resolve("fresh-b")
  })
  await flush()
  assert.equal(container.textContent, "value:fresh-b")

  await act(async () => {
    pending[0].resolve("stale-a")
  })
  await flush()
  assert.equal(container.textContent, "value:fresh-b")
})
