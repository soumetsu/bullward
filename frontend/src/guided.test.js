import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  CADENCES, DRIFT_ONLY, FEEL, KINDS, SYMBOLS, TIERS, allocationRows, day, difference, executeRebalance, fetchGuidedPlan,
  investedValue, nextRebalance, openProposal, pauseGuidedPlan, planStatus, proposalSummary, proposalTotals, proposeRebalance, saveGuidedPlan, staleSymbols, tierById, triggerLabel, weight,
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

test('every mix, fund and schedule has words, and the schedules are the backend\'s', () => {
  for (const tier of TIERS) assert.ok(FEEL[tier.id], tier.id)
  for (const symbol of SYMBOLS) assert.ok(KINDS[symbol], symbol)
  const cadences = source.match(/CADENCE_DAYS = \{(.*)\}/)[1].match(/\w+(?=":)/g)
  assert.deepEqual([...CADENCES.map(item => item.id), DRIFT_ONLY], cadences)
})

test('percentages are tenths, differences are signed points and days are plain', () => {
  assert.equal(weight(47.44), '47.4%')
  assert.equal(weight(null), '—')
  assert.equal(difference(2.44), '+2.4 pts')
  assert.equal(difference(-1.8), '-1.8 pts')
  assert.equal(difference(-0.01), '0.0 pts')
  assert.equal(difference(undefined), '—')
  assert.equal(day('2027-03-23'), 'Mar 23, 2027')
  assert.equal(day('2026-12-23T23:59:00+00:00'), 'Dec 23, 2026')
  assert.equal(day(null), '—')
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

test('before the first purchase no fund counts as off target', () => {
  const empty = { ...overview, holdings: { VTI: 0, VXUS: 0, BND: 0, SGOV: 0 },
    drift: { positions: { VTI: { value: '0', current_pct: 0, drift_pct: -45 } } } }
  const [vti] = allocationRows(empty, 'moderate')
  assert.deepEqual([vti.current, vti.target, vti.drift, vti.outside], [0, 45, null, false])
})

test('the invested value is a dash rather than too small while a held fund has no price', () => {
  assert.equal(investedValue([{ shares: 2, value: 600 }, { shares: 0, value: null }, { shares: 1, value: 75.5 }]), 675.5)
  assert.equal(investedValue([{ shares: 2, value: 600 }, { shares: 3, value: null }]), null)
  assert.equal(investedValue([]), 0)
})

test('the status says where the plan stands and offers an action only when there is one', () => {
  const dollars = value => `$${value.toFixed(0)}`
  const at = (check, plan = {}, more = {}) => ({ cash: '50000', holdings: { VTI: 1 }, missing_prices: [], check: { next_rebalance_on: '2027-03-23', ...check },
    plan: { tier: 'growth', rebalance_cadence: 'quarterly', last_rebalanced_at: '2026-12-23T15:00:00+00:00', ...plan }, ...more })
  const said = overview => { const { title, detail, action } = planStatus(overview, dollars); return [title, detail, action, nextRebalance(overview)] }
  assert.equal(planStatus({ plan: null, check: null }, dollars), null)
  assert.equal(nextRebalance(null), '—')
  const none = { holdings: { VTI: 0 } }
  assert.deepEqual(said(at({ state: 'not_funded', needs_action: true }, {}, none)),
    ['Not funded yet', '$50000 in paper cash is ready to go into the Growth mix.', 'Review first purchase', 'After first purchase'])
  assert.equal(planStatus(at({ state: 'not_funded', needs_action: false }), dollars).action, null)
  assert.deepEqual(said(at({ state: 'on_target' })), ['On target', 'Your funds are close to their targets. There is nothing to do.', null, 'Mar 23, 2027'])
  assert.equal(nextRebalance(at({ state: 'on_target', rebalance_due: true })), 'Due, no trades needed')
  assert.equal(nextRebalance(at({ state: 'on_target', next_rebalance_on: null }, { rebalance_cadence: 'drift_only' })), 'When off target')
  assert.deepEqual(said(at({ state: 'cash_ready', buy_total: '812.4', needs_action: true })),
    ['Cash ready to invest', 'About $812 of idle cash can go into funds below their target.', 'Review purchase', 'Mar 23, 2027'])
  const weights = { drift: { positions: { VTI: { drift_pct: 6.24, target_pct: 60 }, BND: { drift_pct: -6.5, target_pct: 15 } } } }
  assert.deepEqual(said(at({ state: 'rebalance', trigger: 'drift_band' }, {}, weights)),
    ['Rebalance suggested', 'BND is 6.5 points below its 15% target.', 'Review rebalance', 'Now'])
  assert.equal(planStatus(at({ state: 'rebalance', trigger: 'quarterly' }), dollars).detail, 'Your scheduled rebalance was due Mar 23, 2027.')
  assert.equal(planStatus(at({ state: 'rebalance', trigger: 'quarterly' }, { last_rebalanced_at: null }), dollars).detail, 'Your funds do not match the Growth mix yet.')
  assert.match(planStatus(at({ state: 'no_price' }, {}, { missing_prices: ['BND', 'SGOV'] }), dollars).detail, /BND, SGOV/)
  assert.deepEqual([planStatus(at({ state: 'paused' }), dollars).action, nextRebalance(at({ state: 'paused' }))], [null, 'Paused'])
  assert.deepEqual(said(at({ state: 'no_trade', rebalance_due: true }, {}, weights)),
    ['No trade fits yet', 'BND is 6.5 points below its 15% target, but the plan trades whole shares only and none fits yet. Adding cash would help.', null, 'When a trade fits'])
  assert.equal(nextRebalance(at({ state: 'no_price', rebalance_due: true })), 'When prices arrive', 'not a date in the past')
  assert.equal(nextRebalance(at({ state: 'no_price', rebalance_due: false })), 'Mar 23, 2027')
  assert.equal(nextRebalance(at({ state: 'no_price', rebalance_due: true }, {}, none)), 'After first purchase')
})

const proposal = {
  id: 'p1', status: 'proposed', trigger_reason: 'drift_band', drift: { cash_after: '12.50' },
  trades: [
    { symbol: 'VTI', side: 'sell', quantity: 3, estimated_value: '899.82' },
    { symbol: 'BND', side: 'buy', quantity: 10, estimated_value: '750.30' },
    { symbol: 'VXUS', side: 'buy', quantity: 2, estimated_value: '120.06' },
  ],
}

test('a proposal is summed up by side', () => {
  assert.equal(proposalSummary(proposal), 'Fund too far from target · 1 sell · 2 buys')
  assert.equal(proposalSummary({ trigger_reason: 'quarterly', trades: [{ side: 'buy' }] }, true), 'First purchase · 1 buy')
  assert.equal(proposalSummary({ trades: [] }), 'No trades needed.')
  assert.equal(triggerLabel('cash_deployment'), 'Invest idle cash')
  const totals = proposalTotals(proposal)
  assert.equal(totals.sold, 899.82)
  assert.equal(totals.bought.toFixed(2), '870.36')
  assert.equal(totals.cashAfter, 12.5)
  assert.deepEqual(staleSymbols(proposal, overview.quotes), ['BND', 'VXUS'])
  assert.equal(openProposal({ check: { open_review: 'p1' }, proposals: [{ id: 'p0', status: 'superseded' }, proposal] }), proposal)
  assert.equal(openProposal({ check: { open_review: null }, proposals: [proposal] }), null, 'a review the backend no longer offers')
  assert.equal(openProposal({ check: {}, proposals: [{ status: 'proposed' }] }), null)
  assert.equal(openProposal({ plan: null, check: null, proposals: [] }), null)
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
