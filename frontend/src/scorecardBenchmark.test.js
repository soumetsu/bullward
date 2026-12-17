import { test } from 'node:test'
import assert from 'node:assert/strict'
import { formatBenchmark } from './scorecardBenchmark.js'

test('formatBenchmark warns when the rule trails buy-and-hold', () => {
  const line = formatBenchmark({
    buy_hold_after_tax_return_pct: 640, strategy_return_pct: 22.6, time_in_market_pct: 31.2,
    beats_buy_hold: false, short_window: false,
  })
  assert.deepEqual(line, {
    text: 'Buy and hold returned +640.0% after tax over the same period (rule: +22.6%, in the market 31% of the time). The rule trails buy-and-hold.',
    warn: true,
  })
})

test('formatBenchmark: a winning rule, a losing benchmark and a short window', () => {
  const line = formatBenchmark({
    buy_hold_after_tax_return_pct: -4.25, strategy_return_pct: 1.5, time_in_market_pct: 12,
    beats_buy_hold: true, short_window: true, oos_sessions: 30,
  })
  assert.equal(line.warn, false)
  assert.equal(line.text,
    'Buy and hold returned -4.3% after tax over the same period (rule: +1.5%, in the market 12% of the time); short window of 30 sessions only.')
  assert.equal(formatBenchmark({ buy_hold_after_tax_return_pct: 1234.5, strategy_return_pct: 0 }).text,
    'Buy and hold returned +1,234.5% after tax over the same period (rule: 0.0%). The rule trails buy-and-hold.')
})

test('formatBenchmark returns null for older scorecards without a benchmark', () => {
  assert.equal(formatBenchmark(null), null)
  assert.equal(formatBenchmark(undefined), null)
  assert.equal(formatBenchmark({ summary: 'x' }), null)
  assert.equal(formatBenchmark({ buy_hold_after_tax_return_pct: 'n/a', strategy_return_pct: 1 }), null)
})
