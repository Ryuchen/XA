import assert from "node:assert/strict"
import { afterEach, test } from "node:test"
import { act, createElement, useState } from "react"
import { useResource } from "../src/hooks.ts"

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

const win: Record<string, unknown> = {
  addEventListener() {},
  removeEventListener() {},
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
}
const doc = new DomDocument(win)
Object.assign(win, {
  window: win,
  self: win,
  document: doc,
  Node: DomNode,
  Element: DomElement,
  HTMLElement: DomElement,
  HTMLIFrameElement: class extends DomElement {},
  Event: DomEvent,
})
Object.defineProperties(globalThis, {
  window: { configurable: true, value: win },
  document: { configurable: true, value: doc },
  Node: { configurable: true, value: DomNode },
  Element: { configurable: true, value: DomElement },
  HTMLElement: { configurable: true, value: DomElement },
  Event: { configurable: true, value: DomEvent },
  IS_REACT_ACT_ENVIRONMENT: { configurable: true, value: true },
})

const { createRoot } = await import("react-dom/client")
const settle = () => new Promise<void>((resolve) => setTimeout(resolve, 0))
async function flush() {
  await act(async () => {
    await settle()
    await settle()
    await settle()
  })
}

let activeClose: (() => Promise<void>) | null = null
afterEach(async () => {
  await activeClose?.()
  activeClose = null
})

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

  const container = doc.createElement("div")
  doc.body.appendChild(container)
  const root = createRoot(container as unknown as Element)
  activeClose = async () => {
    await act(async () => root.unmount())
    container.remove()
  }

  await act(async () => {
    root.render(createElement(Probe))
  })
  await flush()

  assert.equal(reads, 1)
  assert.equal(container.textContent, "session-1:1")

  // Unrelated re-render with a fresh inline loader closure must not re-fetch.
  await act(async () => {
    bumpRender?.()
  })
  await flush()
  assert.equal(reads, 1)
  assert.equal(container.textContent, "session-1:1")

  // Explicit reload issues one bounded read using the latest closure.
  await act(async () => {
    await triggerReload?.()
  })
  await flush()
  assert.equal(reads, 2)
  assert.equal(container.textContent, "session-1:2")

  // Dependency/session change triggers one fresh read.
  await act(async () => {
    setScopeState?.("session-2")
  })
  await flush()
  assert.equal(reads, 3)
  assert.equal(container.textContent, "session-2:3")

  // Failure settles cleanly with fallback copy and zero spin-retry.
  failNext = true
  await act(async () => {
    await triggerReload?.()
  })
  await flush()
  assert.equal(reads, 4)
  assert.equal(container.textContent, "读取失败，请重试")
})
