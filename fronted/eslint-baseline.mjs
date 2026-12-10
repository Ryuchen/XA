#!/usr/bin/env node
/**
 * 前端 lint 基线门禁：冻结存量，拦住新增。
 *
 * 为什么不是直接把规则开成 error：存量还有 388 个问题没清完，开 error 会让
 * 所有人无法提交。这里改用「每条规则的命中数不得超过基线」。
 *
 * 用法：
 *   node eslint-baseline.mjs          检查（CI 用），超出基线退出码 1
 *   node eslint-baseline.mjs --update  当前状态存为新基线（只在确实清了存量后用）
 *
 * 基线文件：fronted/eslint-baseline.json
 */
import { execFileSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const baselinePath = resolve(here, 'eslint-baseline.json')
const terminals = ['admin', 'boss', 'provider', 'shared']
const update = process.argv.includes('--update')

/** 跑 eslint，返回 { 端: { 规则: 条数 } }。同一条规则出现多次按次数累计。 */
function collect(terminal) {
  const cwd = resolve(here, terminal)
  let raw
  try {
    raw = execFileSync('npx', ['eslint', 'src', '-f', 'json'], {
      cwd,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      maxBuffer: 64 * 1024 * 1024,
    })
  } catch (error) {
    // eslint 发现问题时退出码非 0，但结果仍写在 stdout。
    if (!error.stdout) throw error
    raw = error.stdout
  }
  const counts = {}
  for (const file of JSON.parse(raw)) {
    for (const message of file.messages) {
      const rule = message.ruleId ?? 'parse-error'
      counts[rule] = (counts[rule] ?? 0) + 1
    }
  }
  return counts
}

function measure() {
  const result = {}
  for (const terminal of terminals) result[terminal] = collect(terminal)
  return result
}

if (update) {
  writeFileSync(baselinePath, `${JSON.stringify(measure(), null, 2)}\n`)
  console.log(`已更新基线：${baselinePath}`)
  process.exit(0)
}

const baseline = JSON.parse(readFileSync(baselinePath, 'utf8'))
const current = measure()
const regressions = []

for (const terminal of terminals) {
  const known = baseline[terminal] ?? {}
  const now = current[terminal] ?? {}
  for (const [rule, count] of Object.entries(now)) {
    const allowed = known[rule] ?? 0
    if (count > allowed) regressions.push(`${terminal}: ${rule} 现在 ${count} 条，基线允许 ${allowed} 条`)
  }
}

if (regressions.length > 0) {
  console.error('前端 lint 超出基线（只允许减少，不允许新增）：\n')
  for (const line of regressions) console.error(`  ${line}`)
  console.error('\n修掉新加的，或在确认整体已减少后运行 node eslint-baseline.mjs --update 更新基线。')
  process.exit(1)
}

const total = terminals.reduce(
  (sum, terminal) => sum + Object.values(current[terminal]).reduce((a, b) => a + b, 0),
  0,
)
console.log(`前端 lint 基线检查通过：共 ${total} 条存量问题，无新增。`)