import assert from "node:assert/strict"
import { readdirSync, readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createServer } from "vite"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const pagesDir = resolve(root, "src/pages")
const financialsDir = resolve(pagesDir, "financials")

const server = await createServer({
  root,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(root, "src") } },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

test("Financials.tsx stays a thin shell (<50 LOC) delegating to cohesive submodules", () => {
  const source = readFileSync(resolve(pagesDir, "Financials.tsx"), "utf8")
  const lines = source.trimEnd().split(/\r?\n/).length
  assert.ok(lines < 50, `Expected Financials.tsx < 50 LOC, got ${lines}`)
  assert.doesNotMatch(
    source,
    /export function /,
    "Financials.tsx should re-export decomposed modules rather than define components inline",
  )

  const files = readdirSync(financialsDir).filter((name) => name.endsWith(".tsx")).sort()
  assert.deepEqual(files, [
    "FinancialShared.tsx",
    "RecordColumns.tsx",
    "RecordDialogs.tsx",
    "RecordStats.tsx",
    "RecordsPage.tsx",
    "ReportDialogs.tsx",
    "ReportsPage.tsx",
    "WalletColumns.tsx",
    "WalletMutation.tsx",
    "WalletsPage.tsx",
    "WithdrawConfig.tsx",
    "WithdrawalDialogs.tsx",
    "WithdrawalsPage.tsx",
  ])

  for (const name of ["Financials.tsx", ...files.map((f) => `financials/${f}`)]) {
    const content = readFileSync(resolve(pagesDir, name), "utf8")
    assert.equal(
      /eslint-disable/.test(content),
      false,
      `${name} must not add eslint-disable suppressions`,
    )
    const loc = content.trimEnd().split(/\r?\n/).length
    assert.ok(loc < 500, `Expected ${name} < 500 LOC, got ${loc}`)
  }
})

test("Financials.tsx re-exports all expected public components with identical references", async () => {
  const financialsMod = await server.ssrLoadModule("/src/pages/Financials.tsx")
  const sharedMod = await server.ssrLoadModule("/src/pages/financials/FinancialShared.tsx")
  const reportsMod = await server.ssrLoadModule("/src/pages/financials/ReportsPage.tsx")
  const withdrawalsMod = await server.ssrLoadModule("/src/pages/financials/WithdrawalsPage.tsx")
  const withdrawConfigMod = await server.ssrLoadModule("/src/pages/financials/WithdrawConfig.tsx")
  const walletsMod = await server.ssrLoadModule("/src/pages/financials/WalletsPage.tsx")
  const recordsMod = await server.ssrLoadModule("/src/pages/financials/RecordsPage.tsx")

  const expectedExports = [
    "FinancialHeader",
    "FinancialStats",
    "FinancialSection",
    "ReportsPage",
    "WithdrawalsPage",
    "WithdrawConfig",
    "WalletsPage",
    "RecordsPage",
  ] as const

  for (const name of expectedExports) {
    assert.equal(typeof financialsMod[name], "function", `${name} must be exported as a function`)
  }
  assert.equal(financialsMod.FinancialHeader, sharedMod.FinancialHeader)
  assert.equal(financialsMod.FinancialStats, sharedMod.FinancialStats)
  assert.equal(financialsMod.FinancialSection, sharedMod.FinancialSection)
  assert.equal(financialsMod.ReportsPage, reportsMod.ReportsPage)
  assert.equal(financialsMod.WithdrawalsPage, withdrawalsMod.WithdrawalsPage)
  assert.equal(financialsMod.WithdrawConfig, withdrawConfigMod.WithdrawConfig)
  assert.equal(financialsMod.WalletsPage, walletsMod.WalletsPage)
  assert.equal(financialsMod.RecordsPage, recordsMod.RecordsPage)
})

test("FinancialShared money helpers preserve missing-amount semantics and unit scaling", async () => {
  const { displayCoin, readAmountTotal, coinHundredthsTotal } = await server.ssrLoadModule(
    "/src/pages/financials/FinancialShared.tsx",
  )

  assert.equal(displayCoin(null), "—")
  assert.equal(displayCoin(undefined), "—")
  assert.equal(displayCoin(100), "10")
  assert.equal(readAmountTotal([{ amount: 10 }, { amount: 20 }], "amount"), 30)
  assert.equal(readAmountTotal([{ amount: 10 }, { amount: null }], "amount"), undefined)
  assert.equal(
    coinHundredthsTotal(
      [
        { balance: 10, coin_units_per_coin: 10 },
        { balance: 50, coin_units_per_coin: 100 },
      ],
      "balance",
    ),
    150,
  )
  assert.equal(coinHundredthsTotal([{ balance: 10 }, { balance: undefined }], "balance"), undefined)
})

test("Withdrawal claim helpers and Wallet/Record column builders preserve keys", async () => {
  const { claimState, claimLabel } = await server.ssrLoadModule(
    "/src/pages/financials/WithdrawalDialogs.tsx",
  )
  const { buildWalletColumns } = await server.ssrLoadModule(
    "/src/pages/financials/WalletColumns.tsx",
  )
  const { buildRecordColumns } = await server.ssrLoadModule(
    "/src/pages/financials/RecordColumns.tsx",
  )

  assert.equal(claimState({}), "unknown")
  assert.equal(claimState({ claimed_by_account: null, claim_is_mine: false }), "unclaimed")
  assert.equal(claimState({ claimed_by_account: null, claim_is_mine: true }), "unknown")
  assert.equal(claimState({ claimed_by_account: 7, claim_is_mine: true }), "mine")
  assert.equal(claimState({ claimed_by_account: 8, claim_is_mine: false }), "other")
  assert.equal(claimLabel({ claimed_by_account: 8, claim_is_mine: false, claimed_by_name: "小王" }), "小王已领取")

  const noop = () => {}
  const walletCols = buildWalletColumns({
    hasPerm: () => true,
    fundsLocked: false,
    onNavigate: noop,
    onOperation: noop,
  })
  assert.deepEqual(
    walletCols.map((col: { key: string }) => col.key),
    ["nickname", "balance", "frozen_amount", "total_recharge", "total_gift", "is_active", "actions"],
  )

  assert.deepEqual(
    buildRecordColumns({
      kind: "transactions",
      hasPerm: () => true,
      onViewOriginal: noop,
      onViewDisposeDetail: noop,
      onGiftDecision: noop,
    }).map((col: { key: string }) => col.key),
    ["identity", "amount", "reference", "operator"],
  )
  assert.deepEqual(
    buildRecordColumns({
      kind: "recharge-records",
      hasPerm: () => true,
      onViewOriginal: noop,
      onViewDisposeDetail: noop,
      onGiftDecision: noop,
    }).map((col: { key: string }) => col.key),
    ["identity", "amount", "proof", "operator"],
  )
  assert.deepEqual(
    buildRecordColumns({
      kind: "dispose-records",
      hasPerm: () => true,
      onViewOriginal: noop,
      onViewDisposeDetail: noop,
      onGiftDecision: noop,
    }).map((col: { key: string }) => col.key),
    ["identity", "amount", "reason", "operator", "actions"],
  )
})
