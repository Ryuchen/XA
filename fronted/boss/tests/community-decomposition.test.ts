/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, afterEach, test } from "node:test"
import { fileURLToPath } from "node:url"
import { act, createElement } from "react"
import { createServer, type Plugin } from "vite"
import {
  createDomFixture,
  DomElement,
  DomEvent,
  type DomNode,
} from "../../shared/tests/dom-fixture.ts"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"
import { importsNamedSymbolFrom } from "../../shared/tests/ts-module-graph.ts"

const fixture = await createDomFixture({
  storage: true,
  location: {
    hostname: "sl.xa.localhost",
    host: "sl.xa.localhost",
    origin: "http://sl.xa.localhost",
    port: "",
    pathname: "/boss/",
    search: "",
    hash: "#/points",
    href: "http://sl.xa.localhost/boss/#/points",
  },
  globals: {
    history: { state: null, replaceState() {} },
    navigator: { onLine: true },
    CustomEvent: DomEvent,
  },
  windowProps: {
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    setInterval: globalThis.setInterval.bind(globalThis),
    clearInterval: globalThis.clearInterval.bind(globalThis),
    matchMedia: () => ({
      matches: false,
      addEventListener() {},
      removeEventListener() {},
    }),
  },
})

const dialogStubId = "\0test-boss-community-dialog-stub"
const selectStubId = "\0test-boss-community-select-stub"
const uiWrapperStubPlugin: Plugin = {
  name: "test-boss-community-ui-stubs",
  enforce: "pre",
  resolveId(source) {
    if (
      source === "@/components/ui/dialog" ||
      source.endsWith("/components/ui/dialog") ||
      source.endsWith("/components/ui/dialog.tsx")
    ) {
      return dialogStubId
    }
    if (
      source === "@/components/ui/select" ||
      source.endsWith("/components/ui/select") ||
      source.endsWith("/components/ui/select.tsx")
    ) {
      return selectStubId
    }
    return null
  },
  load(id) {
    if (id === dialogStubId) {
      return `
        import { createElement } from "react"
        export function Dialog({ open = false, children }) {
          if (!open) return null
          return createElement("div", { "data-slot": "dialog" }, children)
        }
        export function DialogTrigger({ children }) { return children }
        export function DialogPortal({ children }) { return children }
        export function DialogOverlay() { return null }
        export function DialogClose({ children }) { return children }
        export function DialogContent({ children }) {
          return createElement("div", { "data-slot": "dialog-content", role: "dialog" }, children)
        }
        export function DialogHeader({ children }) { return createElement("div", { "data-slot": "dialog-header" }, children) }
        export function DialogFooter({ children }) { return createElement("div", { "data-slot": "dialog-footer" }, children) }
        export function DialogTitle({ children }) { return createElement("h2", { "data-slot": "dialog-title" }, children) }
        export function DialogDescription({ children }) { return createElement("div", { "data-slot": "dialog-description" }, children) }
      `
    }
    if (id === selectStubId) {
      return `
        import { createElement } from "react"
        export function Select({ value, children }) {
          return createElement("div", { "data-slot": "select", "data-value": value ?? "" }, children)
        }
        export function SelectGroup({ children }) { return createElement("div", { "data-slot": "select-group" }, children) }
        export function SelectValue({ placeholder }) { return createElement("span", { "data-slot": "select-value" }, placeholder || "") }
        export function SelectTrigger({ children, ...props }) {
          return createElement("button", { type: "button", "data-slot": "select-trigger", ...props }, children)
        }
        export function SelectContent({ children }) { return createElement("div", { "data-slot": "select-content" }, children) }
        export function SelectLabel({ children }) { return createElement("div", { "data-slot": "select-label" }, children) }
        export function SelectItem({ value, children }) { return createElement("div", { "data-slot": "select-item", "data-value": value }, children) }
        export function SelectSeparator() { return null }
        export function SelectScrollUpButton() { return null }
        export function SelectScrollDownButton() { return null }
      `
    }
    return null
  },
}

const rootDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const businessDir = resolve(rootDir, "src/business")
const communityDir = resolve(businessDir, "community")

const server = await createServer({
  root: rootDir,
  configFile: false,
  logLevel: "silent",
  plugins: [uiWrapperStubPlugin],
  resolve: { alias: { "@": resolve(rootDir, "src") } },
  ssr: { noExternal: ["@xa/shared", "react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})

const { StoreGate, clearSession, persistSession } = await server.ssrLoadModule("@xa/shared")
const { MemoryRouter, Route, Routes, useLocation } = await server.ssrLoadModule("react-router")
const communityMod = await server.ssrLoadModule("/src/business/community.tsx")

const originalFetch = globalThis.fetch

function allElements(node: DomNode): DomElement[] {
  return node.nodeType === 1
    ? [node as DomElement, ...node.childNodes.flatMap(allElements)]
    : node.childNodes.flatMap(allElements)
}

function findExactButton(container: DomNode, label: string): DomElement {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.trim() === label,
  )
  assert.ok(found, `missing exact button "${label}"\n${container.textContent}`)
  return found
}

function findButton(container: DomNode, fragment: string): DomElement {
  const found = allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.includes(fragment),
  )
  assert.ok(found, `missing button containing "${fragment}"\n${container.textContent}`)
  return found
}

function findButtonOptional(container: DomNode, fragment: string): DomElement | undefined {
  return allElements(container).find(
    (node) => node.tagName === "BUTTON" && node.textContent.includes(fragment),
  )
}

async function click(node: DomElement) {
  await act(async () => {
    node.dispatchEvent(new DomEvent("click", { bubbles: true, cancelable: true }))
    await fixture.settle()
  })
  await fixture.flush(4)
}

function loginBoss(id = 101) {
  persistSession("boss", {
    token: "boss-tok-community",
    refresh: "boss-ref-community",
    user: { id, role: "customer", nickname: "测试老板" },
  })
}

function storeResponse() {
  return new Response(
    JSON.stringify({
      code: 0,
      msg: "ok",
      data: {
        id: 1,
        slug: "shenglang",
        name: "声浪电竞",
        currency_name: "浪花",
        status: "ACTIVE",
        is_active: true,
        boss_url: "/",
        provider_url: "/player/",
        admin_url: "/admin/",
      },
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  )
}

after(async () => {
  await server.close()
  await fixture.teardown()
})

afterEach(async () => {
  await fixture.cleanup()
  globalThis.fetch = originalFetch
  clearSession("boss")
})

test("community.tsx stays a thin facade (<30 LOC) with isolated community/* submodules (<500 LOC) and 0 runtime cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(businessDir, "community.tsx"),
    privateSubdir: communityDir,
    maxFacadeLoc: 30,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "all",
    expectedValueExports: [
      "MembershipPage",
      "CheckinPage",
      "AchievementsPage",
      "RankingsPage",
      "CouponsPage",
      "FavoritesPage",
      "PointsPage",
      "ClaimPage",
      "LotteryPage",
    ],
  })
  assert.ok(result.privateFiles.length > 0)
})

test("community.tsx preserves all 9 callable public exports and App.tsx route wiring", () => {
  const expectedRoutes = [
    ["MembershipPage", "/membership"],
    ["CheckinPage", "/checkin"],
    ["AchievementsPage", "/achievements"],
    ["RankingsPage", "/rankings"],
    ["CouponsPage", "/coupons"],
    ["FavoritesPage", "/favorites"],
    ["PointsPage", "/points"],
    ["ClaimPage", "/reward-claim"],
    ["LotteryPage", "/lottery"],
  ] as const

  const appFile = resolve(rootDir, "src/App.tsx")
  const appSource = readFileSync(appFile, "utf8")

  for (const [name, routePath] of expectedRoutes) {
    assert.equal(typeof communityMod[name], "function", `${name} must be exported as a function`)
    assert.equal(
      importsNamedSymbolFrom(appFile, appSource, "./business/community", name),
      true,
      `App.tsx must import ${name} from ./business/community`,
    )
    assert.match(
      appSource,
      new RegExp(`path="${routePath}"[\\s\\S]{0,120}?<${name}\\s*/>`),
      `App.tsx must wire route ${routePath} to <${name} />`,
    )
  }

  assert.deepEqual(
    Object.keys(communityMod).sort(),
    expectedRoutes.map(([name]) => name).sort(),
  )
})

test("PointsPage preserves redemption and receipt recovery after response loss (one claim, one debit, one stock decrement)", async () => {
  loginBoss(101)

  let pointsBalance = 500
  let rewardStock = 2
  const claimsByRequestId = new Map<string, Record<string, unknown>>()
  const redeemRequests: Array<Record<string, unknown>> = []
  let simulateFirstResponseLoss = true

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/club/points/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { points: pointsBalance, list: [], next: null } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/rewards/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: [
            {
              id: 7,
              name: "限定鼠标垫",
              kind: "PHYSICAL",
              description: "门店定制周边",
              point_cost: 100,
              stock: rewardStock,
            },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/claims/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { items: Array.from(claimsByRequestId.values()), next: null },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "GET" && url.includes("/club/kook-binding/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: { enabled: false, bound: false } }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "POST" && url.includes("/club/redeem/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      redeemRequests.push(body)
      const reqId = String(body.client_request_id || "")
      let claim = claimsByRequestId.get(reqId)
      if (!claim) {
        pointsBalance -= 100
        rewardStock -= 1
        claim = {
          id: 88,
          name_snapshot: "限定鼠标垫",
          kind_snapshot: "PHYSICAL",
          source: "REDEMPTION",
          status: "PENDING",
          status_label: "待填写资料",
          created_at: "2026-12-11T10:00:00Z",
        }
        claimsByRequestId.set(reqId, claim)
      }
      if (simulateFirstResponseLoss) {
        simulateFirstResponseLoss = false
        return new Response(
          JSON.stringify({ code: 502, msg: "网关超时" }),
          { status: 502, headers: { "content-type": "application/json" } },
        )
      }
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: claim }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  function PointsHarness() {
    const loc = useLocation()
    return createElement(
      "div",
      null,
      createElement("div", { "data-route": "true" }, loc.pathname + loc.search),
      createElement(communityMod.PointsPage),
    )
  }

  async function mountPoints() {
    return fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/points"] },
        createElement(
          StoreGate,
          { role: "boss" },
          createElement(
            Routes,
            null,
            createElement(Route, { path: "/points", element: createElement(PointsHarness) }),
            createElement(Route, { path: "/reward-claim", element: createElement(PointsHarness) }),
          ),
        ),
      ),
      6,
    )
  }

  const firstMount = await mountPoints()
  assert.match(firstMount.container.textContent, /500/)
  assert.match(firstMount.container.textContent, /剩余 2 份/)

  await click(findExactButton(firstMount.container, "兑换"))
  await click(findExactButton(firstMount.container, "确认兑换"))

  const intentKey = "xa:store:shenglang:xa:boss:web:intent:101:redemption"
  const savedRaw = fixture.localStorage?.getItem(intentKey)
  assert.ok(savedRaw, "redemption intent must remain persisted after response loss")
  const savedIntent = JSON.parse(savedRaw) as { id: string; attempted?: boolean }
  assert.equal(savedIntent.attempted, true)
  assert.equal(claimsByRequestId.size, 1)
  assert.equal(pointsBalance, 400)
  assert.equal(rewardStock, 1)
  assert.match(firstMount.container.textContent, /上次操作结果待核对/)

  // Reload / remount PointsPage while pending intent persists in localStorage.
  await firstMount.close()
  const secondMount = await mountPoints()
  assert.match(secondMount.container.textContent, /上次操作结果待核对/)
  assert.match(secondMount.container.textContent, /400/)
  assert.match(secondMount.container.textContent, /剩余 1 份/)
  const redeemBtn = findExactButton(secondMount.container, "兑换")
  assert.equal(redeemBtn.hasAttribute("disabled"), true, "new redemption must stay locked while pending intent exists")

  await click(findButton(secondMount.container, "重试原请求"))

  assert.equal(redeemRequests.length, 2)
  assert.equal(redeemRequests[0]!.client_request_id, savedIntent.id)
  assert.equal(redeemRequests[1]!.client_request_id, savedIntent.id)
  assert.equal(claimsByRequestId.size, 1, "idempotent replay must leave exactly one claim")
  assert.equal(pointsBalance, 400, "idempotent replay must debit points exactly once")
  assert.equal(rewardStock, 1, "idempotent replay must decrement stock exactly once")
  assert.equal(fixture.localStorage?.getItem(intentKey), null)
  assert.match(secondMount.container.textContent, /\/reward-claim\?id=88/)
})

test("CheckinPage preserves write/receipt recovery contracts and existing reload baseline unchanged", async () => {
  loginBoss(101)

  const postedCheckins: Array<Record<string, unknown>> = []
  let todayChecked = false
  let nextMode: "lose_response" | "succeed" | "date_changed" = "lose_response"

  const baseCalendar = () => ({
    account_business_cycle: 1,
    year: 2026,
    month: 12,
    today: 11,
    days_in_month: 31,
    checked_days: todayChecked ? [9, 11] : [9],
    makeup_available_days: [10],
    checked_count: todayChecked ? 2 : 1,
    continuous_days: todayChecked ? 2 : 1,
    makeup_cards: 1,
    max_makeup_cards: 3,
    daily_spend_required: 1000,
    makeup_card_spend_required: 2000,
    today_spend: 1200,
    today_eligible: true,
    today_checked: todayChecked,
    coin_units_per_coin: 10,
    rewards: [{ seq: 3, name: "3天礼", amount: 50 }],
    full_attendance_reward: null,
    full_attendance: false,
  })

  globalThis.fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method || "GET").toUpperCase()
    if (url.includes("/stores/current/")) return storeResponse()
    if (method === "GET" && url.includes("/users/checkin/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: baseCalendar() }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (method === "POST" && url.includes("/users/checkin/")) {
      const body = JSON.parse(String(init?.body || "{}")) as Record<string, unknown>
      postedCheckins.push(body)
      if (nextMode === "lose_response") {
        nextMode = "succeed"
        return new Response(
          JSON.stringify({ code: 502, msg: "签到结果暂未返回" }),
          { status: 502, headers: { "content-type": "application/json" } },
        )
      }
      if (nextMode === "date_changed") {
        return new Response(
          JSON.stringify({ code: 409, msg: "签到日期已切换", errorCode: "CHECKIN_DATE_CHANGED" }),
          { status: 409, headers: { "content-type": "application/json" } },
        )
      }
      todayChecked = true
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            checkin_date: "2026-12-11",
            account_business_cycle: 1,
            is_makeup: false,
            record_id: 701,
            reward_amount: 50,
            coin_units_per_coin: 10,
            full_attendance_awarded: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  }

  async function mountCheckin() {
    return fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: ["/checkin"] },
        createElement(StoreGate, { role: "boss" }, createElement(communityMod.CheckinPage)),
      ),
      6,
    )
  }

  // 1. Write & in-session recovery after response loss
  const checkinMount = await mountCheckin()
  await click(findButton(checkinMount.container, "立即签到"))

  const checkinIntentKey = "xa:store:shenglang:xa:boss:web:intent:101:checkin:1"
  const storedRaw = fixture.localStorage?.getItem(checkinIntentKey)
  assert.ok(storedRaw, "checkin intent must remain stored after response loss")
  const stored = JSON.parse(storedRaw) as { id: string; attempted?: boolean; payload: Record<string, unknown> }
  assert.equal(stored.attempted, true)
  assert.equal(stored.payload.expected_date, "2026-12-11")
  assert.equal(stored.payload.account_business_cycle, 1)
  assert.match(checkinMount.container.textContent, /2026-12-11 的签到结果待核对/)

  await click(findButton(checkinMount.container, "按原请求核对"))
  assert.equal(postedCheckins.length, 2)
  assert.equal(postedCheckins[0]!.client_request_id, stored.id)
  assert.equal(postedCheckins[1]!.client_request_id, stored.id)
  assert.equal(fixture.localStorage?.getItem(checkinIntentKey), null)
  assert.match(checkinMount.container.textContent, /2026-12-11 签到已登记，获得 5 浪花。/)

  // 2. Pre-existing reload baseline (unchanged in P4):
  // Mounting CheckinPage with a persisted checkin:<cycle> intent does not hydrate recovery
  // until submit() runs, at which point submit() detects readIntent(scope) without issuing a new POST.
  await fixture.cleanup()
  loginBoss(101)
  todayChecked = false
  postedCheckins.length = 0
  fixture.localStorage?.setItem(
    checkinIntentKey,
    JSON.stringify({
      id: "checkin-reload-baseline-1",
      path: "/users/checkin/",
      attempted: true,
      payload: { expected_date: "2026-12-11", account_business_cycle: 1 },
    }),
  )

  const reloadMount = await mountCheckin()
  assert.equal(
    findButtonOptional(reloadMount.container, "按原请求核对"),
    undefined,
    "pre-P4 baseline does not hydrate pending check-in banner on mount before interaction",
  )
  const submitBtn = findButton(reloadMount.container, "立即签到")
  assert.equal(submitBtn.hasAttribute("disabled"), false)

  await click(submitBtn)
  assert.equal(postedCheckins.length, 0, "submit() must not issue duplicate POST when persisted intent exists")
  assert.match(reloadMount.container.textContent, /原请求 checkin-reload-baseline-1/)
  assert.ok(findButtonOptional(reloadMount.container, "按原请求核对"))

  // 3. CHECKIN_DATE_CHANGED clears the matching stored intent
  nextMode = "date_changed"
  await click(findButton(reloadMount.container, "按原请求核对"))
  assert.equal(postedCheckins.length, 1)
  assert.equal(postedCheckins[0]!.client_request_id, "checkin-reload-baseline-1")
  assert.equal(fixture.localStorage?.getItem(checkinIntentKey), null)
  assert.match(reloadMount.container.textContent, /签到日期已切换/)
})

test("Remaining community pages render cleanly through community.tsx exports", async () => {
  loginBoss(101)

  globalThis.fetch = async (input) => {
    const url = String(input)
    if (url.includes("/stores/current/")) return storeResponse()
    if (url.includes("/club/me/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            vip: { id: 1, name: "VIP1", level: 1, discount_rate: 95 },
            tiers: [{ id: 1, name: "VIP1", discount_rate: 95, benefits: {} }],
            tags: [],
            selected_tags: [],
            consumption_amount: 10000,
            pending_consumption_amount: 0,
            birthday: null,
            birthday_public: false,
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/users/achievements/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: [{ id: 1, code: "FIRST_ORDER", title: "初来乍到", description: "完成首单", current: 1, target: 1, unlocked: true, metric: "count" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/orders/rankings/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: { consume_rank: [], order_rank: [] },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/coupons/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: [] }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/orders/favorites/")) {
      return new Response(
        JSON.stringify({ code: 0, msg: "ok", data: [] }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    if (url.includes("/club/claims/55/")) {
      return new Response(
        JSON.stringify({
          code: 0,
          msg: "ok",
          data: {
            id: 55,
            name_snapshot: "测试权益",
            kind_snapshot: "VIRTUAL",
            status: "PENDING",
            status_label: "待填写",
            details: {},
          },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )
    }
    throw new Error(`unexpected fetch: ${url}`)
  }

  const cases = [
    ["/membership", communityMod.MembershipPage, /我的会员/],
    ["/achievements", communityMod.AchievementsPage, /我的成就/],
    ["/rankings", communityMod.RankingsPage, /一起见证高光时刻/],
    ["/coupons", communityMod.CouponsPage, /优惠券/],
    ["/favorites", communityMod.FavoritesPage, /我的收藏/],
    ["/reward-claim?id=55", communityMod.ClaimPage, /测试权益/],
  ] as const

  for (const [entry, Component, expected] of cases) {
    await fixture.cleanup()
    loginBoss(101)
    const { container } = await fixture.mount(
      createElement(
        MemoryRouter,
        { initialEntries: [entry] },
        createElement(StoreGate, { role: "boss" }, createElement(Component)),
      ),
      6,
    )
    assert.match(container.textContent, expected)
  }
})
