import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  COMBINED_BASE_MODE,
  buildRiskOverrides,
  buildStartPayload,
  collectRunInsights,
  flattenCountdown,
  fractionHint,
  normalizeAutomationOptions,
  resolveStrategyChoice,
  riskFields,
  riskLabel,
  signalLabel,
  signalTone,
} from './automationOptions.js'

// Mock of GET /api/automation/options per the shared Wave 2 contract.
const optionsPayload = {
  strategies: [
    { name: 'sma', label: 'SMA crossover', description: 'Server SMA help.' },
    { name: 'ai', label: 'OpenAI', description: 'Server AI help.' },
    { name: 'RSI+EMA+VWAP', label: 'RSI + EMA + VWAP', description: 'Weighted vote.' },
    { name: 'MACD+RSI', components: ['macd', 'rsi'], agreement: 'all_agree' },
    { name: 'RSI+EMA+VWAP', label: 'duplicate' },
    { label: 'nameless' },
  ],
  risk_defaults: {
    risk_pct: 0.01, stop_pct: 0.35, take_profit_pct: 0.5, option_max_spread_pct: 0.1,
    option_min_open_interest: 500, max_quote_age_ms: 30000, zero_dte_stop_pct: 0.25,
    require_spot_sync: true, 'bad key': 3, junk: 'text', nan: Number.NaN,
  },
  news_available: true,
  ignore_news_default: true,
}

test('normalizeAutomationOptions splits built-in modes from combined strategies', () => {
  const options = normalizeAutomationOptions(optionsPayload)
  assert.equal(options.loaded, true)
  assert.deepEqual(options.combined.map(s => s.name), ['RSI+EMA+VWAP', 'MACD+RSI'])
  assert.equal(options.combined[0].id, 'combined:RSI+EMA+VWAP')
  assert.match(options.combined[1].description, /macd, rsi.*All components must agree/)
  assert.equal(options.combined[1].label, 'MACD+RSI')
  assert.equal(options.modeHelp.sma, 'Server SMA help.')
  assert.equal(options.modeHelp.openai, 'Server AI help.')
  assert.deepEqual(Object.keys(options.riskDefaults).sort(),
    ['max_quote_age_ms', 'option_max_spread_pct', 'option_min_open_interest', 'require_spot_sync', 'risk_pct', 'stop_pct', 'take_profit_pct', 'zero_dte_stop_pct'])
  assert.equal(options.newsAvailable, true)
  assert.equal(options.ignoreNewsDefault, true)
})

test('normalizeAutomationOptions falls back safely when the endpoint is missing', () => {
  const options = normalizeAutomationOptions(null)
  assert.equal(options.loaded, false)
  assert.deepEqual(options.combined, [])
  assert.deepEqual(options.riskDefaults, {})
  assert.equal(options.newsAvailable, false)
  assert.equal(options.ignoreNewsDefault, true)
  assert.equal(normalizeAutomationOptions({ ignore_news_default: false }).ignoreNewsDefault, false)
})

test('resolveStrategyChoice maps selector values to mode and strategy', () => {
  assert.deepEqual(resolveStrategyChoice('ema'), { mode: 'ema', strategy: null })
  assert.deepEqual(resolveStrategyChoice('openai'), { mode: 'openai', strategy: null })
  assert.deepEqual(resolveStrategyChoice('combined:RSI+ADX'), { mode: COMBINED_BASE_MODE, strategy: 'RSI+ADX' })
})

test('riskFields groups every default and labels known keys', () => {
  const groups = riskFields(normalizeAutomationOptions(optionsPayload).riskDefaults)
  const names = groups.map(g => g.name)
  assert.deepEqual(names, ['Sizing', 'Exits', 'Liquidity', 'Quote freshness', '0DTE'])
  const all = groups.flatMap(g => g.fields)
  assert.equal(all.length, 8)
  const oi = all.find(f => f.key === 'option_min_open_interest')
  assert.equal(oi.label, 'Option · Min open interest')
  assert.equal(oi.step, 1)
  const spread = all.find(f => f.key === 'option_max_spread_pct')
  assert.equal(spread.fraction, true)
  assert.equal(spread.step, 'any')
  assert.equal(all.find(f => f.key === 'require_spot_sync').type, 'boolean')
  assert.equal(riskLabel('zero_dte_stop_pct'), '0DTE · Stop loss (fraction)')
  assert.equal(riskLabel('some_new_threshold_ms'), 'Some new threshold (ms)')
  assert.equal(fractionHint(0.1), '= 10%')
})

test('buildRiskOverrides sends only changed, valid, known keys', () => {
  const defaults = normalizeAutomationOptions(optionsPayload).riskDefaults
  const values = { ...defaults, risk_pct: '0.02', stop_pct: 0.35, require_spot_sync: false, max_quote_age_ms: '', unknown: 5 }
  const { overrides, errors } = buildRiskOverrides(values, defaults)
  assert.deepEqual(overrides, { risk_pct: 0.02, require_spot_sync: false })
  assert.deepEqual(Object.keys(errors), ['max_quote_age_ms'])
  assert.deepEqual(buildRiskOverrides({ ...defaults }, defaults), { overrides: {}, errors: {} })
  assert.equal(buildRiskOverrides({ stop_pct: -1 }, defaults).errors.stop_pct, 'Must be zero or more.')
})

test('buildStartPayload keeps old defaults and adds Wave 2 fields', () => {
  const base = { symbols: ['SPY'], mode: 'sma', short: 2, long: 3 }
  assert.deepEqual(buildStartPayload(base), { ...base, ignore_news: true, supervisor: false })
  assert.deepEqual(
    buildStartPayload(base, { strategy: 'RSI+ADX', ignoreNews: false, supervisor: true, riskOverrides: { risk_pct: 0.02 } }),
    { ...base, ignore_news: false, supervisor: true, strategy: 'RSI+ADX', risk_overrides: { risk_pct: 0.02 } },
  )
})

// Mock of GET /api/paper/automation/{run_id} with the Wave 2 state fields.
const runState = {
  run: { id: 'r1', enabled: true, symbols: ['SPY', 'QQQ'], strategy: 'RSI+EMA+VWAP', ignore_news: true, risk_overrides: { risk_pct: 0.02 } },
  account: { cash: 1000, shares: 0 },
  jobs: [],
  flatten_at: '2026-12-15T15:30:00-05:00',
  symbols: {
    SPY: {
      signal: {
        strategy: 'RSI+EMA+VWAP', signal: 1, score: 0.6667, regime: 'trend', confidence: 0.7, ready: true,
        votes: { rsi: { signal: 1, weight: 1, confidence: 0.8, ready: true, reason: 'RSI recovered.' }, vwap: { signal: 0, weight: 1, ready: false, reason: 'warming' } },
        reasons: ['rsi: RSI recovered.'],
      },
      sizing: { risk_quantity: 3, max_loss: 42.5 },
      gates: { ok: false, reasons: [{ code: 'spread_wide', message: 'Spread 12% exceeds 10%.' }, 'stale quote'] },
    },
  },
  positions: [
    { symbol: 'SPY   261215C00600000', quantity: 2, exit_plan: { stop_loss: 1.3, take_profit: 3, trail_distance: 0.4, time_cutoff: '15:30', zero_dte: true }, sizing: { risk_quantity: 2, max_loss: 60 }, flatten_at: '2026-12-15T15:30:00-05:00' },
  ],
}

test('collectRunInsights reads per-symbol signal, gates, sizing and exit plans', () => {
  const insights = collectRunInsights(runState, ['SPY'])
  assert.equal(insights.strategy, 'RSI+EMA+VWAP')
  assert.equal(insights.ignoreNews, true)
  assert.deepEqual(insights.riskOverrides, { risk_pct: 0.02 })
  assert.equal(insights.flattenAt, '2026-12-15T15:30:00-05:00')
  assert.equal(insights.hasEngineDetail, true)
  assert.deepEqual(insights.rows.map(r => r.symbol), ['SPY', 'QQQ'])
  const [spy, qqq] = insights.rows
  assert.equal(spy.signal.signal, 'buy')
  assert.equal(spy.signal.regime, 'trend')
  assert.deepEqual(spy.signal.votes.map(v => [v.name, v.signal, v.ready]), [['rsi', 'buy', true], ['vwap', 'hold', false]])
  assert.deepEqual(spy.sizing, { riskQuantity: 3, maxLoss: 42.5 })
  assert.equal(spy.gates.ok, false)
  assert.deepEqual(spy.gates.reasons, [{ code: 'spread_wide', message: 'Spread 12% exceeds 10%.' }, { code: '', message: 'stale quote' }])
  assert.equal(spy.positions.length, 1)
  assert.deepEqual(spy.positions[0].exitPlan, { stopLoss: 1.3, takeProfit: 3, trailDistance: 0.4, timeCutoff: '15:30', zeroDte: true })
  assert.equal(spy.flattenAt, '2026-12-15T15:30:00-05:00')
  assert.equal(qqq.signal, null)
  assert.deepEqual(qqq.positions, [])
})

test('collectRunInsights tolerates the pre-Wave-2 state shape', () => {
  const insights = collectRunInsights({ run: { id: 'r', strategy: 'sma-2-3', symbols: ['SPY'] }, account: {}, jobs: [] })
  assert.equal(insights.hasEngineDetail, false)
  assert.equal(insights.ignoreNews, null)
  assert.deepEqual(insights.riskOverrides, {})
  assert.equal(insights.rows[0].signal, null)
  assert.equal(collectRunInsights(null).rows.length, 0)
  const arrayForm = collectRunInsights({ signals: [{ symbol: 'aapl', signal: { signal: 'sell', score: -1 } }] })
  assert.equal(arrayForm.rows[0].symbol, 'AAPL')
  assert.equal(arrayForm.rows[0].signal.signal, 'sell')
})

test('flattenCountdown counts down to the 0DTE flatten time in ET', () => {
  const at = '2026-12-15T15:30:00-05:00'
  const base = Date.parse(at)
  const far = flattenCountdown(at, base - (2 * 3600 + 5 * 60) * 1000)
  assert.equal(far.label, '0DTE flatten in 2h 05m (3:30 PM ET)')
  assert.equal(far.urgent, false)
  const near = flattenCountdown(at, base - 125_000)
  assert.equal(near.label, '0DTE flatten in 2m 05s (3:30 PM ET)')
  assert.equal(near.urgent, true)
  assert.equal(flattenCountdown(at, base + 1).label, '0DTE flatten due (3:30 PM ET)')
  assert.equal(flattenCountdown(null), null)
  assert.equal(flattenCountdown('nonsense'), null)
})

test('signal helpers label and color engine votes', () => {
  assert.equal(signalLabel(1), 'buy')
  assert.equal(signalLabel(-1), 'sell')
  assert.equal(signalLabel(0), 'hold')
  assert.equal(signalLabel('BUY'), 'buy')
  assert.equal(signalTone('buy'), 'positive-change')
  assert.equal(signalTone('sell'), 'negative-change')
  assert.equal(signalTone('hold'), '')
})
