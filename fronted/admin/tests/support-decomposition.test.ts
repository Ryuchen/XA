import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createServer } from "vite"
import { assertPageDecompositionBoundary } from "../../shared/tests/page-boundary-helper.ts"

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

test("Support.tsx stays a thin facade (<300 LOC) with isolated support/* submodules (.ts/.tsx) and 0 cycles", () => {
  const result = assertPageDecompositionBoundary({
    facadeFile: resolve(pagesDir, "Support.tsx"),
    privateSubdir: supportDir,
    maxFacadeLoc: 300,
    maxPrivateFileLoc: 500,
    disallowEslintDisable: "no-floating-promises",
    expectedValueExports: ["EvaluationsPage", "MessagesPage", "ChatPage", "AuditionsPage"],
  })
  assert.ok(result.privateFiles.length > 0)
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
