/// <reference types="node" />
import assert from "node:assert/strict"
import { normalize, relative } from "node:path"
import {
  analyzeDependencyGraph,
  isDeclarationOrTestFile,
  loadWorkspaceSources,
  parseFacadeModuleFromSource,
  repoRoot,
  resolveModuleSpecifier,
  WORKSPACE_UNITS,
  type WorkspaceUnit,
} from "./ts-module-graph.ts"

export type EslintDisablePolicy = "all" | "no-floating-promises"

export interface PageBoundaryOptions {
  facadeFile: string
  privateSubdir: string
  maxFacadeLoc: number
  maxPrivateFileLoc?: number
  disallowEslintDisable?: EslintDisablePolicy
  allowedSharedTypeModules?: readonly string[]
  expectedValueExports?: readonly string[]
  expectedTypeExports?: readonly string[]
  workspaces?: readonly WorkspaceUnit[]
  sources?: ReadonlyMap<string, string>
  resolver?: (fromFile: string, specifier: string, knownFiles: ReadonlySet<string>) => string | null
}

export interface PageBoundaryCheckResult {
  facadeFile: string
  privateSubdir: string
  privateFiles: string[]
  facadeValueExports: string[]
  facadeTypeExports: string[]
  violations: string[]
}

function isInsideDir(filePath: string, dirPath: string): boolean {
  const normalizedFile = normalize(filePath)
  const normalizedDir = normalize(dirPath).replace(/\/+$/, "")
  return normalizedFile.startsWith(`${normalizedDir}/`)
}

function formatDisplayPath(filePath: string): string {
  const rel = relative(repoRoot, filePath)
  return rel.startsWith("..") ? filePath : rel
}

function countLoc(sourceText: string): number {
  if (sourceText.length === 0) return 0
  return sourceText.trimEnd().split(/\r?\n/).length
}

function hasDisallowedEslintDisable(sourceText: string, policy: EslintDisablePolicy): boolean {
  if (policy === "no-floating-promises") {
    return /eslint-disable[^\n]*no-floating-promises/.test(sourceText)
  }
  return /eslint-disable/.test(sourceText)
}

export function collectPageBoundaryViolations(
  options: PageBoundaryOptions,
): PageBoundaryCheckResult {
  const facadeFile = normalize(options.facadeFile)
  const privateSubdir = normalize(options.privateSubdir).replace(/\/+$/, "")
  const maxPrivateFileLoc = options.maxPrivateFileLoc ?? 500
  const disallowEslintDisable = options.disallowEslintDisable ?? "all"
  const allowedSharedTypeModules = new Set(options.allowedSharedTypeModules ?? [])
  const workspaces = options.workspaces ?? WORKSPACE_UNITS

  const rawSources = options.sources ?? loadWorkspaceSources(workspaces)
  const sources = new Map<string, string>()
  for (const [filePath, content] of rawSources) {
    sources.set(normalize(filePath), content)
  }

  const violations: string[] = []
  const facadeSource = sources.get(facadeFile)
  const facadeDisplay = formatDisplayPath(facadeFile)

  if (facadeSource === undefined) {
    violations.push(`Missing facade file: ${facadeDisplay}`)
    return {
      facadeFile,
      privateSubdir,
      privateFiles: [],
      facadeValueExports: [],
      facadeTypeExports: [],
      violations,
    }
  }

  const facadeLoc = countLoc(facadeSource)
  if (facadeLoc >= options.maxFacadeLoc) {
    violations.push(
      `Expected facade ${facadeDisplay} < ${options.maxFacadeLoc} LOC, got ${facadeLoc}`,
    )
  }

  if (hasDisallowedEslintDisable(facadeSource, disallowEslintDisable)) {
    violations.push(
      `${facadeDisplay} contains disallowed eslint-disable (${disallowEslintDisable})`,
    )
  }

  const knownFiles = new Set(sources.keys())
  const resolveTarget =
    options.resolver ??
    ((fromFile: string, specifier: string, known: ReadonlySet<string>) =>
      resolveModuleSpecifier(fromFile, specifier, known, workspaces))

  const parsedFacade = parseFacadeModuleFromSource(facadeFile, facadeSource)
  if (parsedFacade.nonExportStatements.length > 0) {
    violations.push(
      `${facadeDisplay} must stay a pure re-export facade; found non-export statements: ${parsedFacade.nonExportStatements.join(", ")}`,
    )
  }
  for (const invalidExport of parsedFacade.invalidExportStatements) {
    violations.push(
      `${facadeDisplay} must re-export from a module specifier; invalid export: ${invalidExport}`,
    )
  }
  for (const decl of parsedFacade.declarations) {
    if (decl.isWildcard || decl.isNamespaceExport) {
      violations.push(
        `${facadeDisplay} must use explicit named/default re-exports instead of wildcard export from "${decl.specifier}"`,
      )
      continue
    }

    if (allowedSharedTypeModules.has(decl.specifier)) {
      if (!decl.isTypeOnly || decl.valueExports.length > 0) {
        violations.push(
          `${facadeDisplay} may only re-export types (not runtime values) from shared module "${decl.specifier}"`,
        )
      }
      continue
    }

    const resolved = resolveTarget(facadeFile, decl.specifier, knownFiles)
    if (resolved !== null) {
      if (!isInsideDir(resolved, privateSubdir)) {
        violations.push(
          `${facadeDisplay} may only re-export workspace modules from ${formatDisplayPath(privateSubdir)}/, got "${decl.specifier}" -> ${formatDisplayPath(resolved)}`,
        )
      }
      continue
    }

    violations.push(
      `${facadeDisplay} may not re-export external module "${decl.specifier}" (only type-only re-exports from [${Array.from(allowedSharedTypeModules).join(", ")}] are allowed)`,
    )
  }

  for (const expectedName of options.expectedValueExports ?? []) {
    if (!parsedFacade.valueExports.has(expectedName)) {
      violations.push(
        `${facadeDisplay} is missing required public value export "${expectedName}"`,
      )
    }
  }
  for (const expectedType of options.expectedTypeExports ?? []) {
    if (!parsedFacade.typeExports.has(expectedType)) {
      violations.push(
        `${facadeDisplay} is missing required public type export "${expectedType}"`,
      )
    }
  }

  const privateFiles = Array.from(sources.keys())
    .filter((file) => isInsideDir(file, privateSubdir) && !isDeclarationOrTestFile(file))
    .sort()

  if (privateFiles.length === 0) {
    violations.push(
      `Expected at least one private source file inside ${formatDisplayPath(privateSubdir)}/`,
    )
  }

  for (const privFile of privateFiles) {
    const content = sources.get(privFile) ?? ""
    const privDisplay = formatDisplayPath(privFile)
    if (hasDisallowedEslintDisable(content, disallowEslintDisable)) {
      violations.push(
        `${privDisplay} contains disallowed eslint-disable (${disallowEslintDisable})`,
      )
    }
    const loc = countLoc(content)
    if (loc >= maxPrivateFileLoc) {
      violations.push(
        `Expected ${privDisplay} < ${maxPrivateFileLoc} LOC, got ${loc}`,
      )
    }
  }

  const graph = analyzeDependencyGraph(sources, {
    workspaces,
    includeTypeOnly: false,
    resolver: resolveTarget,
  })

  if (graph.sccs.length > 0) {
    for (const group of graph.sccs) {
      violations.push(
        `Runtime dependency cycle detected: ${group.map(formatDisplayPath).join(" <-> ")}`,
      )
    }
  }

  for (const fromFile of graph.files) {
    if (fromFile === facadeFile) continue
    const runtimeTargets = graph.runtimeEdges.get(fromFile) ?? new Set<string>()
    const typeOnlyTargets = graph.typeOnlyEdges.get(fromFile) ?? new Set<string>()

    if (isInsideDir(fromFile, privateSubdir)) {
      if (runtimeTargets.has(facadeFile) || typeOnlyTargets.has(facadeFile)) {
        violations.push(
          `Private submodule ${formatDisplayPath(fromFile)} must not import its own facade ${facadeDisplay}`,
        )
      }
      continue
    }

    for (const target of [...runtimeTargets, ...typeOnlyTargets]) {
      if (isInsideDir(target, privateSubdir)) {
        violations.push(
          `External module ${formatDisplayPath(fromFile)} must import via ${facadeDisplay} instead of private submodule ${formatDisplayPath(target)}`,
        )
      }
    }
  }

  return {
    facadeFile,
    privateSubdir,
    privateFiles,
    facadeValueExports: Array.from(parsedFacade.valueExports).sort(),
    facadeTypeExports: Array.from(parsedFacade.typeExports).sort(),
    violations,
  }
}

export function assertPageDecompositionBoundary(
  options: PageBoundaryOptions,
): PageBoundaryCheckResult {
  const result = collectPageBoundaryViolations(options)
  assert.equal(
    result.violations.length,
    0,
    `Page boundary violations for ${formatDisplayPath(result.facadeFile)}:\n- ${result.violations.join("\n- ")}`,
  )
  return result
}
