import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const server = await createServer({
  root, configFile: false, logLevel: 'silent',
  resolve: { alias: { '@': resolve(root, 'src') } },
  server: { middlewareMode: true, watch: { ignored: ['**/*'] } },
})
after(() => server.close())
const { reportPayoutDisplay, reportSettlementLabel } = await server.ssrLoadModule('/src/lib/reports.ts')

test('negotiated report distinguishes own settled, waiting and review states', () => {
  const row = { status: 'APPROVED', order_payment_status: 'PARTIALLY_REFUNDED',
    negotiated_settlement: true, payout_amount: 3000 }
  assert.match(reportPayoutDisplay(row), /^协商保留收益/)
  assert.equal(reportSettlementLabel({ ...row, settlement_status: 'SETTLED' }), '已结算（以钱包为准）')
  assert.equal(reportSettlementLabel({ ...row, settlement_status: 'WAITING' }), '待本人结算条件满足')
  assert.equal(reportSettlementLabel({ ...row, settlement_status: 'REVIEW' }), '收益待核对')
  assert.equal(reportSettlementLabel({ ...row, negotiated_settlement: false, settlement_status: 'SETTLED' }),
    '已部分退款，净收益以钱包流水为准')
})

test('precise report uses posted hundredths and keeps missing proof unknown', () => {
  const row = { status: 'APPROVED', settlement_status: 'SETTLED', payout_amount: 140,
    precise_income: { coin_units_per_coin: 100, expected_income: 1395, posted_income: 1395 } }
  assert.match(reportPayoutDisplay(row), /^已入账 13 /)
  assert.equal(reportSettlementLabel(row), '已入账（可能冻结）')
  assert.equal(reportPayoutDisplay({ ...row, precise_income: { coin_units_per_coin: 100 } }), '收益待核对')
})

test('report amount without a new settlement uses the current store unit', () => {
  const row = { status: 'PENDING', expected_income: 1195 }
  assert.match(reportPayoutDisplay({ ...row, coin_units_per_coin: 100 }), /^预计 11 /)
  assert.match(reportPayoutDisplay({ ...row, expected_income: 119 }), /^预计 11 /)
  assert.equal(reportPayoutDisplay({ ...row, coin_units_per_coin: 1 }), '收益待核对')
})

test('report payout excludes separately posted add-on income', () => {
  const row = { status: 'APPROVED', settlement_status: 'SETTLED', coin_units_per_coin: 100,
    expected_income: 1395, payout_amount: 1395,
    precise_income: { coin_units_per_coin: 100, expected_income: 2325, posted_income: 2325 } }
  assert.match(reportPayoutDisplay(row), /^已入账 13 /)
  assert.equal(reportSettlementLabel({ ...row, payout_amount: 0 }), '已结算（收益为 0）')
})
