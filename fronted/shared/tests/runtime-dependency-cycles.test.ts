import assert from "node:assert/strict"
import { readdirSync, readFileSync } from "node:fs"
import { dirname, extname, join, normalize, relative, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import ts from "typescript"

export type ImportEdgeKind = "runtime" | "type-only"

export interface ParsedModuleEdge {
  specifier: string
  kind: ImportEdgeKind
}

export interface WorkspaceUnit {
  name: string
  rootDir: string
  srcDir: string
  aliasPrefix?: string
}

export interface DependencyGraphResult {
  files: string[]
  runtimeEdges: Map<string, Set<string>>
  typeOnlyEdges: Map<string, Set<string>>
  sccs: string[][]
}

const here = dirname(fileURLToPath(import.meta.url))
export const frontedDir = resolve(here, "../..")
export const repoRoot = resolve(frontedDir, "..")

export const WORKSPACE_UNITS: readonly WorkspaceUnit[] = [
  {
    name: "admin",
    rootDir: resolve(frontedDir, "admin"),
    srcDir: resolve(frontedDir, "admin/src"),
    aliasPrefix: "@/",
  },
  {
    name: "boss",
    rootDir: resolve(frontedDir, "boss"),
    srcDir: resolve(frontedDir, "boss/src"),
    aliasPrefix: "@/",
  },
  {
    name: "provider",
    rootDir: resolve(frontedDir, "provider"),
    srcDir: resolve(frontedDir, "provider/src"),
    aliasPrefix: "@/",
  },
  {
    name: "shared",
    rootDir: resolve(frontedDir, "shared"),
    srcDir: resolve(frontedDir, "shared/src"),
  },
  {
    name: "money",
    rootDir: resolve(repoRoot, "packages/money"),
    srcDir: resolve(repoRoot, "packages/money/src"),
  },
]

const SOURCE_EXTENSIONS = new Set([
  ".ts",
  ".tsx",
  ".mts",
  ".cts",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
])

const RESOLUTION_SUFFIXES = [
  ".ts",
  ".tsx",
  ".mts",
  ".cts",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  "/index.ts",
  "/index.tsx",
  "/index.mts",
  "/index.js",
  "/index.jsx",
  "/index.mjs",
]

const TS_EQUIVALENT_MAP: Readonly<Record<string, readonly string[]>> = {
  ".js": [".ts", ".tsx", ".js"],
  ".jsx": [".tsx", ".jsx"],
  ".mjs": [".mts", ".mjs"],
  ".cjs": [".cts", ".cjs"],
}

function isDeclarationOrTestFile(fileName: string): boolean {
  return (
    /\.d\.[cm]?ts$/i.test(fileName) ||
    /\.(?:test|spec)\.[cm]?[jt]sx?$/i.test(fileName)
  )
}

function scriptKindForPath(filePath: string): ts.ScriptKind {
  switch (extname(filePath).toLowerCase()) {
    case ".tsx":
      return ts.ScriptKind.TSX
    case ".jsx":
      return ts.ScriptKind.JSX
    case ".js":
    case ".mjs":
    case ".cjs":
      return ts.ScriptKind.JS
    default:
      return ts.ScriptKind.TS
  }
}

export function collectWorkspaceSourceFiles(
  workspaces: readonly WorkspaceUnit[] = WORKSPACE_UNITS,
): string[] {
  const files: string[] = []
  function walk(dir: string) {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const fullPath = normalize(join(dir, entry.name))
      if (entry.isDirectory()) {
        if (entry.name === "node_modules" || entry.name === "dist" || entry.name === ".git") {
          continue
        }
        walk(fullPath)
      } else if (
        SOURCE_EXTENSIONS.has(extname(entry.name).toLowerCase()) &&
        !isDeclarationOrTestFile(entry.name)
      ) {
        files.push(fullPath)
      }
    }
  }
  for (const workspace of workspaces) {
    walk(workspace.srcDir)
  }
  return files.sort()
}

export function collectModuleEdgesFromSource(
  filePath: string,
  sourceText: string,
): ParsedModuleEdge[] {
  const sourceFile = ts.createSourceFile(
    filePath,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    scriptKindForPath(filePath),
  )
  const edges: ParsedModuleEdge[] = []

  for (const statement of sourceFile.statements) {
    if (ts.isImportDeclaration(statement)) {
      if (!ts.isStringLiteral(statement.moduleSpecifier)) continue
      const specifier = statement.moduleSpecifier.text
      const clause = statement.importClause
      if (!clause) {
        edges.push({ specifier, kind: "runtime" })
        continue
      }
      if (clause.isTypeOnly) {
        edges.push({ specifier, kind: "type-only" })
        continue
      }
      if (clause.name) {
        edges.push({ specifier, kind: "runtime" })
        continue
      }
      if (clause.namedBindings) {
        if (ts.isNamespaceImport(clause.namedBindings)) {
          edges.push({ specifier, kind: "runtime" })
        } else if (ts.isNamedImports(clause.namedBindings)) {
          const { elements } = clause.namedBindings
          const isTypeOnly = elements.length > 0 && elements.every((el) => el.isTypeOnly)
          edges.push({ specifier, kind: isTypeOnly ? "type-only" : "runtime" })
        }
      }
      continue
    }

    if (ts.isExportDeclaration(statement)) {
      if (!statement.moduleSpecifier || !ts.isStringLiteral(statement.moduleSpecifier)) {
        continue
      }
      const specifier = statement.moduleSpecifier.text
      if (statement.isTypeOnly) {
        edges.push({ specifier, kind: "type-only" })
        continue
      }
      if (statement.exportClause && ts.isNamedExports(statement.exportClause)) {
        const { elements } = statement.exportClause
        const isTypeOnly = elements.length > 0 && elements.every((el) => el.isTypeOnly)
        edges.push({ specifier, kind: isTypeOnly ? "type-only" : "runtime" })
      } else {
        edges.push({ specifier, kind: "runtime" })
      }
      continue
    }

    if (
      ts.isImportEqualsDeclaration(statement) &&
      ts.isExternalModuleReference(statement.moduleReference) &&
      ts.isStringLiteral(statement.moduleReference.expression)
    ) {
      edges.push({
        specifier: statement.moduleReference.expression.text,
        kind: statement.isTypeOnly ? "type-only" : "runtime",
      })
    }
  }

  return edges
}

function findOwningWorkspace(
  filePath: string,
  workspaces: readonly WorkspaceUnit[],
): WorkspaceUnit | undefined {
  const normalized = normalize(filePath)
  return workspaces.find(
    (ws) => normalized === ws.srcDir || normalized.startsWith(`${ws.srcDir}/`),
  )
}

function matchCandidateFile(candidateBase: string, knownFiles: ReadonlySet<string>): string | null {
  const normalizedBase = normalize(candidateBase)
  if (knownFiles.has(normalizedBase)) return normalizedBase

  const ext = extname(normalizedBase).toLowerCase()
  const mappedExtensions = TS_EQUIVALENT_MAP[ext]
  if (mappedExtensions) {
    const stem = normalizedBase.slice(0, -ext.length)
    for (const mapped of mappedExtensions) {
      const candidate = `${stem}${mapped}`
      if (knownFiles.has(candidate)) return candidate
    }
  }

  for (const suffix of RESOLUTION_SUFFIXES) {
    const candidate = normalize(`${normalizedBase}${suffix}`)
    if (knownFiles.has(candidate)) return candidate
  }
  return null
}

export function resolveModuleSpecifier(
  fromFile: string,
  specifier: string,
  knownFiles: ReadonlySet<string>,
  workspaces: readonly WorkspaceUnit[] = WORKSPACE_UNITS,
): string | null {
  if (specifier === "@xa/shared") {
    return matchCandidateFile(resolve(frontedDir, "shared/src/index.ts"), knownFiles)
  }
  if (specifier === "@xa/shared/ui") {
    return matchCandidateFile(resolve(frontedDir, "shared/src/ui/index.ts"), knownFiles)
  }
  if (specifier.startsWith("@xa/shared/")) {
    const subpath = specifier.slice("@xa/shared/".length)
    return matchCandidateFile(resolve(frontedDir, "shared/src", subpath), knownFiles)
  }
  if (specifier === "@xa/money") {
    return matchCandidateFile(resolve(repoRoot, "packages/money/src/index.js"), knownFiles)
  }

  const owner = findOwningWorkspace(fromFile, workspaces)
  if (owner?.aliasPrefix && specifier.startsWith(owner.aliasPrefix)) {
    const subpath = specifier.slice(owner.aliasPrefix.length)
    return matchCandidateFile(resolve(owner.srcDir, subpath), knownFiles)
  }

  if (specifier.startsWith("./") || specifier.startsWith("../")) {
    return matchCandidateFile(resolve(dirname(fromFile), specifier), knownFiles)
  }

  return null
}

/**
 * Tarjan's strongly connected components algorithm.
 * Returns every SCC that forms a dependency cycle (size > 1 or self-loop).
 */
export function findStronglyConnectedComponents(
  nodes: readonly string[],
  edges: ReadonlyMap<string, ReadonlySet<string>>,
): string[][] {
  let nextIndex = 0
  const indexMap = new Map<string, number>()
  const lowLinkMap = new Map<string, number>()
  const onStack = new Set<string>()
  const stack: string[] = []
  const cyclicSccs: string[][] = []

  function strongConnect(node: string) {
    const nodeIndex = nextIndex++
    indexMap.set(node, nodeIndex)
    lowLinkMap.set(node, nodeIndex)
    stack.push(node)
    onStack.add(node)

    const neighbors = Array.from(edges.get(node) ?? []).sort()
    for (const neighbor of neighbors) {
      if (!indexMap.has(neighbor)) {
        strongConnect(neighbor)
        const currentLow = lowLinkMap.get(node)!
        const neighborLow = lowLinkMap.get(neighbor)!
        if (neighborLow < currentLow) lowLinkMap.set(node, neighborLow)
      } else if (onStack.has(neighbor)) {
        const currentLow = lowLinkMap.get(node)!
        const neighborIndex = indexMap.get(neighbor)!
        if (neighborIndex < currentLow) lowLinkMap.set(node, neighborIndex)
      }
    }

    if (lowLinkMap.get(node) === indexMap.get(node)) {
      const component: string[] = []
      while (stack.length > 0) {
        const popped = stack.pop()!
        onStack.delete(popped)
        component.push(popped)
        if (popped === node) break
      }
      if (
        component.length > 1 ||
        (component.length === 1 && edges.get(node)?.has(node) === true)
      ) {
        cyclicSccs.push(component.sort())
      }
    }
  }

  for (const node of [...nodes].sort()) {
    if (!indexMap.has(node)) {
      strongConnect(node)
    }
  }

  return cyclicSccs.sort((a, b) => (a[0] ?? "").localeCompare(b[0] ?? ""))
}

export function analyzeDependencyGraph(
  sources: ReadonlyMap<string, string>,
  options: {
    workspaces?: readonly WorkspaceUnit[]
    includeTypeOnly?: boolean
    resolver?: (fromFile: string, specifier: string, knownFiles: ReadonlySet<string>) => string | null
  } = {},
): DependencyGraphResult {
  const files = Array.from(sources.keys()).map(normalize).sort()
  const knownFiles = new Set(files)
  const runtimeEdges = new Map<string, Set<string>>()
  const typeOnlyEdges = new Map<string, Set<string>>()
  const activeEdges = new Map<string, Set<string>>()
  const resolveTarget =
    options.resolver ??
    ((fromFile, specifier, known) =>
      resolveModuleSpecifier(fromFile, specifier, known, options.workspaces ?? WORKSPACE_UNITS))

  for (const file of files) {
    runtimeEdges.set(file, new Set())
    typeOnlyEdges.set(file, new Set())
    activeEdges.set(file, new Set())
  }

  for (const file of files) {
    const sourceText = sources.get(file) ?? ""
    for (const edge of collectModuleEdgesFromSource(file, sourceText)) {
      const target = resolveTarget(file, edge.specifier, knownFiles)
      if (!target) continue
      if (edge.kind === "runtime") {
        runtimeEdges.get(file)!.add(target)
        activeEdges.get(file)!.add(target)
      } else {
        typeOnlyEdges.get(file)!.add(target)
        if (options.includeTypeOnly) {
          activeEdges.get(file)!.add(target)
        }
      }
    }
  }

  return {
    files,
    runtimeEdges,
    typeOnlyEdges,
    sccs: findStronglyConnectedComponents(files, activeEdges),
  }
}

function loadWorkspaceSources(
  workspaces: readonly WorkspaceUnit[] = WORKSPACE_UNITS,
): Map<string, string> {
  const map = new Map<string, string>()
  for (const file of collectWorkspaceSourceFiles(workspaces)) {
    map.set(file, readFileSync(file, "utf8"))
  }
  return map
}

function formatSccs(sccs: readonly string[][]): string {
  return sccs
    .map((group, idx) => `SCC #${idx + 1}: ${group.map((file) => relative(repoRoot, file)).join(" <-> ")}`)
    .join("\n")
}

function importsNamedSymbolFrom(
  filePath: string,
  sourceText: string,
  targetSpecifier: string,
  symbolName: string,
): boolean {
  const sourceFile = ts.createSourceFile(
    filePath,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    scriptKindForPath(filePath),
  )
  for (const statement of sourceFile.statements) {
    if (!ts.isImportDeclaration(statement)) continue
    if (!ts.isStringLiteral(statement.moduleSpecifier)) continue
    if (statement.moduleSpecifier.text !== targetSpecifier) continue
    const clause = statement.importClause
    if (!clause || clause.isTypeOnly || !clause.namedBindings) continue
    if (!ts.isNamedImports(clause.namedBindings)) continue
    for (const element of clause.namedBindings.elements) {
      if (element.isTypeOnly) continue
      const importedName = element.propertyName?.text ?? element.name.text
      if (importedName === symbolName) return true
    }
  }
  return false
}

function exportsRuntimeSymbol(
  filePath: string,
  sourceText: string,
  symbolName: string,
): boolean {
  const sourceFile = ts.createSourceFile(
    filePath,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    scriptKindForPath(filePath),
  )
  for (const statement of sourceFile.statements) {
    if (ts.isExportDeclaration(statement) && !statement.isTypeOnly) {
      if (statement.exportClause && ts.isNamedExports(statement.exportClause)) {
        for (const element of statement.exportClause.elements) {
          if (!element.isTypeOnly && element.name.text === symbolName) return true
        }
      }
    }
    if (
      (ts.isFunctionDeclaration(statement) || ts.isClassDeclaration(statement)) &&
      statement.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword) &&
      statement.name?.text === symbolName
    ) {
      return true
    }
    if (
      ts.isVariableStatement(statement) &&
      statement.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword)
    ) {
      for (const decl of statement.declarationList.declarations) {
        if (ts.isIdentifier(decl.name) && decl.name.text === symbolName) return true
      }
    }
  }
  return false
}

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
