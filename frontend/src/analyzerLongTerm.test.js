import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  HOLD_DAYS_MAX,
  LONG_TERM_HOLD_DAYS_MAX,
  buildPaperPlanPayload,
  canMakePaperPlan,
  formatDuration,
  holdDaysMax,
  normalizeAnalyzeResult,
  validateAnalyzeInput,
} from './analyzer.js'
import { ANALYZER_HORIZON_LIST, HORIZON_LIST } from './horizons.js'

test('long-term is an Analyzer horizon only', () => {
  assert.deepEqual(ANALYZER_HORIZON_LIST.map(item => item.id), ['scalp', 'intraday', 'swing', 'long_term'])
  assert.deepEqual(HORIZON_LIST.map(item => item.id), ['scalp', 'intraday', 'swing'])
  assert.equal(formatDuration('long_term', 730), 'Long-term · 730 days')
})

test('hold days allow years only for long-term', () => {
  assert.equal(holdDaysMax('swing'), HOLD_DAYS_MAX)
  assert.equal(holdDaysMax('long_term'), LONG_TERM_HOLD_DAYS_MAX)
  const target = [{ kind: 'stock', symbol: 'AAPL' }]
  assert.equal(validateAnalyzeInput({ targets: target, horizon: 'long_term', hold_days: 730 }).ok, true)
  assert.equal(validateAnalyzeInput({ targets: target, horizon: 'swing', hold_days: 730 }).ok, false)
  assert.equal(validateAnalyzeInput({ targets: target, horizon: 'long_term', hold_days: LONG_TERM_HOLD_DAYS_MAX + 1 }).ok, false)
})

test('long-term plan opens the manual order ticket, not automation', () => {
  const result = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'msft' },
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 100000, risk_pct: 0.01, risk_dollars: 1000, quantity: 99 },
    facts: { long_term: { trend: 'up', history_years: 5 } },
  })
  assert.match(canMakePaperPlan(result, { horizon: 'long_term' }).reason, /order ticket/)
  const plan = buildPaperPlanPayload(result, { horizon: 'long_term' })
  assert.equal(plan.href, '/?source=live&symbol=MSFT#manual-order')
  assert.equal(plan.orderTicket, true)
  assert.equal(plan.autoStart, false)
  assert.equal(result.facts.longTerm.trend, 'up')
  assert.match(buildPaperPlanPayload(result, { horizon: 'swing' }).href, /source=automation/)
})
