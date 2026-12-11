import assert from "node:assert/strict"
import { normalize, relative, resolve } from "node:path"
import test from "node:test"
import {
  analyzeDependencyGraph,
  exportsRuntimeSymbol,
  formatSccs,
  frontedDir,
  importsNamedSymbolFrom,
  loadWorkspaceSources,
  resolveModuleSpecifier,
  WORKSPACE_UNITS,
} from "./ts-module-graph.ts"

export {
  analyzeDependencyGraph,
  collectModuleEdgesFromSource,
  collectWorkspaceSourceFiles,
  findStronglyConnectedComponents,
  frontedDir,
  repoRoot,
  resolveModuleSpecifier,
  WORKSPACE_UNITS,
} from "./ts-module-graph.ts"
export type {
  DependencyGraphResult,
  ImportEdgeKind,
  ParsedModuleEdge,
  WorkspaceUnit,
} from "./ts-module-graph.ts"

test("runtime dependency graph has 0 runtime SCCs across admin, boss, provider, shared, and packages/money", () => {
  const sources = loadWorkspaceSources(WORKSPACE_UNITS)
  const result = analyzeDependencyGraph(sources, { includeTypeOnly: false })

  assert.ok(result.files.length > 0, "expected workspace source files to be scanned")
  assert.equal(
    result.sccs.length,
    0,
    `Expected 0 runtime strongly connected components, found:\n${formatSccs(result.sccs)}`,
  )

  const commercePath = normalize(resolve(frontedDir, "boss/src/business/commerce.tsx"))
  const checkoutPath = normalize(resolve(frontedDir, "boss/src/business/checkout.tsx"))
  const appPath = normalize(resolve(frontedDir, "boss/src/App.tsx"))
  const appSource = sources.get(appPath) ?? ""
  const commerceSource = sources.get(commercePath) ?? ""

  assert.equal(
    result.runtimeEdges.get(commercePath)?.has(checkoutPath) ?? false,
    false,
    "boss/src/business/commerce.tsx must not depend on checkout.tsx",
  )
  assert.equal(
    exportsRuntimeSymbol(commercePath, commerceSource, "CheckoutPage"),
    false,
    "boss/src/business/commerce.tsx must not re-export CheckoutPage",
  )
  assert.equal(
    importsNamedSymbolFrom(appPath, appSource, "./business/checkout", "CheckoutPage"),
    true,
    "boss/src/App.tsx must import CheckoutPage directly from ./business/checkout",
  )
  assert.equal(
    importsNamedSymbolFrom(appPath, appSource, "./business/commerce", "CheckoutPage"),
    false,
    "boss/src/App.tsx must not import CheckoutPage from ./business/commerce",
  )
})

test("AST scanner allows removing admin legacy type-only cycles while enforcing 0 runtime SCCs", () => {
  const adminOnly = WORKSPACE_UNITS.filter((ws) => ws.name === "admin")
  const sources = loadWorkspaceSources(adminOnly)

  const runtimeOnly = analyzeDependencyGraph(sources, {
    workspaces: adminOnly,
    includeTypeOnly: false,
  })
  assert.equal(runtimeOnly.sccs.length, 0, "admin must have 0 runtime SCCs")

  const withTypeOnly = analyzeDependencyGraph(sources, {
    workspaces: adminOnly,
    includeTypeOnly: true,
  })
  const allowedLegacyTypeOnlyCycles = new Set([
    [
      "admin/src/components/SearchableSelect.tsx",
      "admin/src/components/business.tsx",
    ].sort().join(" <-> "),
    [
      "admin/src/components/PlatformPassRepaymentActions.tsx",
      "admin/src/components/PlatformPassRepaymentRead.tsx",
    ].sort().join(" <-> "),
  ])

  const observedTypeOnlyKeys = withTypeOnly.sccs.map((group) =>
    group.map((file) => relative(frontedDir, file)).sort().join(" <-> "),
  )

  assert.ok(
    observedTypeOnlyKeys.length <= 2,
    `expected at most 2 legacy non-runtime type-only cycles in admin, got ${observedTypeOnlyKeys.length}: ${observedTypeOnlyKeys.join("; ")}`,
  )
  for (const key of observedTypeOnlyKeys) {
    assert.equal(
      allowedLegacyTypeOnlyCycles.has(key),
      true,
      `unexpected non-runtime type-only cycle in admin: ${key}`,
    )
  }
})

test("negative & refactoring self-tests: catches injected runtime cycles and allows removing type-only cycles or moving private helpers", () => {
  const virtualRoot = "/virtual/src"
  const syntheticResolver = (
    fromFile: string,
    specifier: string,
    knownFiles: ReadonlySet<string>,
  ) => resolveModuleSpecifier(fromFile, specifier, knownFiles, [{ name: "virtual", rootDir: "/virtual", srcDir: virtualRoot, aliasPrefix: "@/" }])

  // 1a. Synthetic reproduction of the original commerce.tsx <-> checkout.tsx runtime cycle
  const originalBossCycle = new Map<string, string>([
    [
      `${virtualRoot}/App.tsx`,
      `import { CheckoutPage } from "./business/commerce"\nexport const App = () => CheckoutPage\n`,
    ],
    [
      `${virtualRoot}/business/commerce.tsx`,
      `export { CheckoutPage } from "./checkout"\nexport const providerLimit = () => 1\n`,
    ],
    [
      `${virtualRoot}/business/checkout.tsx`,
      `import { providerLimit } from "./commerce"\nexport const CheckoutPage = () => providerLimit()\n`,
    ],
  ])
  const caughtBossCycle = analyzeDependencyGraph(originalBossCycle, {
    includeTypeOnly: false,
    resolver: syntheticResolver,
  })
  assert.deepEqual(caughtBossCycle.sccs, [
    [`${virtualRoot}/business/checkout.tsx`, `${virtualRoot}/business/commerce.tsx`],
  ])

  // 1b. Direct 2-node, 3-node barrel/side-effect, mixed-specifier, and self-loop runtime cycles
  const runtimeCycleSources = new Map<string, string>([
    [`${virtualRoot}/a.ts`, `import { b } from "./b"\nexport const a = b + 1\n`],
    [`${virtualRoot}/b.ts`, `import { a } from "@/a"\nexport const b = a + 1\n`],
    [`${virtualRoot}/c.ts`, `export { d } from "./d"\n`],
    [`${virtualRoot}/d.ts`, `import { e } from "./e"\nexport const d = e\n`],
    [`${virtualRoot}/e.ts`, `import "./c"\nexport const e = 1\n`],
    [`${virtualRoot}/self.ts`, `import { x } from "./self"\nexport const x = 1\n`],
    [`${virtualRoot}/mixedA.ts`, `import { type T, val } from "./mixedB"\nexport type { T }\nexport const out = val\n`],
    [`${virtualRoot}/mixedB.ts`, `import type { T } from "./mixedA"\nimport { out } from "./mixedA"\nexport type { T }\nexport const val = out\n`],
  ])

  const caught = analyzeDependencyGraph(runtimeCycleSources, {
    includeTypeOnly: false,
    resolver: syntheticResolver,
  })
  assert.deepEqual(caught.sccs, [
    [`${virtualRoot}/a.ts`, `${virtualRoot}/b.ts`],
    [`${virtualRoot}/c.ts`, `${virtualRoot}/d.ts`, `${virtualRoot}/e.ts`],
    [`${virtualRoot}/mixedA.ts`, `${virtualRoot}/mixedB.ts`],
    [`${virtualRoot}/self.ts`],
  ])

  // 2a. Type-only cycles (import type, inline type specifiers, export type, export { type ... })
  const typeOnlyCycleSources = new Map<string, string>([
    [
      `${virtualRoot}/page.tsx`,
      [
        `import { helperValue } from "./helper"`,
        `import type { HelperModel } from "./helper"`,
        `export type PageProps = { model: HelperModel }`,
        `export const Page = () => helperValue`,
      ].join("\n"),
    ],
    [
      `${virtualRoot}/helper.ts`,
      [
        `import type PageDefault from "./page"`,
        `import { type PageProps } from "./page"`,
        `export type { PageDefault }`,
        `export { type PageProps } from "./page"`,
        `export type HelperModel = { props?: PageProps }`,
        `export const helperValue = 42`,
      ].join("\n"),
    ],
  ])

  const runtimeOnlyCheck = analyzeDependencyGraph(typeOnlyCycleSources, {
    includeTypeOnly: false,
    resolver: syntheticResolver,
  })
  assert.equal(
    runtimeOnlyCheck.sccs.length,
    0,
    "synthetic type-only cycle must not trigger a runtime SCC",
  )

  const typeAwareCheck = analyzeDependencyGraph(typeOnlyCycleSources, {
    includeTypeOnly: true,
    resolver: syntheticResolver,
  })
  assert.deepEqual(typeAwareCheck.sccs, [
    [`${virtualRoot}/helper.ts`, `${virtualRoot}/page.tsx`],
  ])

  // 2b. Removing a type-only cycle passes both runtime-only and type-aware SCC checks
  const removedTypeOnlyCycleSources = new Map<string, string>([
    [
      `${virtualRoot}/page.tsx`,
      [
        `import { helperValue, type HelperModel } from "./helper"`,
        `export const Page = (model: HelperModel) => helperValue + model.id`,
      ].join("\n"),
    ],
    [
      `${virtualRoot}/helper.ts`,
      [
        `export type HelperModel = { id: number }`,
        `export const helperValue = 42`,
      ].join("\n"),
    ],
  ])
  assert.equal(
    analyzeDependencyGraph(removedTypeOnlyCycleSources, {
      includeTypeOnly: false,
      resolver: syntheticResolver,
    }).sccs.length,
    0,
  )
  assert.equal(
    analyzeDependencyGraph(removedTypeOnlyCycleSources, {
      includeTypeOnly: true,
      resolver: syntheticResolver,
    }).sccs.length,
    0,
  )

  // 2c. Safely moving a private helper out of commerce.tsx into a shared module passes
  const movedPrivateHelperSources = new Map<string, string>([
    [
      `${virtualRoot}/App.tsx`,
      `import { CheckoutPage } from "./business/checkout"\nimport { CatalogPage } from "./business/commerce"\nexport const App = () => [CatalogPage, CheckoutPage]\n`,
    ],
    [
      `${virtualRoot}/business/provider-helpers.ts`,
      `export const providerLimit = () => 1\n`,
    ],
    [
      `${virtualRoot}/business/commerce.tsx`,
      `import { providerLimit } from "./provider-helpers"\nexport const CatalogPage = () => providerLimit()\n`,
    ],
    [
      `${virtualRoot}/business/checkout.tsx`,
      `import { providerLimit } from "./provider-helpers"\nexport const CheckoutPage = () => providerLimit()\n`,
    ],
  ])
  assert.equal(
    analyzeDependencyGraph(movedPrivateHelperSources, {
      includeTypeOnly: false,
      resolver: syntheticResolver,
    }).sccs.length,
    0,
    "safely moving private helpers out of commerce.tsx must pass with 0 runtime SCCs",
  )
})
