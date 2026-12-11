import { act, type ReactNode } from "react"
import type { Root } from "react-dom/client"

export type DomListener = (event: DomEvent) => void

export interface MemoryStorage {
  readonly length: number
  key: (index: number) => string | null
  getItem: (key: string) => string | null
  setItem: (key: string, value: string) => void
  removeItem: (key: string) => void
  clear: () => void
}

export interface DomLocationInit {
  protocol?: string
  hostname?: string
  host?: string
  origin?: string
  port?: string
  pathname?: string
  search?: string
  hash?: string
  href?: string
}

export interface DomLocation {
  protocol: string
  hostname: string
  host: string
  origin: string
  port: string
  pathname: string
  search: string
  hash: string
  href: string
  assign: (url?: string) => void
  replace: (url?: string) => void
}

export class DomNode {
  nodeType: number
  ownerDocument: DomDocument
  parentNode: DomNode | null = null
  childNodes: DomNode[] = []

  constructor(nodeType: number, ownerDocument: DomDocument) {
    this.nodeType = nodeType
    this.ownerDocument = ownerDocument
  }

  appendChild(child: DomNode): DomNode {
    child.parentNode = this
    this.childNodes.push(child)
    this.ownerDocument.notifyObservers(this)
    return child
  }

  insertBefore(child: DomNode, ref: DomNode | null): DomNode {
    child.parentNode = this
    if (!ref) return this.appendChild(child)
    const index = this.childNodes.indexOf(ref)
    if (index === -1) return this.appendChild(child)
    this.childNodes.splice(index, 0, child)
    this.ownerDocument.notifyObservers(this)
    return child
  }

  removeChild(child: DomNode): DomNode {
    const index = this.childNodes.indexOf(child)
    if (index !== -1) this.childNodes.splice(index, 1)
    child.parentNode = null
    this.ownerDocument.notifyObservers(this)
    return child
  }

  remove(): void {
    this.parentNode?.removeChild(this)
  }

  get textContent(): string {
    return this.childNodes.map((child) => child.textContent).join("")
  }

  set textContent(value: string) {
    this.childNodes = value ? [new DomText(value, this.ownerDocument)] : []
    this.ownerDocument.notifyObservers(this)
  }
}

export class DomText extends DomNode {
  data: string

  constructor(data: string, ownerDocument: DomDocument) {
    super(3, ownerDocument)
    this.data = data
  }

  override get textContent(): string {
    return this.data
  }

  override set textContent(value: string) {
    this.data = value
  }

  get nodeValue(): string {
    return this.data
  }

  set nodeValue(value: string) {
    this.data = String(value)
  }
}

export class DomComment extends DomNode {
  data: string

  constructor(data: string, ownerDocument: DomDocument) {
    super(8, ownerDocument)
    this.data = data
  }

  override get textContent(): string {
    return ""
  }
}

export class DomEvent {
  type: string
  bubbles: boolean
  cancelable: boolean
  defaultPrevented = false
  target: unknown = null
  currentTarget: unknown = null
  detail: unknown

  constructor(
    type: string,
    init: { bubbles?: boolean; cancelable?: boolean; detail?: unknown } = {},
  ) {
    this.type = type
    this.bubbles = Boolean(init.bubbles)
    this.cancelable = Boolean(init.cancelable)
    this.detail = init.detail
  }

  preventDefault(): void {
    this.defaultPrevented = true
  }

  stopPropagation(): void {}
}

export class DomElement extends DomNode {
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

  setAttribute(name: string, value: string): void {
    this.attributes.set(name, String(value))
    this.ownerDocument.notifyObservers(this)
  }

  getAttribute(name: string): string | null {
    return this.attributes.get(name) ?? null
  }

  removeAttribute(name: string): void {
    this.attributes.delete(name)
    this.ownerDocument.notifyObservers(this)
  }

  hasAttribute(name: string): boolean {
    return this.attributes.has(name)
  }

  get className(): string {
    return this.attributes.get("class") ?? ""
  }

  set className(value: string) {
    this.setAttribute("class", value)
  }

  getClientRects(): Array<{ width: number; height: number }> {
    if (this.attributes.has("hidden") || this.style.display === "none") return []
    return [{ width: 100, height: 40 }]
  }

  addEventListener(type: string, listener: DomListener): void {
    const set = this.listeners.get(type) ?? new Set<DomListener>()
    set.add(listener)
    this.listeners.set(type, set)
  }

  removeEventListener(type: string, listener: DomListener): void {
    this.listeners.get(type)?.delete(listener)
  }

  dispatchEvent(event: DomEvent): boolean {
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

function matchesSimpleSelector(element: DomElement, selector: string): boolean {
  const parts = selector
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean)
  return parts.some((part) => {
    if (part.startsWith(".")) {
      const targetClass = part.slice(1)
      return element.className.split(/\s+/).includes(targetClass)
    }
    const attrMatches = Array.from(part.matchAll(/\[([^\]=]+)(?:="([^"]*)")?\]/g))
    if (!attrMatches.length) return element.tagName.toLowerCase() === part.toLowerCase()
    const tagPrefix = part.slice(0, part.indexOf("[")).trim()
    if (tagPrefix && element.tagName.toLowerCase() !== tagPrefix.toLowerCase()) return false
    return attrMatches.every(([, attrName, expected]) => {
      if (!attrName) return false
      if (expected === undefined) return element.hasAttribute(attrName)
      return element.getAttribute(attrName) === expected
    })
  })
}

function collectMatching(root: DomNode, selector: string, out: DomElement[] = []): DomElement[] {
  for (const child of root.childNodes) {
    if (child instanceof DomElement) {
      if (matchesSimpleSelector(child, selector)) out.push(child)
      collectMatching(child, selector, out)
    }
  }
  return out
}

export class DomDocument extends DomNode {
  documentElement: DomElement
  body: DomElement
  head: DomElement
  defaultView: Record<string, unknown>
  hidden = false
  title = ""
  activeElement: DomElement
  listeners = new Map<string, Set<DomListener>>()
  onMutate: ((target: DomNode) => void) | null = null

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

  createElement(tagName: string): DomElement {
    return new DomElement(tagName, this)
  }

  createElementNS(_ns: string, tagName: string): DomElement {
    return new DomElement(tagName, this)
  }

  createTextNode(value: string): DomText {
    return new DomText(value, this)
  }

  createComment(value: string): DomComment {
    return new DomComment(value, this)
  }

  querySelector(selector: string): DomElement | null {
    return collectMatching(this.body, selector)[0] ?? null
  }

  querySelectorAll(selector: string): DomElement[] {
    return collectMatching(this.body, selector)
  }

  addEventListener(type: string, listener: DomListener): void {
    const set = this.listeners.get(type) ?? new Set<DomListener>()
    set.add(listener)
    this.listeners.set(type, set)
  }

  removeEventListener(type: string, listener: DomListener): void {
    this.listeners.get(type)?.delete(listener)
  }

  notifyObservers(target: DomNode): void {
    this.onMutate?.(target)
  }
}

export function createMemoryStorage(): MemoryStorage {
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

export function settle(): Promise<void> {
  return new Promise<void>((resolve) => setTimeout(resolve, 0))
}

export async function flush(ticks = 6): Promise<void> {
  await act(async () => {
    for (let i = 0; i < ticks; i++) await settle()
  })
}

export interface DomFixtureOptions {
  storage?: boolean
  location?: DomLocationInit
  globals?: Record<string, unknown>
  windowProps?: Record<string, unknown>
  onMutate?: (target: DomNode) => void
}

export interface DomMount {
  container: DomElement
  root: Root
  render: (node: ReactNode, ticks?: number) => Promise<void>
  close: () => Promise<void>
}

export interface DomFixture {
  window: Record<string, unknown>
  document: DomDocument
  location: DomLocation | null
  localStorage: MemoryStorage | null
  sessionStorage: MemoryStorage | null
  winListeners: Map<string, Set<DomListener>>
  settle: () => Promise<void>
  flush: (ticks?: number) => Promise<void>
  createMount: () => DomMount
  mount: (node: ReactNode, ticks?: number) => Promise<DomMount>
  cleanup: () => Promise<void>
  restore: () => void
  teardown: () => Promise<void>
}

function createLocationObject(init: DomLocationInit): {
  loc: DomLocation
  reset: () => void
} {
  const snapshot = {
    protocol: init.protocol ?? "http:",
    hostname: init.hostname ?? "localhost",
    host: init.host ?? init.hostname ?? "localhost",
    origin: init.origin ?? `${init.protocol ?? "http:"}//${init.host ?? init.hostname ?? "localhost"}`,
    port: init.port ?? "",
    pathname: init.pathname ?? "/",
    search: init.search ?? "",
    hash: init.hash ?? "",
    href: init.href ?? "http://localhost/",
  }
  const loc: DomLocation = {
    ...snapshot,
    assign() {},
    replace() {},
  }
  return {
    loc,
    reset: () => {
      Object.assign(loc, snapshot)
    },
  }
}

export async function createDomFixture(options: DomFixtureOptions = {}): Promise<DomFixture> {
  const winListeners = new Map<string, Set<DomListener>>()
  const localStore = options.storage ? createMemoryStorage() : null
  const sessionStore = options.storage ? createMemoryStorage() : null
  const locationEntry = options.location ? createLocationObject(options.location) : null

  const win: Record<string, unknown> = {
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
    getComputedStyle: (element?: DomElement) => ({
      visibility: element?.style.visibility || "visible",
      getPropertyValue: () => "",
    }),
  }

  const doc = new DomDocument(win)
  if (options.onMutate) {
    doc.onMutate = options.onMutate
  }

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
  if (localStore && sessionStore) {
    win.localStorage = localStore
    win.sessionStorage = sessionStore
  }
  if (locationEntry) {
    win.location = locationEntry.loc
  }
  if (options.windowProps) {
    Object.assign(win, options.windowProps)
  }

  // Record prior property descriptors so teardown and setup rollback leave globalThis untouched.
  const savedDescriptors = new Map<string, PropertyDescriptor | undefined>()
  let restored = false
  const restore = (): void => {
    if (restored) return
    restored = true
    for (const [key, descriptor] of Array.from(savedDescriptors.entries()).reverse()) {
      if (descriptor === undefined) {
        Reflect.deleteProperty(globalThis, key)
      } else {
        Object.defineProperty(globalThis, key, descriptor)
      }
    }
  }

  const defineGlobal = (key: string, value: unknown) => {
    const hadKey = savedDescriptors.has(key)
    const prev = hadKey ? undefined : Object.getOwnPropertyDescriptor(globalThis, key)
    Object.defineProperty(globalThis, key, { configurable: true, writable: true, value })
    if (!hadKey) {
      savedDescriptors.set(key, prev)
    }
  }

  let createRoot: typeof import("react-dom/client").createRoot
  try {
    defineGlobal("window", win)
    defineGlobal("document", doc)
    defineGlobal("Node", DomNode)
    defineGlobal("Element", DomElement)
    defineGlobal("HTMLElement", DomElement)
    defineGlobal("Event", DomEvent)
    defineGlobal("getComputedStyle", win.getComputedStyle)
    defineGlobal("IS_REACT_ACT_ENVIRONMENT", true)

    if (localStore && sessionStore) {
      defineGlobal("localStorage", localStore)
      defineGlobal("sessionStorage", sessionStore)
    }
    if (locationEntry) {
      defineGlobal("location", locationEntry.loc)
    }
    if (options.globals) {
      for (const [key, value] of Object.entries(options.globals)) {
        win[key] = value
        defineGlobal(key, value)
      }
    }

    // Import react-dom/client only after DOM and IS_REACT_ACT_ENVIRONMENT globals exist.
    ;({ createRoot } = await import("react-dom/client"))
  } catch (error) {
    restore()
    throw error
  }

  const activeMounts = new Set<DomMount>()

  const createMount = (): DomMount => {
    const container = doc.createElement("div")
    doc.body.appendChild(container)
    const root = createRoot(container as unknown as Element)
    let closed = false

    const mountHandle: DomMount = {
      container,
      root,
      render: async (node: ReactNode, ticks?: number) => {
        await act(async () => {
          root.render(node)
        })
        await flush(ticks)
      },
      close: async () => {
        if (closed) return
        closed = true
        activeMounts.delete(mountHandle)
        try {
          await act(async () => root.unmount())
        } finally {
          container.remove()
        }
      },
    }
    activeMounts.add(mountHandle)
    return mountHandle
  }

  const mount = async (node: ReactNode, ticks?: number): Promise<DomMount> => {
    const mountHandle = createMount()
    await mountHandle.render(node, ticks)
    return mountHandle
  }

  const cleanup = async (): Promise<void> => {
    let firstError: unknown
    let hasError = false
    for (const mountHandle of Array.from(activeMounts)) {
      try {
        await mountHandle.close()
      } catch (error) {
        if (!hasError) {
          hasError = true
          firstError = error
        }
      }
    }
    while (doc.body.childNodes.length) {
      const first = doc.body.childNodes[0]
      if (!first) break
      doc.body.removeChild(first)
    }
    localStore?.clear()
    sessionStore?.clear()
    winListeners.clear()
    doc.listeners.clear()
    locationEntry?.reset()
    if (hasError) throw firstError
  }

  const teardown = async (): Promise<void> => {
    try {
      await cleanup()
    } finally {
      restore()
    }
  }

  return {
    window: win,
    document: doc,
    location: locationEntry?.loc ?? null,
    localStorage: localStore,
    sessionStorage: sessionStore,
    winListeners,
    settle,
    flush,
    createMount,
    mount,
    cleanup,
    restore,
    teardown,
  }
}
