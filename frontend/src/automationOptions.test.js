import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  AUTOMATION_INTERVALS,
  COMBINED_BASE_MODE,
  HIGH_RISK_INTRADAY_STRATEGY,
  buildRiskOverrides,
  buildStartPayload,
  clampRiskOverride,
  formatBps, formatFraction, formatPercentValue, formatRiskValue, formatSeconds, fromDisplayRisk, openStopRisk, riskDisplayLabel, toDisplayRisk,
  aiCallsText,
  candidateBadge,
  confirmedMap,
  formatActiveSet,
  normalizeSelection,
  normalizeSelectionPayload,
  scorecardCoverageBadge,
  pendingConfirmations,
  selectionProviderText,
  selectionSourceLabel,
  untestedSymbols,
  collectRunInsights,
  flattenCountdown,
  formatSignalParams,
  fractionHint,
  limitLabel,
  normalizeAutomationInterval,
  normalizeAutomationOptions,
  normalizeNewsMode,
  normalizeSizing,
  riskLevelHelp,
  resolveStrategyChoice,
  riskFields,
  riskLabel,
  signalLabel,
  signalTone, selectionSummary, confirmationRequest, proposalDescription,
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
  news_mode_default: 'auto',
  ignore_news_default: false,
  risk_pct_by_level: { conservative: 0.005, balanced: 0.01, aggressive: 0.02 },
}

test('normalizeAutomationOptions splits built-in modes from combined strategies', () => {
  const options = normalizeAutomationOptions(optionsPayload)
  assert.equal(options.loaded, true)
  assert.deepEqual(options.combined.map(s => s.name), ['RSI+EMA+VWAP', 'MACD+RSI'])
  assert.equal(options.combined[0].id, 'combined:RSI+EMA+VWAP')
  assert.equal(options.combined[0].kind, 'combined')
  assert.match(options.combined[1].description, /macd, rsi.*All components must agree/)
  assert.equal(options.combined[1].label, 'MACD+RSI')
  const withSignal = normalizeAutomationOptions({
    strategies: [{ name: 'rsi_reversion', label: 'RSI mean reversion', description: 'Short RSI pullback.', kind: 'signal' }],
  })
  assert.equal(withSignal.combined[0].kind, 'signal')
  assert.equal(options.modeHelp.sma, 'Server SMA help.')
  assert.equal(options.modeHelp.openai, 'Server AI help.')
  assert.deepEqual(Object.keys(options.riskDefaults).sort(),
    ['max_quote_age_ms', 'option_max_spread_pct', 'option_min_open_interest', 'require_spot_sync', 'risk_pct', 'stop_pct', 'take_profit_pct', 'zero_dte_stop_pct'])
  assert.equal(options.newsAvailable, true)
  assert.equal(options.newsModeDefault, 'auto')
  assert.equal(options.ignoreNewsDefault, false)
  assert.equal(options.riskPctByLevel.aggressive, 0.02)
})

test('normalizeAutomationOptions falls back safely when the endpoint is missing', () => {
  const options = normalizeAutomationOptions(null)
  assert.equal(options.loaded, false)
  assert.deepEqual(options.combined, [])
  assert.deepEqual(options.riskDefaults, {})
  assert.equal(options.newsAvailable, false)
  assert.equal(options.newsModeDefault, 'auto')
  assert.equal(options.ignoreNewsDefault, false)
  assert.deepEqual(options.riskPctByLevel, { conservative: 0.005, balanced: 0.01, aggressive: 0.015 })
  assert.equal(normalizeAutomationOptions({ ignore_news_default: true }).newsModeDefault, 'off')
  assert.equal(normalizeAutomationOptions({ news_mode_default: 'off' }).ignoreNewsDefault, true)
  assert.equal(normalizeAutomationOptions({ risk_pct_by_level: { balanced: 7 } }).riskPctByLevel.balanced, 0.01)
})

test('normalizeNewsMode maps the legacy ignore flag', () => {
  assert.equal(normalizeNewsMode('off'), 'off')
  assert.equal(normalizeNewsMode(undefined, true), 'off')
  assert.equal(normalizeNewsMode(undefined, false), 'auto')
  assert.equal(normalizeNewsMode('sometimes'), 'auto')
})

test('riskLevelHelp describes risk-based sizing without fixed or tripled counts', () => {
  for (const level of ['conservative', 'balanced', 'aggressive']) {
    for (const options of [false, true]) {
      const help = riskLevelHelp(level, { options })
      assert.doesNotMatch(help, /triple|configured (buy|sell|order|contract)|one share|one contract/i)
      assert.match(help, /portfolio equity/)
    }
  }
  assert.match(riskLevelHelp('conservative'), /0\.5% of portfolio equity/)
  assert.match(riskLevelHelp('aggressive', { riskPctByLevel: { aggressive: 0.02 } }), /2% of portfolio equity/)
  assert.match(riskLevelHelp('balanced', { options: true }), /× 100/)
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

test('buildStartPayload defaults news to auto and maps the legacy flag', () => {
  const base = { symbols: ['SPY'], mode: 'sma', short: 2, long: 3 }
  assert.deepEqual(buildStartPayload(base), { ...base, news_mode: 'auto', supervisor: false })
  assert.deepEqual(
    buildStartPayload(base, { strategy: 'RSI+ADX', newsMode: 'off', supervisor: true, riskOverrides: { risk_pct: 0.02 } }),
    { ...base, news_mode: 'off', supervisor: true, strategy: 'RSI+ADX', risk_overrides: { risk_pct: 0.02 } },
  )
  assert.equal(buildStartPayload(base, { ignoreNews: true }).news_mode, 'off')
  assert.equal('ignore_news' in buildStartPayload(base), false)
})

test('normalizeSizing exposes quantity, dollars at risk and stop distance', () => {
  const sizing = normalizeSizing({ quantity: 6, risk_quantity: 6, dollars_at_risk: '9.06', stop_distance: 1.5,
    equity: '1000', risk_pct: 0.01, multiplier: 1, limited_by: 'notional', max_loss: '9.06' })
  assert.equal(sizing.quantity, 6)
  assert.equal(sizing.dollarsAtRisk, 9.06)
  assert.equal(sizing.stopDistance, 1.5)
  assert.equal(sizing.equity, 1000)
  assert.equal(limitLabel(sizing.limitedBy), 'max position size')
  assert.equal(normalizeSizing({ risk_quantity: 2 }).quantity, 2)
  assert.equal(normalizeSizing({}), null)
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
      news: { mode: 'auto', used: true, status: 'judged', reason: 'Earnings or results (intraday): Beat', horizon: 'intraday' },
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
  assert.equal(spy.sizing.riskQuantity, 3)
  assert.equal(spy.sizing.quantity, 3)
  assert.equal(spy.sizing.maxLoss, 42.5)
  assert.equal(insights.newsMode, 'off')
  assert.deepEqual(insights.newsUsed, ['SPY'])
  assert.equal(spy.news.used, true)
  assert.match(spy.news.reason, /Earnings/)
  assert.equal(qqq.news, null)
  assert.equal(spy.gates.ok, false)
  assert.deepEqual(spy.gates.reasons, [{ code: 'spread_wide', message: 'Spread 12% exceeds 10%.' }, { code: '', message: 'stale quote' }])
  assert.equal(spy.positions.length, 1)
  assert.deepEqual(spy.positions[0].exitPlan, { stopLoss: 1.3, takeProfit: 3, trailDistance: 0.4, timeCutoff: '15:30', zeroDte: true })
  assert.equal(spy.flattenAt, '2026-12-15T15:30:00-05:00')
  assert.equal(qqq.signal, null)
  assert.deepEqual(qqq.positions, [])
})

test('collectRunInsights passes the held-position news line through', () => {
  const reason = 'Material good news on a held position: the stop is unchanged.'
  const { rows } = collectRunInsights({ symbols: [
    { symbol: 'SPY', held_news: { symbol: 'SPY', material: true, reason, checked_at: '2026-12-15T16:00:00+00:00' } },
    { symbol: 'QQQ', held_news: null },
    { symbol: 'IWM', held_news: { reason: 7 } },
  ] })
  assert.deepEqual(rows.map(r => r.heldNews), [reason, '', ''])
})

test('collectRunInsights tolerates the pre-Wave-2 state shape', () => {
  const insights = collectRunInsights({ run: { id: 'r', strategy: 'sma-2-3', symbols: ['SPY'] }, account: {}, jobs: [] })
  assert.equal(insights.hasEngineDetail, false)
  assert.equal(insights.ignoreNews, null)
  assert.equal(insights.newsMode, null)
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

test('interval and chart_image helpers enforce multi-timeframe choices and OpenAI opt-in', () => {
  assert.deepEqual(AUTOMATION_INTERVALS.map(i => i.value), ['1m', '5m', '15m', '1h'])
  assert.equal(normalizeAutomationInterval('5m'), '5m')
  assert.equal(normalizeAutomationInterval('15M'), '15m')
  assert.equal(normalizeAutomationInterval('1h'), '1h')
  assert.equal(normalizeAutomationInterval('2h'), '1m')

  const opts = normalizeAutomationOptions(null)
  assert.deepEqual(opts.intervals, ['1m', '5m', '15m', '1h'])
  assert.equal(opts.chartImageDefault, false)

  const smaPayload = buildStartPayload({ symbols: ['SPY'], mode: 'sma', short: 2, long: 3 }, { interval: '15m', chartImage: true })
  assert.equal(smaPayload.interval, '15m')
  assert.equal(smaPayload.chart_image, false)

  const aiDefault = buildStartPayload({ symbols: ['SPY'], mode: 'openai', short: 2, long: 3 }, { interval: '1h', chartImage: false })
  assert.equal(aiDefault.interval, '1h')
  assert.equal(aiDefault.chart_image, false)

  const aiOptIn = buildStartPayload({ symbols: ['SPY'], mode: 'openai', short: 2, long: 3 }, { interval: '5m', chartImage: true })
  assert.equal(aiOptIn.interval, '5m')
  assert.equal(aiOptIn.chart_image, true)

  const insights = collectRunInsights({ run: { id: 'r1', interval: '15m', chart_image: true, symbols: ['SPY'] } })
  assert.equal(insights.interval, '15m')
  assert.equal(insights.chartImage, true)
})

test('buildStartPayload supports recommendation params and omits a mismatched exit_profile', () => {
  const base = { symbols: ['SPY'], mode: 'sma', short: 5, long: 20 }
  const passed = buildStartPayload(base, {
    horizon: 'swing',
    interval: '1d',
    gateAcknowledged: false,
    exitProfile: { horizon: 'swing', stop_atr: 2, target_atr: 4 },
    params: { short: 5, long: 20 },
  })
  assert.equal(passed.horizon, 'swing')
  assert.equal(passed.interval, '1d')
  assert.equal(passed.gate_acknowledged, false)
  assert.deepEqual(passed.exit_profile, { horizon: 'swing', stop_atr: 2, target_atr: 4 })
  assert.deepEqual(passed.params, { short: 5, long: 20 })

  // Stale exit_profile from another horizon must never be sent (would cause HTTP 422).
  const mismatched = buildStartPayload(base, {
    horizon: 'scalp',
    interval: '1m',
    exitProfile: { horizon: 'swing', stop_atr: 2, target_atr: 4 },
  })
  assert.equal(mismatched.horizon, 'scalp')
  assert.equal('exit_profile' in mismatched, false)

  const acknowledged = buildStartPayload(base, { horizon: 'scalp', gateAcknowledged: true })
  assert.equal(acknowledged.horizon, 'scalp')
  assert.equal(acknowledged.gate_acknowledged, true)
  assert.equal('exit_profile' in acknowledged, false)
})

test('formatSignalParams produces a readable run summary for flat and sweep-shaped params', () => {
  assert.equal(formatSignalParams('rsi', { period: 7, bullish: 60, bearish: 40 }),
    'RSI period 7, bullish 60, bearish 40')
  assert.equal(formatSignalParams('ema_cross', { ema_cross: { short: 20, long: 50 } }),
    'EMA short 20, long 50')
  assert.equal(formatSignalParams('rsi_reversion',
    { rsi_reversion: { period: 2, oversold: 10, overbought: 90, trend_sma: 200 } }),
  'RSI reversion period 2, oversold 10, overbought 90, trend sma 200')
  assert.equal(formatSignalParams('macd', { fast: 8, slow: 21, signal: 5 }), 'MACD fast 8, slow 21, signal 5')
  assert.equal(formatSignalParams('RSI+EMA+VWAP', {}), '')
  assert.equal(formatSignalParams('adx', null), '')
})


// ------------------------------------------------------------------ Prompt 78 E: AI-selected strategies

const selectionRaw = {
  symbol: 'aapl', status: 'active', source: 'ai', chosen_at: '2026-12-18T15:00:00Z', since: '2026-12-18T14:30:00Z',
  active: [{ strategy: 'ema', label: 'EMA crossover', params: { short: 8, long: 30 }, passed: true, fit: 0.8 }],
  proposal: null, check: { provider: 'deepseek', model: 'deepseek-chat' }, pick: { provider: 'openai', model: 'gpt-x' },
  shortlist: [{ strategy: 'ema' }, { strategy: 'macd' }],
  fallback: false, regime: 'trend', catalyst: 'clear', rationale: 'EMA fits the trend.',
  candidates: [
    { strategy: 'ema', label: 'EMA crossover', passed: true, fit: 0.8, reason: 'trend', scorecard: { passed: true, trades: 120, net_after_tax: 900.5, profit_factor: 2, max_drawdown_pct: 3, folds_positive: 3, folds_total: 4, failing_checks: [] } },
    { strategy: 'macd', label: 'MACD', passed: true, fit: 0.3 },
    { strategy: 'rsi', label: 'RSI', passed: false, fit: 0.9, scorecard: { passed: false, failing_checks: ['Profit factor'] } },
    { strategy: 'vwap', label: 'VWAP', passed: null },
    { strategy: 'orb', label: 'Opening range', passed: true, fit: 0.2 },
  ],
}

test('normalizeSelection reads active sets, providers, candidates and scorecards', () => {
  const s = normalizeSelection(selectionRaw)
  assert.equal(s.symbol, 'AAPL')
  assert.equal(s.active[0].strategy, 'ema')
  assert.equal(s.candidates[0].scorecard.netAfterTax, 900.5)
  assert.equal(selectionSourceLabel(s), 'AI pick')
  assert.equal(selectionProviderText(s), 'Check: DeepSeek deepseek-chat · Pick: OpenAI gpt-x')
  assert.equal(formatActiveSet(s.active), 'EMA short 8, long 30')
  assert.deepEqual(s.candidates.map(c => candidateBadge(c, s)), ['Active', 'Shortlisted', '', '', ''])
  assert.equal(normalizeSelection(null), null)
  const det = normalizeSelection({ ...selectionRaw, source: 'deterministic', check: { provider: 'none' }, pick: null })
  assert.equal(selectionSourceLabel(det), 'Deterministic fallback')
  assert.equal(selectionProviderText(det), 'Check: no AI reply')
  assert.equal(selectionProviderText(normalizeSelection({ ...selectionRaw, check: null, pick: null })), 'Python only (scorecard ranking)')
})

test('awaiting confirmation: watch-only, proposals and confirmations map', () => {
  const awaiting = normalizeSelection({ symbol: 'TSLA', status: 'awaiting_confirmation', source: 'deterministic',
    active: [{ strategy: 'ema' }], proposal: [{ strategy: 'rsi', label: 'RSI', passed: false, failing_checks: ['Profit factor'] }],
    candidates: [{ strategy: 'rsi', passed: false }] })
  assert.deepEqual(awaiting.active, [])                     // never treat an awaiting ticker as active
  assert.equal(selectionSourceLabel(awaiting), 'Awaiting confirmation')
  assert.equal(candidateBadge(awaiting.candidates[0], awaiting), 'Awaiting confirmation')
  const untested = normalizeSelection({ symbol: 'XYZ', status: 'awaiting_confirmation', proposal: [{ strategy: 'ema', passed: null, untested: true }],
    candidates: [{ strategy: 'ema', passed: null }, { strategy: 'rsi' }] })
  const pending = pendingConfirmations([normalizeSelection(selectionRaw), awaiting, untested])
  assert.deepEqual(pending.map(p => [p.symbol, p.strategy, p.untested]), [['TSLA', 'rsi', false], ['XYZ', 'ema', true]])
  assert.deepEqual(confirmedMap(pending), { TSLA: 'rsi', XYZ: 'ema' })
  assert.deepEqual(confirmedMap({ bad$: 'x', msft: 'macd', SPY: '' }), { MSFT: 'macd' })
  assert.deepEqual(untestedSymbols([normalizeSelection(selectionRaw), awaiting, untested]), ['XYZ'])
})

test('buildStartPayload for auto selection never sends a strategy, params, mode or chart image', () => {
  const base = { symbol: 'SPY', symbols: ['SPY', 'TSLA'], mode: 'openai', book: 'b1' }
  const payload = buildStartPayload(base, { selection: 'auto', aiReview: false, supervisor: true, strategy: 'rsi',
    params: { rsi: { period: 7 } }, chartImage: true, gateAcknowledged: true, horizon: 'scalp', interval: '5m',
    confirmed: [{ symbol: 'tsla', strategy: 'rsi' }] })
  assert.equal(payload.selection, 'auto')
  assert.equal(payload.ai_review, false)
  assert.equal(payload.supervisor, false)                    // the supervisor needs AI trade review
  for (const key of ['mode', 'strategy', 'params', 'chart_image', 'gate_acknowledged']) assert.equal(key in payload, false, key)
  assert.deepEqual(payload.confirmed, { TSLA: 'rsi' })
  assert.equal(payload.horizon, 'scalp')
  const reviewed = buildStartPayload({ symbols: ['SPY'] }, { selection: 'auto', supervisor: true })
  assert.equal(reviewed.ai_review, true)
  assert.equal(reviewed.supervisor, true)
  assert.equal('confirmed' in reviewed, false)
})

test('buildStartPayload marks scalp, intraday, options and mixed starts as legacy mode', () => {
  const base = { symbols: ['SPY'] }
  const legacy = (extra, options) => buildStartPayload({ ...base, ...extra }, options).legacy_mode
  for (const horizon of ['scalp', 'intraday']) {
    assert.equal(legacy({}, { horizon }), true, horizon)
    assert.equal(legacy({}, { selection: 'auto', horizonMode: 'pinned', horizon }), true, horizon)
  }
  assert.equal(legacy({ options: true }, { selection: 'auto', horizonMode: 'auto' }), true)
  assert.equal(legacy({ mixed: true }, { horizon: 'swing' }), true)
  assert.equal(legacy({}, { legacyMode: true }), true)

  // Not marked: the key is left out altogether.
  for (const [extra, options] of [
    [{ options: false, mixed: false }, { selection: 'auto', horizonMode: 'auto' }],
    [{}, { selection: 'auto', horizonMode: 'auto', horizon: 'scalp' }],
    [{}, { horizon: 'swing' }],
    [{}, undefined],
    [{ options: true }, { legacyMode: false }],
    [{}, { horizon: 'intraday', legacyMode: false }],
    [{ legacy_mode: true }, { legacyMode: false }],
  ]) assert.equal('legacy_mode' in buildStartPayload({ ...base, ...extra }, options), false, JSON.stringify([extra, options]))
})

test('selection payload and AI call estimate', () => {
  const payload = normalizeSelectionPayload({ ai: true, items: [selectionRaw, null],
    calls_per_hour: { per_ticker: 3, total: 6, recheck_minutes: 30, review_calls_per_signal: 2 } })
  assert.equal(payload.items.length, 1)
  assert.equal(payload.ai, true)
  assert.equal(aiCallsText(payload.callsPerHour, { tickers: 2, aiReview: true }),
    'Strategy selection: at most 6 AI calls per hour (3 per ticker: a check every 30 min plus at most one pick). AI trade review adds 2 calls per Python signal.')
  assert.match(aiCallsText(null, { tickers: 1, aiReview: false }), /at most 3 AI calls per hour.*AI trade review is off\./)
  assert.deepEqual(normalizeSelectionPayload(null).items, [])
})

test('Recommendations toggles pass a set name, not an auto-unwrapped ref, from the template', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('./components/Recommendations.vue', import.meta.url), 'utf8')
  const template = src.slice(src.indexOf('<template>'))
  assert.match(template, /@click="toggle\('candidates', s\.symbol\)"/)
  assert.match(template, /@click="toggle\('cards', item\.id\)"/)
  assert.doesNotMatch(template, /toggle\((openCandidates|expandedCards)\b/)
})

test('high-risk intraday options normalization and buildStartPayload', () => {
  const fallback = normalizeAutomationOptions(null).highRiskIntraday
  assert.equal(fallback.strategy, HIGH_RISK_INTRADAY_STRATEGY)
  assert.equal(fallback.defaultTier, 'very_high')
  assert.equal(fallback.defaultInterval, '15m')
  assert.equal(fallback.tiers.length, 3)
  assert.equal(fallback.strategies.length, 5)

  const scalpPayload = buildStartPayload(
    { symbol: 'NVDA', symbols: ['NVDA', 'TSLA'], book: 'b1', options: true, mixed: false },
    {
      highRiskIntraday: { tier: 'max_risk', strategies: ['open_dip_reclaim', 'gap_and_go'], interval: '5m' },
      riskOverrides: { allow_0dte: 1 },
      requireEmpty: true,
    },
  )
  assert.equal(scalpPayload.automation_mode, 'legacy')
  assert.equal(scalpPayload.legacy_mode, true)
  assert.equal(scalpPayload.strategy, HIGH_RISK_INTRADAY_STRATEGY)
  assert.equal(scalpPayload.mode, 'sma')
  assert.equal(scalpPayload.ai_review, false)
  assert.equal(scalpPayload.supervisor, false)
  assert.equal(scalpPayload.horizon, 'scalp')
  assert.equal(scalpPayload.horizon_mode, 'pinned')
  assert.equal(scalpPayload.interval, '5m')
  assert.equal(scalpPayload.allow_overnight, false)
  assert.equal(scalpPayload.options, true)
  assert.equal(scalpPayload.mixed, false)
  assert.deepEqual(scalpPayload.params, { tier: 'max_risk', strategies: ['open_dip_reclaim', 'gap_and_go'] })
  assert.deepEqual(scalpPayload.risk_overrides, { allow_0dte: 1 })
  assert.equal(scalpPayload.require_empty, true)
  for (const key of ['selection', 'confirmed', 'exit_profile', 'chart_image']) {
    assert.equal(key in scalpPayload, false, key)
  }

  const intradayPayload = buildStartPayload(
    { symbol: 'SPY', symbols: ['SPY'], book: 'b1', options: false, mixed: false },
    { highRiskIntraday: { tier: 'high', strategies: ['squeeze_breakout'], interval: '15m', risk_pct: 0.04, daily_loss_limit: 0.10 } },
  )
  assert.equal(intradayPayload.horizon, 'intraday')
  assert.equal(intradayPayload.interval, '15m')
  assert.deepEqual(intradayPayload.params, {
    tier: 'high', strategies: ['squeeze_breakout'], risk_pct: 0.04, daily_loss_limit: 0.10,
  })

  // Explicit empty strategy array stays empty (never silently expanded to all 5)
  const emptyStrats = buildStartPayload(
    { symbol: 'SPY', symbols: ['SPY'], book: 'b1' },
    { highRiskIntraday: { tier: 'high', strategies: [], interval: '15m' } },
  )
  assert.deepEqual(emptyStrats.params.strategies, [])

  // Server override bounds clamp 0% and 0.5% to 1% (matching backend RISK_BOUNDS)
  const norm = normalizeAutomationOptions({
    risk_override_bounds: { max_position_pct: { min: 0.01, max: 1.0, kind: 'float' } },
  })
  assert.equal(clampRiskOverride('max_position_pct', 0, norm.riskOverrideBounds), 0.01)
  assert.equal(clampRiskOverride('max_position_pct', 0.005, norm.riskOverrideBounds), 0.01)
  assert.equal(clampRiskOverride('max_position_pct', 0.25, norm.riskOverrideBounds), 0.25)
  assert.equal(clampRiskOverride('max_position_pct', 1.5, norm.riskOverrideBounds), 1.0)
})

test('AutomationDesk defaults Legacy to classic engine and includes high-risk intraday controls', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('./components/AutomationDesk.vue', import.meta.url), 'utf8')
  assert.match(src, /const legacyEngine = ref\('classic'\)/)
  assert.match(src, /data-testid="legacy-engine-classic"/)
  assert.match(src, /data-testid="legacy-engine-high-risk"/)
  assert.match(src, /data-testid="high-risk-intraday-panel"/)
  assert.match(src, /delete next\.allow_0dte/)
  assert.match(src, /resetHighRiskDraft\(\)/)
  assert.match(src, /effectiveHighRiskMetrics/)
  assert.match(src, /resolvedHighRiskMaxPosOverride/)
  assert.match(src, /clampRiskOverride\('max_position_pct'/)
  assert.match(src, /riskValues\.value = \{ \.\.\.engineOptions\.value\.riskDefaults \}/)
  // PortfolioSwitcher on AutomationDesk must stay enabled while an automation is active so owners can switch books
  assert.doesNotMatch(src, /<fieldset[^>]*:disabled="[^"]*\bactive\b[^"]*"[^>]*>\s*<PortfolioSwitcher/, 'PortfolioSwitcher must not sit inside a fieldset disabled by active')
  assert.match(src, /<PortfolioSwitcher class="setup-portfolio"[^>]*:disabled="busy \|\| savingRisk"/)
  assert.match(src, /data-testid="hr-instrument">[\s\S]*?Options \(CALL \/ PUT\)[\s\S]*?Shares \+ options<\/option>/)
})

test('a proposal that passes the base bar only is never called a failure and shows why', () => {
  const reason = 'Run a refresh: this result was stored without the search or SPY comparison.'
  const weak = normalizeSelection({ symbol: 'SPY', status: 'awaiting_confirmation',
    proposal: [{ strategy: 'ema', label: 'EMA', passed: true, evidence: 'passes base bar only', failing_checks: [] }],
    candidates: [{ strategy: 'ema', passed: true, eligible: false, evidence: 'passes base bar only',
      scorecard: { passed: true, auto_eligible: false, evidence_reasons: [reason] } }] })
  const failed = normalizeSelection({ symbol: 'TSLA', status: 'awaiting_confirmation',
    proposal: [{ strategy: 'rsi', label: 'RSI', passed: false, failing_checks: ['Profit factor'] }],
    candidates: [{ strategy: 'rsi', passed: false }] })
  const untested = normalizeSelection({ symbol: 'XYZ', status: 'awaiting_confirmation', proposal: [{ strategy: 'ema', passed: null }] })
  const pending = pendingConfirmations([weak, failed, untested])
  assert.deepEqual(pending.map(p => p.verdict), ['Passes base bar only', 'Fail', 'Untested'])
  assert.deepEqual(pending.map(p => p.reasons), [[reason], ['Profit factor'], []])
  assert.equal(weak.candidates[0].eligible, false)
  assert.equal(failed.candidates[0].eligible, null)
})

test('the coverage dot is ready only when a scorecard passes the full bar', () => {
  const cov = extra => ({ horizons: ['swing'], total: 5, scored: true, ...extra })
  assert.equal(scorecardCoverageBadge(cov({ passing: 2, eligible: 1 })).cls, 'is-ready')
  const weak = scorecardCoverageBadge(cov({ passing: 2, eligible: 0 }))
  assert.equal(weak.cls, 'is-scored')
  assert.match(weak.title, /base bar only/)
  assert.equal(scorecardCoverageBadge(cov({ passing: 1 })).cls, 'is-ready')      // an older backend without the count
  assert.equal(scorecardCoverageBadge(cov({ passing: 0, eligible: 0 })).cls, 'is-scored')
  assert.equal(scorecardCoverageBadge({ horizons: [], passing: 0, total: 0, scored: false }).cls, 'is-unscored')
  assert.equal(scorecardCoverageBadge(null), null)
})

test('risk units read as percent, basis points and seconds', () => {
  assert.equal(formatPercentValue(0.07), '7.0%')
  assert.equal(formatBps(0.001), '10 bps')
  assert.equal(formatFraction(0.0025), '25 bps')
  assert.equal(formatFraction(0.01), '1.0%')
  assert.equal(formatFraction(0), '0.0%')
  assert.equal(formatSeconds(30000), '30s')
  assert.equal(formatSeconds(null), '—')
  assert.equal(formatRiskValue('max_quote_age_ms', 1500), '1.5s')
  assert.equal(formatRiskValue('stop_pct', 0.07), '7.0%')
  assert.equal(formatRiskValue('require_spot_sync', true), 'on')
  assert.equal(riskDisplayLabel('zero_dte_stop_pct', 0.5), '0DTE · Stop loss (%)')
  assert.equal(riskDisplayLabel('max_spread_pct', 0.1), 'Max spread (% of mid)')
  assert.equal(riskDisplayLabel('max_quote_age_ms', 5000), 'Max quote age (s)')
})

test('edited units convert back to the raw engine value', () => {
  for (const [key, raw, shown] of [['risk_pct', 0.0025, 0.25], ['stop_pct', 0.07, 7], ['max_quote_age_ms', 30000, 30], ['slippage', 0.02, 0.02]]) {
    assert.equal(toDisplayRisk(key, raw, raw), shown, key)
    assert.equal(fromDisplayRisk(key, String(shown), raw), key === 'slippage' ? String(shown) : raw, key)
  }
  assert.equal(fromDisplayRisk('stop_pct', '', 0.07), '')
})

test('open stop risk is entry to stop over equity, and says when it cannot know', () => {
  const stock = { symbol: 'SPY', instrument: 'stock', status: 'open', quantity: 10, entry_price: '100', active_stop: 95 }
  const option = { symbol: 'QQQ', code: 'QQQ270115C00500000', instrument: 'option', status: 'open', quantity: 1, entry_price: '4', active_stop: 2 }
  assert.deepEqual(openStopRisk([], 10000), { fraction: 0, unknown: 0 })
  assert.deepEqual(openStopRisk([stock, option], 10000, ['SPY', option.code]), { fraction: 0.025, unknown: 0 })
  assert.deepEqual(openStopRisk([stock, { ...stock, status: 'closed' }], 10000, ['SPY', 'AAPL']), { fraction: 0.005, unknown: 1 })
  assert.deepEqual(openStopRisk(undefined, 10000, ['AAPL']), { fraction: null, unknown: 1 })
  assert.equal(openStopRisk([{ ...stock, active_stop: 105 }], 10000).fraction, 0)
  assert.equal(openStopRisk([stock], 0).fraction, null)
})

test('a start without overnight holds asks for Legacy mode', () => {
  assert.equal(buildStartPayload({ symbols: ['SPY'] }, { allowOvernight: false }).legacy_mode, true)
  assert.equal('legacy_mode' in buildStartPayload({ symbols: ['SPY'] }, { allowOvernight: true }), false)
})

test('buildStartPayload builds clean Multi-Sleeve active payloads without legacy fields', () => {
  const payload = buildStartPayload(
    { symbol: 'SPY', symbols: ['SPY', 'QQQ'], book: 'live', options: true, mixed: true },
    {
      horizon: 'multi_sleeve', selection: 'auto', aiReview: true, supervisor: true,
      allowOvernight: false, legacyMode: true, multiDayOptionsSleeve: true,
      universe: { preset: 'multi_sleeve', included: [], excluded: [], focus: {} },
    },
  )
  assert.equal(payload.automation_mode, 'active')
  assert.equal(payload.horizon, 'multi_sleeve')
  assert.equal(payload.horizon_mode, 'pinned')
  assert.equal(payload.interval, '1d')
  assert.equal(payload.allow_overnight, true)
  assert.equal(payload.options, false)
  assert.equal(payload.mixed, false)
  assert.equal(payload.multi_day_options_sleeve, true)
  assert.equal('selection' in payload, false)
  assert.equal('legacy_mode' in payload, false)
  assert.equal(buildStartPayload({ symbols: ['SPY'] }, { horizon: 'multi_sleeve', requireEmpty: true }).require_empty, true)
})

test('selectionSummary counts trading, awaiting and watch-only tickers with sources, horizons and strategies', () => {
  const pick = (symbol, active, extra = {}) => ({ symbol, active, proposal: [], status: 'active', source: 'owner',
    horizon: 'swing', interval: '1d', since: '2026-12-29T18:01:00Z', ...extra })
  const summary = selectionSummary([
    pick('SPY', [{ strategy: 'ema_cross', label: 'EMA crossover' }]),
    pick('QQQ', [{ strategy: 'rsi', label: 'RSI' }], { source: 'ai', since: '2026-12-29T18:05:00Z' }),
    pick('IWM', [{ strategy: 'rsi_reversion', label: 'RSI reversion' }]),
    pick('XLE', [], { status: 'awaiting_confirmation', proposal: [{ strategy: 'sma_cross', label: 'SMA crossover' }] }),
    pick('XLV', [], { status: 'watch_only', horizon: 'intraday', interval: '15m' }),
  ])
  assert.deepEqual({ ...summary, sources: summary.sources, strategies: summary.strategies }, {
    tickers: 5, trading: 3, awaiting: 1, watching: 1,
    sources: [['Owner confirmed', 2], ['AI pick', 1]],
    horizons: [['Swing 1d', 4], ['Intraday 15m', 1]],
    strategies: [['EMA', 1], ['RSI', 1], ['RSI reversion', 1]],
    latest: '2026-12-29T18:05:00.000Z',
  })
  assert.equal(selectionSummary([]), null)
  // Last checked is the latest strategy check of any ticker, which also covers a replaced watch-only proposal.
  const later = selectionSummary([pick('XLE', [], { status: 'awaiting_confirmation', chosenAt: '2026-12-29T19:00:00Z',
    proposal: [{ strategy: 'rsi', label: 'RSI' }] })])
  assert.equal(later.latest, '2026-12-29T19:00:00.000Z')
})

test('a confirmation sends the server key of the reviewed proposal and describes how it trades', () => {
  const key = 'ab'.repeat(16)
  const [item] = pendingConfirmations([{ symbol: 'MSFT', status: 'awaiting_confirmation', horizon: 'scalp', interval: '1m',
    proposalKey: key, candidates: [],
    proposal: [{ strategy: 'rsi', label: 'RSI', untested: false, passed: false, params: { period: 7 }, failingChecks: [],
      entryRule: 'edge', scorecardExits: false, testedOn: '5m' }] }])
  assert.deepEqual(confirmationRequest(item), { symbol: 'MSFT', strategy: 'rsi', proposal_key: key })
  assert.match(proposalDescription(item), /^RSI .*7.* · Scalp · 1m bars · tested on 5m bars · crossover entries, the run's exits$/)
  assert.match(proposalDescription({ ...item, entryRule: 'state', scorecardExits: true, testedOn: '1m' }),
    / · 1m bars · state entries, scorecard exits unless the run sets its own$/)
  const raw = normalizeSelection({ symbol: 'MSFT', status: 'awaiting_confirmation', proposal_key: key,
    proposal: [{ strategy: 'rsi', entry_rule: 'state', exit_profile: { horizon: 'scalp' }, policy: { interval: '1m' } }] })
  assert.equal(raw.proposalKey, key)
  assert.deepEqual([raw.proposal[0].entryRule, raw.proposal[0].scorecardExits, raw.proposal[0].testedOn], ['state', true, '1m'])
  assert.equal(normalizeSelection({ symbol: 'MSFT', proposal_key: 'not a key' }).proposalKey, '')
  const done = normalizeSelection({ symbol: 'MSFT', status: 'active', source: 'owner',
    active: [{ strategy: 'rsi', confirmed: true, proposal_key: key }] })
  assert.equal(done.active[0].receiptKey, key)
})
