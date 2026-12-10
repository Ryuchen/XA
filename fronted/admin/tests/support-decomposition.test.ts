import assert from "node:assert/strict"
import { readdirSync, readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createServer } from "vite"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const pagesDir = resolve(root, "src/pages")
const supportDir = resolve(pagesDir, "support")

const server = await createServer({
  root,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(root, "src") } },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

test("Support.tsx stays a thin shell (<300 LOC) delegating to cohesive submodules", () => {
  const supportSource = readFileSync(resolve(pagesDir, "Support.tsx"), "utf8")
  const supportLines = supportSource.trimEnd().split(/\r?\n/).length
  assert.ok(supportLines < 300, `Expected Support.tsx < 300 LOC, got ${supportLines}`)
  assert.doesNotMatch(supportSource, /export function /, "Support.tsx should re-export decomposed modules rather than define pages inline")

  const files = readdirSync(supportDir).filter((name) => name.endsWith(".tsx")).sort()
  assert.deepEqual(files, [
    "AuditionColumns.tsx",
    "AuditionDialogs.tsx",
    "AuditionsPage.tsx",
    "ChatConversationPane.tsx",
    "ChatPage.tsx",
    "ChatSessionList.tsx",
    "EvaluationsPage.tsx",
    "MessagesPage.tsx",
    "SupportHeader.tsx",
  ])

  for (const name of [ "Support.tsx", ...files.map((f) => `support/${f}`) ]) {
    const content = readFileSync(resolve(pagesDir, name), "utf8")
    assert.equal(
      /eslint-disable[^\n]*no-floating-promises/.test(content),
      false,
      `${name} must not suppress @typescript-eslint/no-floating-promises`,
    )
    const loc = content.trimEnd().split(/\r?\n/).length
    assert.ok(loc < 500, `Expected ${name} < 500 LOC, got ${loc}`)
  }
})

test("Support.tsx re-exports all expected page components with identical references", async () => {
  const supportMod = await server.ssrLoadModule("/src/pages/Support.tsx")
  const evaluationsMod = await server.ssrLoadModule("/src/pages/support/EvaluationsPage.tsx")
  const messagesMod = await server.ssrLoadModule("/src/pages/support/MessagesPage.tsx")
  const chatMod = await server.ssrLoadModule("/src/pages/support/ChatPage.tsx")
  const auditionsMod = await server.ssrLoadModule("/src/pages/support/AuditionsPage.tsx")

  for (const name of ["EvaluationsPage", "MessagesPage", "ChatPage", "AuditionsPage"] as const) {
    assert.equal(typeof supportMod[name], "function", `${name} must be exported as a function`)
  }
  assert.equal(supportMod.EvaluationsPage, evaluationsMod.EvaluationsPage)
  assert.equal(supportMod.MessagesPage, messagesMod.MessagesPage)
  assert.equal(supportMod.ChatPage, chatMod.ChatPage)
  assert.equal(supportMod.AuditionsPage, auditionsMod.AuditionsPage)
})

test("AuditionColumns builders preserve signup and link column keys", async () => {
  const { buildSignupColumns, buildLinkColumns } = await server.ssrLoadModule("/src/pages/support/AuditionColumns.tsx")
  const noop = () => {}
  const signupCols = buildSignupColumns({ hasPerm: () => true, onAction: noop })
  assert.deepEqual(
    signupCols.map((col: { key: string }) => col.key),
    ["link_title", "applicant_name", "game", "status", "actions"],
  )

  const linkCols = buildLinkColumns({ hasPerm: () => true, onEdit: noop, onAction: noop })
  assert.deepEqual(
    linkCols.map((col: { key: string }) => col.key),
    ["title", "boss_binding", "provider_binding", "entry_status", "actions"],
  )
})
