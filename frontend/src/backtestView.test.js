import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  buildRequest, equityGeometry, metricRows, money, planSummary, pollJob, strategyOptions, tone, validateForm,
} from './backtestView.js'

test('strategy options put AI first, then combined, SMA and single signals', () => {
  const options = strategyOptions({ strategies: [
    { name: 'sma', label: 'SMA pair', components: ['sma_cross'], kind: 'legacy' },
    { name: 'rsi', label: 'RSI', components: ['rsi'], kind: 'signal' },
    { name: 'MACD+RSI', label: 'MACD+RSI', components: ['macd', 'rsi'], kind: 'combined' },
    { name: 'ai', label: 'AI picks', components: [], kind: 'ai' },
  ] })
  assert.deepEqual(options.map(item => item.value), ['ai', 'MACD+RSI', 'sma', 'rsi'])
  assert.match(options[0].label, /AI picks/)
  assert.equal(options[1].label, 'MACD+RSI (macd + rsi)')
})

test('buildRequest uses an exclusive next-day end and numeric settings', () => {
  const body = buildRequest({
    recording: { symbol: 'AAPL', source: 'webull' }, start: '2026-12-08', end: '2026-12-09',
    strategy: 'ai', short: 2, long: 3, interval: 5,
    settings: { slippage_bps: '1.5', zero_dte: true, empty: '' },
  })
  assert.equal(body.end, '2026-12-10T00:00:00.000Z')
  assert.equal(body.start, '2026-12-08T00:00:00Z')
  assert.equal(body.slippage_bps, 1.5)
  assert.equal(body.zero_dte, true)
  assert.equal(body.interval_minutes, 5)
  assert.ok(!('empty' in body))
})

test('validateForm checks dates and SMA windows only for SMA', () => {
  assert.match(validateForm({ start: '2026-12-09', end: '2026-12-08', strategy: 'rsi' }), /start date/)
  assert.match(validateForm({ start: '2026-12-08', end: '2026-12-08', strategy: 'sma', short: 3, long: 3 }), /SMA/)
  assert.equal(validateForm({ start: '2026-12-08', end: '2026-12-08', strategy: 'rsi', short: 3, long: 3 }), '')
})

test('money, tone and metric rows format nulls and signs', () => {
  assert.equal(money(-1234.5), '−$1,234.50')
  assert.equal(money(null), '—')
  assert.equal(tone(2), 'positive-change')
  assert.equal(tone(-2), 'negative-change')
  assert.equal(tone(0), '')
  const rows = metricRows({ net_pnl: -5, gross_pnl: 3, total_costs: 8, cost_drag_pct: 266.6667, return_pct: -0.05,
    max_drawdown: 9, max_drawdown_pct: 0.09, profit_factor: null, wins: 2, win_rate: 50, expectancy_r: -0.25,
    sharpe: null, sortino: 1.234, trades: 4 })
  const byLabel = Object.fromEntries(rows.map(row => [row.label, row]))
  assert.equal(byLabel['Profit factor'].value, '∞')
  assert.equal(byLabel['Cost drag'].value, '266.67%')
  assert.equal(byLabel.Expectancy.value, '-0.25 R')
  assert.equal(byLabel.Sharpe.value, '—')
  assert.equal(byLabel['Net P&L'].tone, 'negative-change')
})

test('equityGeometry scales the curve into the box', () => {
  const geometry = equityGeometry([{ time: 'a', equity: 100 }, { time: 'b', equity: 110 }, { time: 'c', equity: 105 }],
    100, 50, 0)
  assert.equal(geometry.line, '0.0,50.0 50.0,0.0 100.0,25.0')
  assert.equal(geometry.rising, true)
  assert.equal(equityGeometry([{ time: 'a', equity: 1 }]), null)
})

test('planSummary describes model and fallback plans', () => {
  const summary = planSummary({ source: 'model', model: 'gpt-x', primary: 'RSI+ADX', rationale: 'Why',
    candidates: [{ strategy: 'RSI+ADX', settings: { rsi: { period: 10 }, adx: {} }, rationale: 'r' }],
    regime_schedule: { trend: 'RSI+ADX', range: 'flat' }, risk: { risk_pct: 0.004 }, adjustments: ['Clamped'] })
  assert.equal(summary.source, 'Model gpt-x')
  assert.equal(summary.candidates[0].settings, 'rsi period=10; adx')
  assert.deepEqual(summary.schedule, ['trend → RSI+ADX', 'range → flat'])
  assert.equal(planSummary({ source: 'fallback', fallback_reason: 'No key' }).source, 'Deterministic fallback')
})

test('pollJob waits for completion and surfaces errors and timeouts', async () => {
  const states = [{ status: 'running' }, { status: 'running' }, { status: 'done', result: { ok: 1 } }]
  let waits = 0
  const result = await pollJob(async () => states.shift(), 'id', { wait: async () => { waits++ } })
  assert.deepEqual(result, { ok: 1 })
  assert.equal(waits, 2)
  await assert.rejects(pollJob(async () => ({ status: 'error', error: 'bad range' }), 'id', { wait: async () => {} }),
    /bad range/)
  let clock = 0
  await assert.rejects(pollJob(async () => ({ status: 'running' }), 'id',
    { wait: async () => { clock += 1000 }, now: () => clock, timeoutMs: 1500 }), /still running/)
})
