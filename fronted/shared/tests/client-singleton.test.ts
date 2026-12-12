import assert from "node:assert/strict"
import { readdirSync, readFileSync } from "node:fs"
import { join, relative, resolve, dirname } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"

const here = dirname(fileURLToPath(import.meta.url))
const frontedDir = resolve(here, "../..")

function walkSourceFiles(dir: string): string[] {
  const result: string[] = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const fullPath = join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === "node_modules" || entry.name === "dist") continue
      result.push(...walkSourceFiles(fullPath))
    } else if (/\.(?:ts|tsx)$/.test(entry.name) && !/\.test\.(?:ts|tsx)$/.test(entry.name)) {
      result.push(fullPath)
    }
  }
  return result
}

const targets = [
  { app: "boss", expectedFile: "src/business/api.ts" },
  { app: "provider", expectedFile: "src/lib/api.ts" },
] as const

for (const { app, expectedFile } of targets) {
  test(`${app} calls createApiClient( in only one source file (${expectedFile})`, () => {
    const appDir = resolve(frontedDir, app)
    const srcDir = resolve(appDir, "src")
    const matches: Array<{ file: string; count: number }> = []
    for (const filePath of walkSourceFiles(srcDir)) {
      const source = readFileSync(filePath, "utf8")
      const hits = source.match(/\bcreateApiClient\s*\(/g)
      if (hits && hits.length > 0) {
        matches.push({
          file: relative(appDir, filePath).replaceAll("\\", "/"),
          count: hits.length,
        })
      }
    }
    assert.deepEqual(matches, [{ file: expectedFile, count: 1 }])
  })
}
