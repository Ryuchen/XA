import assert from "node:assert/strict"
import test from "node:test"
import { fundingQuery, matchesFundingPreview, canExecuteFundingPreview } from "./negotiation-funding"

void test("funding uses the current book while an old proposal keeps its original integer amount", () => {
  assert.deepEqual(fundingQuery(5000, 10, 100), {refund_units: 50000, coin_units_per_coin: 100})
  assert.deepEqual(fundingQuery(5000, 10, 10), {refund_units: 5000, coin_units_per_coin: 10})
  assert.deepEqual(fundingQuery(5000, 10), {refund_units: 5000})
  assert.deepEqual(fundingQuery(100, 100, 100), {refund_units: 100, coin_units_per_coin: 100})
  for (const [amount, from, current] of [[100, 10, "100"], [101, 100, 10], [Number.MAX_SAFE_INTEGER, 10, 100]] as const) {
    assert.throws(() => fundingQuery(amount, from, current), /待核对/)
  }
})

void test("funding proves the signed assets in the book unit and honors an exact tail shortage", () => {
  const query = fundingQuery(5000, 10, 100)
  const signed = {refund_coin_units: 3000, refund_points_hundredths: 5000, provider_terms: [{account_id: 23, burden_units: 5000}]}
  const result = { ...query, refund_coin_units: 30000, refund_points_hundredths: 5000,
    providers: [{account_id: 23, pending_income_units: 42000, wallet_units: 3005, deposit_units: 4994, shortfall_units: 1}],
    book_amounts_sufficient: false, execution_check_required: true, executable: false, read_only_points: false }
  assert.equal(matchesFundingPreview(result, query, {terms: signed, units: 10}), true)
  assert.equal(canExecuteFundingPreview(result), false)
  for (const changed of [{refund_coin_units: 3000}, {refund_points_hundredths: 4999}, {coin_units_per_coin: 10},
    {refund_units: 5000}, {providers: [{account_id: 23}]}, {providers: [{...result.providers[0], account_id: 24}]},
    {providers: [{...result.providers[0], wallet_units: 3006}]}, {provider_recovery_display_only: true},
    {book_amounts_sufficient: true}, {executable: undefined}]) {
    assert.equal(matchesFundingPreview({...result, ...changed}, query, {terms: signed, units: 10}), false)
  }
  assert.equal(canExecuteFundingPreview({...result, book_amounts_sufficient: true, executable: true, read_only_points: true}), false)
  assert.equal(canExecuteFundingPreview({book_amounts_sufficient: true, read_only_points: false, executable: false}), false)
  assert.equal(canExecuteFundingPreview({book_amounts_sufficient: true, executable: false}), true)
  assert.equal(canExecuteFundingPreview({book_amounts_sufficient: true, execution_check_required: true}), false)
  assert.equal(canExecuteFundingPreview({book_amounts_sufficient: true}), true)
  assert.equal(matchesFundingPreview({...result, refund_coin_units: 0, book_amounts_sufficient: true, providers: [{account_id: 23,
    pending_income_units: 0, wallet_units: 0, deposit_units: 0, shortfall_units: 0}]}, query,
    {terms: {...signed, refund_coin_units: 0, provider_terms: [{account_id: 23, burden_units: 0}]}, units: 10}), true)
})
