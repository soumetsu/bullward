import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  SYMBOLS, TIERS, allocationRows, bandLabel, drift, executeRebalance, fetchGuidedPlan, openProposal, pauseGuidedPlan,
  proposalSummary, proposalTotals, proposeRebalance, saveGuidedPlan, staleSymbols, tierById, triggerLabel, weight,
} from './guided.js'

const source = readFileSync(new URL('../../backend/guided_investing.py', import.meta.url), 'utf8')

test('tier weights match the backend and each sums to 100', () => {
  assert.deepEqual(TIERS.map(tier => tier.id), ['conservative', 'moderate', 'growth', 'aggressive'])
  for (const tier of TIERS) {
    assert.equal(SYMBOLS.reduce((sum, symbol) => sum + tier.targets[symbol], 0), 100)
    const python = `"targets": {${SYMBOLS.map(symbol => `"${symbol}": ${tier.targets[symbol]}`).join(', ')}}`
    assert.ok(source.includes(python), `backend weights of ${tier.id}`)
  }
  assert.equal(tierById('balanced'), null)
})

test('percentages are tenths and drift is signed', () => {
  assert.equal(weight(47.44), '47.4%')
  assert.equal(weight(null), '—')
  assert.equal(drift(2.44), '+2.4%')
  assert.equal(drift(-1.8), '-1.8%')
  assert.equal(drift(-0.01), '0.0%')
  assert.equal(drift(undefined), '—')
  assert.equal(bandLabel(5), '±5.0%')
})

const overview = {
  plan: { tier: 'moderate', targets: tierById('moderate').targets, drift_band_pct: 5 },
  holdings: { VTI: 20, VXUS: 0, BND: 0, SGOV: 0 },
  quotes: { VTI: { price: '300', fresh: true }, BND: { price: '75', fresh: false } },
  drift: { positions: { VTI: { value: '6000', current_pct: 60, drift_pct: 15 }, BND: { value: '0', current_pct: 0, drift_pct: -30 } } },
}

test('allocation rows flag drift at or beyond the band', () => {
  const [vti, vxus, bnd] = allocationRows(overview, 'growth')
  assert.deepEqual([vti.target, vti.current, vti.drift, vti.outside, vti.value], [45, 60, 15, true, 6000])
  assert.equal(bnd.outside, true)
  assert.deepEqual([vxus.current, vxus.value, vxus.outside], [null, null, false])
})

test('without a plan the selected tier gives the targets and drift is unknown', () => {
  const rows = allocationRows({ holdings: { VTI: 2 }, quotes: { VTI: { price: '300' } } }, 'growth')
  assert.deepEqual([rows[0].target, rows[0].value, rows[0].drift, rows[0].outside], [60, 600, null, false])
  assert.equal(allocationRows(null, 'aggressive')[3].target, 0)
})

const proposal = {
  status: 'proposed', trigger_reason: 'drift_band', drift: { cash_after: '12.50' },
  trades: [
    { symbol: 'VTI', side: 'sell', quantity: 3, estimated_value: '899.82' },
    { symbol: 'BND', side: 'buy', quantity: 10, estimated_value: '750.30' },
    { symbol: 'VXUS', side: 'buy', quantity: 2, estimated_value: '120.06' },
  ],
}

test('a proposal is summed up by side', () => {
  assert.equal(proposalSummary(proposal), 'Drift outside band · 1 sell · 2 buys')
  assert.equal(proposalSummary({ trades: [] }), 'No trades needed.')
  assert.equal(triggerLabel('cash_deployment'), 'Cash deployment')
  const totals = proposalTotals(proposal)
  assert.equal(totals.sold, 899.82)
  assert.equal(totals.bought.toFixed(2), '870.36')
  assert.equal(totals.cashAfter, 12.5)
  assert.deepEqual(staleSymbols(proposal, overview.quotes), ['BND', 'VXUS'])
  assert.equal(openProposal({ proposals: [{ status: 'superseded' }, proposal] }), proposal)
  assert.equal(openProposal({ proposals: [{ status: 'executed' }] }), null)
})

test('API calls name the paper routes and send no prices or LIVE header', async () => {
  const calls = []
  const real = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    calls.push([options.method ?? 'GET', url, options.body ? JSON.parse(options.body) : null,
      new Headers(options.headers).get('X-Bullward-Environment')])
    return { ok: true, status: 200, json: async () => ({}) }
  }
  try {
    await fetchGuidedPlan('book 1')
    await saveGuidedPlan('b', { tier: 'growth', drift_band_pct: '7.5', rebalance_cadence: 'annual', auto_deploy_cash: false, extra: 1 })
    await proposeRebalance('b')
    await executeRebalance('p1')
    await pauseGuidedPlan('b')
    await assert.rejects(async () => fetchGuidedPlan('lv_' + 'a'.repeat(32)), /LIVE account/)
  } finally { globalThis.fetch = real }
  assert.deepEqual(calls, [
    ['GET', '/api/guided/plan/book%201', null, null],
    ['PUT', '/api/guided/plan/b', { tier: 'growth', drift_band_pct: 7.5, rebalance_cadence: 'annual', auto_deploy_cash: false }, null],
    ['POST', '/api/guided/plan/b/propose', {}, null],
    ['POST', '/api/guided/proposals/p1/execute', {}, null],
    ['POST', '/api/guided/plan/b/pause', {}, null],
  ])
})
