import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  CHECK_ORDER,
  DEFAULT_HORIZON,
  DEFAULT_PASS_BAR,
  DEFAULT_TAX_RATE,
  HORIZONS,
  HORIZON_LIST,
  applyRecommendationToSelection,
  buildComparisonRows,
  buildRecommendationsUrl,
  buildStrategyGatePayload,
  evaluateStartGate,
  extractComparisonSymbols,
  fetchRecommendations,
  fetchStrategyGate,
  findMatchingRecommendation,
  formatCheckScalar,
  formatExitProfile,
  formatFolds,
  formatMoney,
  formatParams,
  formatPercent,
  formatProfitFactor,
  formatR,
  formatRatePercent,
  formatSignedMoney,
  getHorizon,
  isStrategyGateDefault,
  normalizeCheck,
  normalizeHorizon,
  normalizeRecommendationsPayload,
  normalizeScorecard,
  scorecardVerdict,
  formatEvidenceScope,
  normalizeStrategyGate,
  pollRecommendationJob,
  saveStrategyGate,
  summarizeChecks,
  triggerRecommendationsRefresh,
  unavailableRecommendations,
  validateStrategyGate,
} from './horizons.js'

const PASSING_SCORECARD = {
  symbol: 'SPY',
  horizon: 'intraday',
  strategy: 'RSI+EMA+VWAP',
  params: { rsi_period: 14, ema_fast: 9 },
  exit_profile: { name: 'atr_2_4', stop_atr: 2, target_atr: 4, flatten_eod: true },
  interval: '15m',
  passed: true,
  checks: [
    { name: 'walk_forward_folds', label: 'Walk-forward folds', value: 0.75, threshold: 0.5, ok: true },
    { name: 'net_positive_after_tax', label: 'Net P&L after tax > 0', value: 1420.5, threshold: 0, ok: true },
    { name: 'profit_factor', label: 'Profit factor', value: 1.62, threshold: 1.3, ok: true },
    { name: 'max_drawdown', label: 'Max drawdown', value: 6.4, threshold: 10, ok: true },
    { name: 'min_trades', label: 'Minimum trades', value: 128, threshold: 100, ok: true },
  ],
  metrics: {
    net_pnl: 2185.38,
    net_pnl_after_tax: 1420.5,
    tax: 764.88,
    return_pct: 14.21,
    profit_factor: 1.62,
    max_drawdown_pct: 6.4,
    trades: 128,
    win_rate: 56.25,
    expectancy_r: 0.34,
    sharpe: 1.85,
    sortino: 2.4,
    cost_drag_pct: 8.1,
    folds_total: 4,
    folds_positive: 3,
    trials: 18,
  },
  gate: { ...DEFAULT_PASS_BAR },
  tax_rate: 0.35,
  period: { start: '2025-01-01', end: '2026-12-01' },
  notes: ['Evaluated with 35% flat tax on positive period net gain.'],
}

const FAILING_SCORECARD = {
  symbol: 'SPY',
  horizon: 'intraday',
  strategy: 'sma',
  params: { short: 5, long: 20 },
  exit_profile: { stop_pct: 0.02, take_profit_pct: 0.04 },
  interval: '15m',
  passed: false,
  checks: [
    { name: 'net_positive_after_tax', label: 'Net P&L after tax > 0', value: -180.25, threshold: 0, ok: false },
    { name: 'profit_factor', label: 'Profit factor', value: 0.94, threshold: 1.3, ok: false },
    { name: 'max_drawdown', label: 'Max drawdown', value: 12.8, threshold: 10, ok: false },
    { name: 'min_trades', label: 'Minimum trades', value: 42, threshold: 100, ok: false },
    { name: 'walk_forward_folds', label: 'Walk-forward folds', value: 0.25, threshold: 0.5, ok: false },
  ],
  metrics: {
    net_pnl: -180.25,
    net_pnl_after_tax: -180.25,
    tax: 0,
    return_pct: -1.8,
    profit_factor: 0.94,
    max_drawdown_pct: 12.8,
    trades: 42,
    win_rate: 40.5,
    expectancy_r: -0.12,
    sharpe: -0.4,
    sortino: -0.5,
    cost_drag_pct: 19.5,
    folds_total: 4,
    folds_positive: 1,
    trials: 12,
  },
  gate: { ...DEFAULT_PASS_BAR },
  tax_rate: 0.35,
  period: { start: '2025-01-01', end: '2026-12-01' },
  notes: ['No tax credit applied when period net is negative.'],
}

const RECOMMENDATIONS_FIXTURE = {
  horizon: 'intraday',
  generated_at: '2026-12-16T15:00:00Z',
  stale: false,
  pass_bar: { ...DEFAULT_PASS_BAR },
  tax_rate: 0.35,
  none_pass: false,
  items: [
    {
      symbol: 'SPY',
      horizon: 'intraday',
      strategy: 'RSI+EMA+VWAP',
      params: PASSING_SCORECARD.params,
      exit_profile: PASSING_SCORECARD.exit_profile,
      interval: '15m',
      scorecard: PASSING_SCORECARD,
    },
  ],
  failing: [
    {
      symbol: 'SPY',
      horizon: 'intraday',
      strategy: 'sma',
      params: FAILING_SCORECARD.params,
      exit_profile: FAILING_SCORECARD.exit_profile,
      interval: '15m',
      scorecard: FAILING_SCORECARD,
    },
  ],
}

function mockJsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() { return body },
  }
}

test('horizon metadata covers scalp, intraday and swing with safe normalization', () => {
  assert.deepEqual(HORIZON_LIST.map(h => h.id), ['scalp', 'intraday', 'swing'])
  assert.equal(HORIZONS.scalp.intervalText, '1m / 5m bars')
  assert.equal(HORIZONS.intraday.intervalText, '15m / 1h bars')
  assert.equal(HORIZONS.swing.intervalText, '1d bars')
  assert.equal(normalizeHorizon('SWING'), 'swing')
  assert.equal(normalizeHorizon('invalid'), DEFAULT_HORIZON)
  assert.equal(getHorizon('scalp').defaultInterval, '1m')
  assert.equal(getHorizon('swing').defaultInterval, '1d')
})

test('scorecard formatting helpers format money, percent, profit factor, R, folds and exits', () => {
  assert.equal(formatMoney(1234.5), '$1,234.50')
  assert.equal(formatMoney(-42.1), '−$42.10')
  assert.equal(formatMoney(null), '—')
  assert.equal(formatSignedMoney(50), '+$50.00')
  assert.equal(formatSignedMoney(-50), '−$50.00')
  assert.equal(formatSignedMoney(0), '$0.00')
  assert.equal(formatPercent(6.425), '6.43%')
  assert.equal(formatPercent(undefined), '—')
  assert.equal(formatRatePercent(0.35), '35%')
  assert.equal(formatRatePercent(0.5), '50%')
  assert.equal(formatProfitFactor(1.624), '1.62')
  assert.equal(formatProfitFactor(Infinity), '∞')
  assert.equal(formatProfitFactor(null), '—')
  assert.equal(formatR(0.34), '+0.34 R')
  assert.equal(formatR(-0.12), '−0.12 R')
  assert.equal(formatR(null), '—')
  assert.equal(formatFolds(3, 4), '3 / 4')
  assert.equal(formatFolds(0, 0), '—')
  assert.equal(formatParams({ short: 5, long: 20, empty: '' }), 'short=5, long=20')
  assert.match(formatExitProfile({ stop_atr: 2, target_atr: 4, breakeven_after_r: 1.5, flatten: 'session_close', signal_reversal: true }),
    /stop 2× ATR · target 4× ATR · BE @ 1\.5R · flat at close · signal reversal/)
  // Z23: the long-term stop is a volatility-based percentage, not an ATR stop, and scale-outs are kept.
  const longTerm = formatExitProfile({ kind: 'long_term', stop_atr: 3, stop_pct: 29.4, volatility_pct: 23.5, stop_floor_pct: 20, stop_ceiling_pct: 45, target: null })
  assert.match(longTerm, /stop 29\.4% from entry/)
  assert.match(longTerm, /23\.5% yearly volatility/)
  assert.match(longTerm, /no fixed target/)
  assert.doesNotMatch(longTerm, /ATR|2,940/)
  assert.match(formatExitProfile({ stop_atr: 2.5, trail_atr: 3, scale_out: [[2, 0.5]] }), /sell half @ 2R/)
  assert.match(formatExitProfile({ kind: 'option_premium', stop_pct: 0.5, take_profit_pct: 1, trail_pct: null, zero_dte: false, leaps: true, roll_dte: 120 }),
    /stop 50% · target 100% · roll by 120 DTE/)
  assert.equal(formatCheckScalar('net_positive_after_tax', 120), '+$120.00')
  assert.equal(formatCheckScalar('walk_forward_folds', 0.75), '75%')
})

test('normalizeScorecard orders checks, summarizes pass/fail and tolerates missing fields', () => {
  const card = normalizeScorecard(PASSING_SCORECARD)
  assert.equal(card.passed, true)
  assert.deepEqual(card.checks.map(c => c.name), [...CHECK_ORDER])
  assert.equal(card.checkSummary.allPassed, true)
  assert.equal(card.checkSummary.headline, 'All 5 checks passed')
  assert.equal(card.metrics.trials, 18)
  assert.equal(card.taxRate, 0.35)

  const partial = normalizeScorecard({ strategy: 'ema' })
  assert.equal(partial.strategy, 'ema')
  assert.equal(partial.passed, false)
  assert.equal(partial.checks.length, 0)
  assert.equal(partial.metrics.net_pnl_after_tax, null)
  assert.equal(partial.taxRate, DEFAULT_TAX_RATE)
  assert.equal(normalizeCheck(null), null)
  assert.equal(summarizeChecks([]).headline, 'No validation checks reported')
})

test('normalizeRecommendationsPayload enforces passing-only primary items and demotes failing items', () => {
  const payload = normalizeRecommendationsPayload({
    ...RECOMMENDATIONS_FIXTURE,
    items: [
      RECOMMENDATIONS_FIXTURE.items[0],
      { ...RECOMMENDATIONS_FIXTURE.failing[0], scorecard: FAILING_SCORECARD },
    ],
    failing: [],
  })
  assert.equal(payload.available, true)
  assert.equal(payload.nonePass, false)
  assert.equal(payload.items.length, 1)
  assert.equal(payload.items[0].strategy, 'RSI+EMA+VWAP')
  assert.equal(payload.failing.length, 1)
  assert.equal(payload.failing[0].strategy, 'sma')

  const nonePassPayload = normalizeRecommendationsPayload({
    horizon: 'scalp',
    none_pass: true,
    items: [],
    failing: RECOMMENDATIONS_FIXTURE.failing,
    stale: true,
  })
  assert.equal(nonePassPayload.nonePass, true)
  assert.equal(nonePassPayload.stale, true)
  assert.equal(nonePassPayload.items.length, 0)
  assert.equal(nonePassPayload.failing.length, 1)
})

test('fetchRecommendations degrades calmly on 404 and network errors', async () => {
  assert.equal(buildRecommendationsUrl('scalp', 'spy'), '/api/recommendations?horizon=scalp&symbol=SPY')
  const notFound = await fetchRecommendations({ horizon: 'scalp', symbol: 'SPY' }, async () => mockJsonResponse(404, { detail: 'Not found' }))
  assert.equal(notFound.available, false)
  assert.match(notFound.unavailableReason, /Recommendations are not available yet/)

  const netErr = await fetchRecommendations({ horizon: 'swing' }, async () => { throw new Error('ECONNREFUSED') })
  assert.equal(netErr.available, false)
  assert.equal(netErr.horizon, 'swing')

  const ok = await fetchRecommendations({ horizon: 'intraday', symbol: 'SPY' }, async () => mockJsonResponse(200, RECOMMENDATIONS_FIXTURE))
  assert.equal(ok.available, true)
  assert.equal(ok.items.length, 1)
})

test('triggerRecommendationsRefresh and pollRecommendationJob handle 202 jobs, polling and failures', async () => {
  const unavail = await triggerRecommendationsRefresh({ horizon: 'intraday' }, async () => mockJsonResponse(404, {}))
  assert.equal(unavail.ok, false)
  assert.equal(unavail.unavailable, true)

  let sentBody
  const started = await triggerRecommendationsRefresh({ horizon: 'intraday', symbol: 'SPY' }, async (_url, opts) => {
    sentBody = JSON.parse(opts.body)
    return mockJsonResponse(202, { job_id: 'job-42' })
  })
  assert.deepEqual(sentBody, { horizon: 'intraday', symbol: 'SPY' })
  assert.equal(started.ok, true)
  assert.equal(started.jobId, 'job-42')

  const states = [{ status: 'running' }, { status: 'done', result: { count: 3 } }]
  let polls = 0
  const finished = await pollRecommendationJob('job-42', async () => {
    polls++
    return mockJsonResponse(200, states.shift())
  }, { wait: async () => {} })
  assert.equal(polls, 2)
  assert.equal(finished.status, 'done')

  await assert.rejects(
    pollRecommendationJob('job-err', async () => mockJsonResponse(200, { status: 'failed', error: 'No bars' }), { wait: async () => {} }),
    /No bars/,
  )
})

test('strategy gate normalization, validation, defaults check and HTTP save/load', async () => {
  const gate = normalizeStrategyGate({
    pass_bar: { min_profit_factor: 1.5, max_drawdown_pct: 8, min_trades: 120, min_positive_fold_fraction: 0.6 },
    tax_rate: 0.3,
    defaults: { pass_bar: DEFAULT_PASS_BAR, tax_rate: DEFAULT_TAX_RATE },
  })
  assert.equal(gate.available, true)
  assert.equal(gate.values.min_profit_factor, 1.5)
  assert.equal(gate.values.tax_rate, 0.3)
  assert.equal(isStrategyGateDefault(gate.values, gate.defaults), false)
  assert.equal(isStrategyGateDefault(gate.defaults, gate.defaults), true)

  const bad = validateStrategyGate({
    min_profit_factor: 0.9,
    max_drawdown_pct: 60,
    min_trades: 5,
    min_positive_fold_fraction: 0.99,
    tax_rate: 0.85,
  })
  assert.equal(bad.valid, false)
  assert.deepEqual(Object.keys(bad.errors).sort(), [
    'max_drawdown_pct',
    'min_positive_fold_fraction',
    'min_profit_factor',
    'min_trades',
    'tax_rate',
  ])

  const payload = buildStrategyGatePayload({ ...DEFAULT_PASS_BAR, tax_rate: 0.35 })
  assert.deepEqual(payload, { pass_bar: DEFAULT_PASS_BAR, tax_rate: 0.35 })

  const missingGate = await fetchStrategyGate(async () => mockJsonResponse(404, {}))
  assert.equal(missingGate.available, false)

  let putBody
  const saved = await saveStrategyGate({ ...DEFAULT_PASS_BAR, min_profit_factor: 1.6, tax_rate: 0.32 }, async (_url, opts) => {
    assert.equal(opts.method, 'PUT')
    putBody = JSON.parse(opts.body)
    return mockJsonResponse(200, { ...putBody, defaults: { pass_bar: DEFAULT_PASS_BAR, tax_rate: DEFAULT_TAX_RATE } })
  })
  assert.equal(saved.ok, true)
  assert.equal(putBody.pass_bar.min_profit_factor, 1.6)
  assert.equal(putBody.tax_rate, 0.32)
})

test('applyRecommendationToSelection fills strategy, params, interval, exit profile and risk updates', () => {
  const norm = normalizeRecommendationsPayload(RECOMMENDATIONS_FIXTURE)
  const appliedCombined = applyRecommendationToSelection(norm.items[0], { flatten_eod: false, stop_pct: 0.05 })
  assert.equal(appliedCombined.choice, 'combined:RSI+EMA+VWAP')
  assert.equal(appliedCombined.combined, 'RSI+EMA+VWAP')
  assert.equal(appliedCombined.interval, '15m')
  assert.deepEqual(appliedCombined.exitProfile, PASSING_SCORECARD.exit_profile)
  assert.deepEqual(appliedCombined.riskUpdates, { flatten_eod: true })

  const appliedBuiltin = applyRecommendationToSelection(norm.failing[0], { stop_pct: 0.05, take_profit_pct: 0.1 })
  assert.equal(appliedBuiltin.choice, 'sma')
  assert.equal(appliedBuiltin.mode, 'sma')
  assert.equal(appliedBuiltin.combined, '')
  assert.equal(appliedBuiltin.short, 5)
  assert.equal(appliedBuiltin.long, 20)
  assert.deepEqual(appliedBuiltin.riskUpdates, { stop_pct: 0.02, take_profit_pct: 0.04 })
})

test('evaluateStartGate enforces loud red banner and confirm checkbox on failing or missing scorecards, while degrading calmly when unavailable', () => {
  const norm = normalizeRecommendationsPayload(RECOMMENDATIONS_FIXTURE)

  // 1. Unavailable backend -> calm degradation, Start stays enabled, no red banner
  const unavail = evaluateStartGate({
    recommendations: unavailableRecommendations('intraday'),
    mode: 'sma',
    symbol: 'SPY',
    horizon: 'intraday',
  })
  assert.equal(unavail.status, 'unavailable')
  assert.equal(unavail.showFailingBanner, false)
  assert.equal(unavail.canStart, true)
  assert.equal(unavail.gateAcknowledgedForPayload, false)

  // 2. Passing strategy selected -> Start enabled directly, gate_acknowledged = false
  const passing = evaluateStartGate({
    recommendations: norm,
    selectedItem: norm.items[0],
    mode: 'sma',
    combined: 'RSI+EMA+VWAP',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(passing.status, 'passed')
  assert.equal(passing.showFailingBanner, false)
  assert.equal(passing.canStart, true)
  assert.equal(passing.gateAcknowledgedForPayload, false)

  // 3. Failing strategy selected without confirm -> red banner + failing checks + Start blocked
  const failingBlocked = evaluateStartGate({
    recommendations: norm,
    selectedItem: norm.failing[0],
    mode: 'sma',
    combined: '',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(failingBlocked.status, 'failed')
  assert.equal(failingBlocked.showFailingBanner, true)
  assert.equal(failingBlocked.bannerTitle, 'This strategy did not pass the validation bar')
  assert.equal(failingBlocked.failingChecks.length, 5)
  assert.equal(failingBlocked.canStart, false)
  assert.equal(failingBlocked.gateAcknowledgedForPayload, false)

  // 4. Failing strategy confirmed -> Start allowed, gate_acknowledged = true
  const failingConfirmed = evaluateStartGate({
    recommendations: norm,
    selectedItem: norm.failing[0],
    mode: 'sma',
    combined: '',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
    acknowledged: true,
  })
  assert.equal(failingConfirmed.status, 'failed')
  assert.equal(failingConfirmed.showFailingBanner, true)
  assert.equal(failingConfirmed.canStart, true)
  assert.equal(failingConfirmed.gateAcknowledgedForPayload, true)

  // 5. Strategy with no scorecard at all -> red banner + confirm required
  const missingBlocked = evaluateStartGate({
    recommendations: norm,
    mode: 'macd',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(missingBlocked.status, 'unvalidated')
  assert.equal(missingBlocked.showFailingBanner, true)
  assert.equal(missingBlocked.canStart, false)
  assert.equal(missingBlocked.failingChecks.length, 0)
  assert.equal(findMatchingRecommendation(norm, { mode: 'macd', symbol: 'SPY', horizon: 'intraday' }), null)
})

test('buildComparisonRows and extractComparisonSymbols assemble side-by-side rows across horizons', () => {
  const intraday = normalizeRecommendationsPayload(RECOMMENDATIONS_FIXTURE)
  const swing = normalizeRecommendationsPayload({
    horizon: 'swing',
    generated_at: '2026-12-16T15:00:00Z',
    stale: false,
    none_pass: false,
    items: [
      {
        symbol: 'AAPL',
        horizon: 'swing',
        strategy: 'EMA+MACD',
        interval: '1d',
        scorecard: {
          ...PASSING_SCORECARD,
          symbol: 'AAPL',
          horizon: 'swing',
          strategy: 'EMA+MACD',
          interval: '1d',
          metrics: { ...PASSING_SCORECARD.metrics, net_pnl_after_tax: 2500, profit_factor: 1.9, max_drawdown_pct: 5.1, trades: 110, folds_positive: 4, folds_total: 5 },
        },
      },
    ],
    failing: [],
  })

  assert.deepEqual(extractComparisonSymbols([intraday, swing]), ['AAPL', 'SPY'])

  const all = buildComparisonRows([intraday, swing], { includeFailing: true })
  assert.equal(all.length, 3)
  // Passing sorted first by highest net after tax
  assert.deepEqual(all.map(r => [r.symbol, r.horizon, r.passed]), [
    ['AAPL', 'swing', true],
    ['SPY', 'intraday', true],
    ['SPY', 'intraday', false],
  ])
  assert.equal(all[0].foldsText, '4 / 5')
  assert.equal(all[0].netAfterTaxText, '+$2,500.00')

  const passingOnly = buildComparisonRows([intraday, swing], { includeFailing: false })
  assert.equal(passingOnly.length, 2)

  const spyOnly = buildComparisonRows([intraday, swing], { symbol: 'SPY' })
  assert.equal(spyOnly.length, 2)
  assert.ok(spyOnly.every(r => r.symbol === 'SPY'))

  const byDrawdown = buildComparisonRows([intraday, swing], { sortBy: 'drawdown' })
  assert.equal(byDrawdown[0].maxDrawdownPct, 5.1)
})

test('horizonForInterval maps every engine interval to the horizon the backend accepts', async () => {
  const { horizonForInterval } = await import('./horizons.js')
  assert.equal(horizonForInterval('1m'), 'scalp')
  assert.equal(horizonForInterval('5m'), 'scalp')
  assert.equal(horizonForInterval('15m'), 'intraday')
  assert.equal(horizonForInterval('1h'), 'intraday')
  assert.equal(horizonForInterval('1d'), 'swing')
  assert.equal(horizonForInterval('2m'), null)
  assert.equal(horizonForInterval(undefined), null)
})

// --------------------------------------------------------------------- Wave 7 review-fix tests

test('HIGH 3: evaluateStartGate fails closed while loading once endpoint is available, preserving calm unavailable/empty behavior', () => {
  const norm = normalizeRecommendationsPayload(RECOMMENDATIONS_FIXTURE)

  // Endpoint known available with scorecards -> fail closed while loading (no window to bypass red banner)
  const loadingWithEvidence = evaluateStartGate({
    loading: true,
    recommendations: norm,
    mode: 'sma',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
  })
  assert.equal(loadingWithEvidence.status, 'loading')
  assert.equal(loadingWithEvidence.canStart, false)
  assert.equal(loadingWithEvidence.showFailingBanner, false)
  assert.match(loadingWithEvidence.bannerReason, /Checking/i)

  // Endpoint unavailable (404 / not yet known available) -> calm behavior so SmokeTest / pre-Wave-7 backends still start
  const loadingUnavailable = evaluateStartGate({
    loading: true,
    recommendations: unavailableRecommendations('intraday'),
    mode: 'sma',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
  })
  assert.equal(loadingUnavailable.status, 'loading')
  assert.equal(loadingUnavailable.canStart, true)
  assert.equal(loadingUnavailable.showFailingBanner, false)

  // Endpoint available but reported no evidence at all AND selected strategy has no evidence -> calm while loading
  const emptyAvail = normalizeRecommendationsPayload({
    horizon: 'scalp',
    generated_at: null,
    stale: true,
    none_pass: true,
    items: [],
    failing: [],
  })
  const loadingNoEvidence = evaluateStartGate({
    loading: true,
    recommendations: emptyAvail,
    selectedItem: null,
    mode: 'sma',
    symbol: 'SPY',
    interval: '1m',
    horizon: 'scalp',
  })
  assert.equal(loadingNoEvidence.status, 'loading')
  assert.equal(loadingNoEvidence.canStart, true)
})

test('HIGH 3: findMatchingRecommendation requires exact interval match across BOTH passing and failing before cross-interval fallback', () => {
  const passing1h = {
    ...PASSING_SCORECARD,
    strategy: 'sma_cross',
    interval: '1h',
  }
  const failing15m = {
    ...FAILING_SCORECARD,
    strategy: 'sma_cross',
    interval: '15m',
  }
  const norm = normalizeRecommendationsPayload({
    horizon: 'intraday',
    generated_at: '2026-12-16T15:00:00Z',
    stale: false,
    pass_bar: { ...DEFAULT_PASS_BAR },
    tax_rate: 0.35,
    none_pass: false,
    items: [
      { symbol: 'SPY', horizon: 'intraday', strategy: 'sma_cross', interval: '1h', scorecard: passing1h },
    ],
    failing: [
      { symbol: 'SPY', horizon: 'intraday', strategy: 'sma_cross', interval: '15m', scorecard: failing15m },
    ],
  })

  // Selecting 15m MUST match the failing 15m scorecard, NOT the passing 1h scorecard
  const matched = findMatchingRecommendation(norm, {
    mode: 'sma',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
  })
  assert.ok(matched)
  assert.equal(matched.interval, '15m')
  assert.equal(matched.scorecard.passed, false)

  const gate = evaluateStartGate({
    recommendations: norm,
    mode: 'sma',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(gate.status, 'failed')
  assert.equal(gate.canStart, false)
  assert.equal(gate.showFailingBanner, true)

  // Stale previously-passing selectedItem must not override a freshly fetched failing scorecard after pass-bar tightening
  const staleSelected = { ...norm.items[0], interval: '15m', id: 'intraday:SPY:sma_cross:15m' }
  const gateAfterStricterBar = evaluateStartGate({
    recommendations: norm,
    selectedItem: staleSelected,
    mode: 'sma',
    symbol: 'SPY',
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(gateAfterStricterBar.status, 'failed')
  assert.equal(gateAfterStricterBar.canStart, false)
})

test('HIGH 3: superseded request controller does not clear loading flag while newer request is in flight', async () => {
  const { createLatestRequestController } = await import('./horizons.js')
  assert.equal(typeof createLatestRequestController, 'function')

  const loadingHistory = []
  let loading = false
  const tracker = createLatestRequestController(flag => {
    loading = flag
    loadingHistory.push(flag)
  })

  let resolveSecond
  let call = 0
  const fakeFetch = (_url, { signal }) => new Promise((resolve, reject) => {
    call += 1
    if (call === 1) {
      signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    } else {
      resolveSecond = () => resolve(mockJsonResponse(200, RECOMMENDATIONS_FIXTURE))
    }
  })

  const runLoad = async () => {
    const controller = tracker.begin()
    try {
      const next = await fetchRecommendations({ horizon: 'intraday', symbol: 'SPY' }, fakeFetch, { signal: controller.signal })
      return tracker.isCurrent(controller) ? next : null
    } catch (e) {
      if (e?.name !== 'AbortError') throw e
      return null
    } finally {
      tracker.finish(controller)
    }
  }

  const p1 = runLoad()
  assert.equal(loading, true)
  const p2 = runLoad()
  const r1 = await p1
  assert.equal(r1, null)
  // First aborted request MUST NOT clear loading while second request is still pending!
  assert.equal(loading, true)

  resolveSecond()
  const r2 = await p2
  assert.equal(r2?.available, true)
  assert.equal(loading, false)
})

test('HIGH 4: strategy alias helper maps ema_cross<->ema and sma_cross<->sma and unwraps nested sweep params', async () => {
  const { normalizeStrategyAlias, unwrapParams } = await import('./horizons.js')
  assert.equal(normalizeStrategyAlias('ema_cross'), normalizeStrategyAlias('ema'))
  assert.equal(normalizeStrategyAlias('sma_cross'), normalizeStrategyAlias('sma'))
  assert.equal(normalizeStrategyAlias('ema_cross', { toUiMode: true }), 'ema')
  assert.equal(normalizeStrategyAlias('sma_cross', { toUiMode: true }), 'sma')
  assert.equal(normalizeStrategyAlias('RSI+EMA+VWAP', { toUiMode: true }), 'RSI+EMA+VWAP')

  assert.deepEqual(unwrapParams({ ema_cross: { short: 20, long: 50 } }), { short: 20, long: 50 })
  assert.deepEqual(unwrapParams({ short: 5, long: 20 }), { short: 5, long: 20 })

  // formatParams must unwrap single-component nested dicts and never render [object Object]
  assert.equal(formatParams({ ema_cross: { short: 20, long: 50 } }), 'short=20, long=50')
  assert.equal(formatParams({ sma_cross: { short: 10, long: 30 } }), 'short=10, long=30')
  assert.doesNotMatch(formatParams({ rsi: { period: 7 }, ema: { short: 9, long: 21 } }), /\[object Object\]/)

  const sweepPayload = normalizeRecommendationsPayload({
    horizon: 'intraday',
    generated_at: '2026-12-16T15:00:00Z',
    stale: false,
    pass_bar: { ...DEFAULT_PASS_BAR },
    tax_rate: 0.35,
    none_pass: false,
    items: [
      {
        symbol: 'SPY',
        horizon: 'intraday',
        strategy: 'ema_cross',
        params: { ema_cross: { short: 20, long: 50 } },
        exit_profile: PASSING_SCORECARD.exit_profile,
        interval: '15m',
        scorecard: { ...PASSING_SCORECARD, strategy: 'ema_cross', params: { ema_cross: { short: 20, long: 50 } } },
      },
    ],
    failing: [
      {
        symbol: 'SPY',
        horizon: 'intraday',
        strategy: 'sma_cross',
        params: { sma_cross: { short: 10, long: 30 } },
        exit_profile: FAILING_SCORECARD.exit_profile,
        interval: '15m',
        scorecard: { ...FAILING_SCORECARD, strategy: 'sma_cross', params: { sma_cross: { short: 10, long: 30 } } },
      },
    ],
  })

  // applyRecommendationToSelection maps ema_cross -> built-in ema mode with 20/50 windows (not 2/3 or 9/21 fallback)
  const appliedEma = applyRecommendationToSelection(sweepPayload.items[0])
  assert.equal(appliedEma.choice, 'ema')
  assert.equal(appliedEma.mode, 'ema')
  assert.equal(appliedEma.combined, '')
  assert.equal(appliedEma.short, 20)
  assert.equal(appliedEma.long, 50)

  const appliedSma = applyRecommendationToSelection(sweepPayload.failing[0])
  assert.equal(appliedSma.choice, 'sma')
  assert.equal(appliedSma.mode, 'sma')
  assert.equal(appliedSma.combined, '')
  assert.equal(appliedSma.short, 10)
  assert.equal(appliedSma.long, 30)

  // findMatchingRecommendation and evaluateStartGate match UI mode ema/sma against ema_cross/sma_cross
  const matchedEma = findMatchingRecommendation(sweepPayload, { mode: 'ema', symbol: 'SPY', interval: '15m', horizon: 'intraday' })
  assert.ok(matchedEma)
  assert.equal(matchedEma.strategy, 'ema_cross')

  const emaGate = evaluateStartGate({ recommendations: sweepPayload, mode: 'ema', symbol: 'SPY', interval: '15m', horizon: 'intraday' })
  assert.equal(emaGate.status, 'passed')
  assert.equal(emaGate.canStart, true)

  const smaGate = evaluateStartGate({ recommendations: sweepPayload, mode: 'sma', symbol: 'SPY', interval: '15m', horizon: 'intraday', acknowledged: false })
  assert.equal(smaGate.status, 'failed')
  assert.equal(smaGate.canStart, false)
})

test('MEDIUM 8: normalizeScorecard treats contradictory passed:true with a failing check as failed and notes it', () => {
  const contradictory = {
    ...PASSING_SCORECARD,
    passed: true,
    checks: PASSING_SCORECARD.checks.map(c => (c.name === 'min_trades' ? { ...c, value: 42, ok: false } : c)),
  }
  const card = normalizeScorecard(contradictory)
  assert.equal(card.passed, false)
  assert.equal(card.checkSummary.allPassed, false)
  assert.ok(card.notes.some(n => /passed/i.test(n) && /failed/i.test(n)), `Expected contradiction note, got: ${JSON.stringify(card.notes)}`)

  // Re-normalizing an already-normalized card must not duplicate the contradiction note
  const renormalized = normalizeScorecard(card)
  assert.equal(renormalized.passed, false)
  assert.equal(renormalized.notes.length, card.notes.length)

  // normalizeRecommendationsPayload must demote contradictory item out of items into failing
  const payload = normalizeRecommendationsPayload({
    ...RECOMMENDATIONS_FIXTURE,
    items: [{ ...RECOMMENDATIONS_FIXTURE.items[0], scorecard: contradictory }],
    failing: [],
  })
  assert.equal(payload.items.length, 0)
  assert.equal(payload.failing.length, 1)
  assert.equal(payload.nonePass, true)
})

test('MEDIUM 12: evaluateStartGate evaluates every symbol in a multi-ticker run and states which lack a passing scorecard', () => {
  const spyPassing = normalizeRecommendationsPayload(RECOMMENDATIONS_FIXTURE)
  const qqqFailing = normalizeRecommendationsPayload({
    horizon: 'intraday',
    generated_at: '2026-12-16T15:00:00Z',
    stale: false,
    pass_bar: { ...DEFAULT_PASS_BAR },
    tax_rate: 0.35,
    none_pass: true,
    items: [],
    failing: [
      {
        symbol: 'QQQ',
        horizon: 'intraday',
        strategy: 'RSI+EMA+VWAP',
        interval: '15m',
        scorecard: { ...FAILING_SCORECARD, symbol: 'QQQ', strategy: 'RSI+EMA+VWAP' },
      },
    ],
  })
  const nvdaPassing = normalizeRecommendationsPayload({
    horizon: 'intraday',
    generated_at: '2026-12-16T15:00:00Z',
    stale: false,
    pass_bar: { ...DEFAULT_PASS_BAR },
    tax_rate: 0.35,
    none_pass: false,
    items: [
      {
        symbol: 'NVDA',
        horizon: 'intraday',
        strategy: 'RSI+EMA+VWAP',
        interval: '15m',
        scorecard: { ...PASSING_SCORECARD, symbol: 'NVDA', strategy: 'RSI+EMA+VWAP' },
      },
    ],
    failing: [],
  })

  // SPY passes, QQQ fails, AAPL has no scorecard -> MUST require confirmation and name QQQ and AAPL
  const mixed = evaluateStartGate({
    recommendations: spyPassing,
    recommendationsBySymbol: { SPY: spyPassing, QQQ: qqqFailing, AAPL: normalizeRecommendationsPayload({ horizon: 'intraday', items: [], failing: [], none_pass: true }) },
    mode: 'sma',
    combined: 'RSI+EMA+VWAP',
    symbol: 'SPY',
    symbols: ['SPY', 'QQQ', 'AAPL'],
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(mixed.canStart, false)
  assert.equal(mixed.showFailingBanner, true)
  assert.equal(mixed.requiresAcknowledgement, true)
  assert.deepEqual(mixed.unpassedSymbols, ['QQQ', 'AAPL'])
  assert.match(mixed.bannerReason, /QQQ/)
  assert.match(mixed.bannerReason, /AAPL/)

  // Confirming allows Start with gate_acknowledged=true
  const mixedAck = evaluateStartGate({
    recommendations: spyPassing,
    recommendationsBySymbol: { SPY: spyPassing, QQQ: qqqFailing },
    mode: 'sma',
    combined: 'RSI+EMA+VWAP',
    symbol: 'SPY',
    symbols: ['SPY', 'QQQ'],
    interval: '15m',
    horizon: 'intraday',
    acknowledged: true,
  })
  assert.equal(mixedAck.canStart, true)
  assert.equal(mixedAck.gateAcknowledgedForPayload, true)

  // Every symbol passes -> Start enabled without banner
  const allPass = evaluateStartGate({
    recommendations: spyPassing,
    recommendationsBySymbol: { SPY: spyPassing, NVDA: nvdaPassing },
    mode: 'sma',
    combined: 'RSI+EMA+VWAP',
    symbol: 'SPY',
    symbols: ['SPY', 'NVDA'],
    interval: '15m',
    horizon: 'intraday',
    acknowledged: false,
  })
  assert.equal(allPass.status, 'passed')
  assert.equal(allPass.canStart, true)
  assert.equal(allPass.showFailingBanner, false)
  assert.deepEqual(allPass.unpassedSymbols, [])
})

test('MEDIUM 12 & LOW 14: AutomationDesk clears stale config on restore/ticker/interval edits, sends only recommendation params, and fixes banner accessibility', async () => {
  const { readFileSync } = await import('node:fs')
  const deskPath = new URL('./components/AutomationDesk.vue', import.meta.url)
  const src = readFileSync(deskPath, 'utf8')

  // LOW 14: confirm checkbox must NOT sit inside role="alert"; warning text has role="alert" and Start button has aria-describedby
  assert.doesNotMatch(src, /class="gate-warning-banner"[^>]*role="alert"/, 'outer banner containing checkbox must not have role="alert"')
  assert.match(src, /id="start-gate-warning"[^>]*role="alert"|role="alert"[^>]*id="start-gate-warning"/, 'warning text container must carry role="alert" and id="start-gate-warning"')
  const bannerBlock = src.match(/class="gate-warning-banner"[\s\S]*?<label class="gate-confirm-label"/)?.[0] || ''
  assert.match(bannerBlock, /<\/div>\s*<label class="gate-confirm-label"/, 'confirm checkbox must sit outside the role="alert" block')
  assert.match(src, /<button class="primary-action"[^\n]*:aria-describedby="[^"]*start-gate-warning/, 'Start button must bind aria-describedby to the warning reason')

  // Prompt 78 E: no strategy dropdown or SMA inputs; start() always sends selection 'auto' and never a strategy,
  // mode or params (the backend selects strategies per ticker).
  assert.doesNotMatch(src, /data-testid="automation-strategy"/, 'the Strategy dropdown is gone')
  assert.doesNotMatch(src, /Short \{\{|v-model\.number="short"|v-model\.number="long"/, 'no Short/Long inputs')
  assert.doesNotMatch(src, /OpenAI \+ SMA|Uses OpenAI|⭐/, 'no OpenAI + SMA or star labels')
  const startBlock = src.match(/async function start\(\)\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(startBlock, /selection:\s*'auto'/, 'start() must request auto selection')
  assert.doesNotMatch(startBlock, /\b(?:strategy|params|mode):/, 'start() must not send a strategy, params or mode')

  // MEDIUM 12: restore() must reset the confirmation of proposed strategies
  const restoreBlock = src.match(/function restore\(\)\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(restoreBlock, /confirmProposals\.value\s*=\s*false/, 'restore() must clear a previous confirmation')

  // HIGH 3: loadRecommendations must not clear recommendationsLoading unconditionally outside the latest-request guard
  const loadRecBlock = src.match(/async function loadRecommendations\(\)\s*\{[\s\S]*?\n\}/)?.[0] || ''
  assert.doesNotMatch(loadRecBlock, /finally\s*\{\s*if\s*\([^)]+\)\s*recRead\s*=\s*null\s*\n\s*recommendationsLoading\.value\s*=\s*false/, 'aborted request must not clear recommendationsLoading')
})

test('pollRecommendationJob reports live progress and extends deadline while progress advances', async () => {
  let clock = 0
  const calls = [
    { status: 'running', progress: { done: 0, total: 3, current: 'GLD|swing' } },
    { status: 'running', progress: { done: 1, total: 3, current: 'GLD|intraday' } },
    { status: 'running', progress: { done: 2, total: 3, current: 'GLD|scalp' } },
    { status: 'done', progress: { done: 3, total: 3, current: 'GLD|scalp' } },
  ]
  let idx = 0
  const seen = []
  const fakeFetch = async () => ({ ok: true, json: async () => calls[Math.min(idx++, calls.length - 1)] })
  const job = await pollRecommendationJob('job-progress', fakeFetch, {
    intervalMs: 4000,
    timeoutMs: 5000,
    now: () => clock,
    wait: async ms => { clock += ms },
    onProgress: j => seen.push(j.progress.done),
  })
  assert.equal(job.status, 'done')
  assert.deepEqual(seen, [0, 1, 2, 3])
})

test('the full bar decides the badge, the comparison and the start gate; old payloads keep the base verdict', () => {
  const reasons = ['It does not beat SPY held at the same risk over the same sessions.']
  const weakCard = { ...PASSING_SCORECARD, auto_eligible: false, evidence: 'passes base bar only', evidence_reasons: reasons,
    evidence_warnings: ['The published settings lost $120.00.'],
    evidence_scope: { scope: 'rolling_rule', instrument: 'stock', interval: '15m', folds: 4, variants: 3,
      published_variant: { folds: 1, trades: 9, net_pnl: -120 } } }
  const verdict = raw => scorecardVerdict(normalizeScorecard(raw))
  assert.equal(verdict(PASSING_SCORECARD).key, 'passed')                       // a payload without the field
  assert.equal(verdict({ ...PASSING_SCORECARD, auto_eligible: true }).label, 'PASSED')
  assert.equal(verdict(weakCard).key, 'weak')
  assert.equal(verdict(weakCard).label, 'PASSES BASE BAR ONLY')
  assert.equal(verdict({ ...PASSING_SCORECARD, passed: false, auto_eligible: true }).key, 'failed')

  const once = normalizeScorecard(weakCard)
  assert.equal(once.passed, true)                                                // the base bar stays readable
  assert.deepEqual(once.evidenceReasons, reasons)
  assert.deepEqual(normalizeScorecard(once), once)                               // the card component normalizes again
  const scope = formatEvidenceScope(once.evidenceScope)
  assert.match(scope, /rolling rule on the stock/)
  assert.match(scope, /1 of 4/)
  assert.match(scope, /\$120\.00/)
  assert.equal(formatEvidenceScope(null), '')

  const payload = normalizeRecommendationsPayload({ ...RECOMMENDATIONS_FIXTURE,
    items: [{ ...RECOMMENDATIONS_FIXTURE.items[0], scorecard: { ...RECOMMENDATIONS_FIXTURE.items[0].scorecard, ...weakCard } }] })
  const row = buildComparisonRows([payload], { includeFailing: false })[0]
  assert.equal(row.verdict.key, 'weak')
  const start = { recommendations: payload, selectedItem: payload.items[0], combined: 'RSI+EMA+VWAP', interval: '15m', horizon: 'intraday' }
  const blocked = evaluateStartGate({ ...start, symbol: 'SPY' })
  assert.deepEqual([blocked.status, blocked.canStart, blocked.requiresAcknowledgement], ['weak', false, true])
  assert.match(blocked.bannerTitle, /base bar only/)
  assert.match(blocked.bannerReason, /SPY held at the same risk/)
  const confirmed = evaluateStartGate({ ...start, symbol: 'SPY', acknowledged: true })
  assert.deepEqual([confirmed.canStart, confirmed.gateAcknowledgedForPayload], [true, true])
  const several = evaluateStartGate({ ...start, symbols: ['SPY', 'AAPL'], recommendationsBySymbol: { SPY: payload } })
  assert.equal(several.canStart, false)
  assert.ok(several.unpassedSymbols.includes('SPY'))
})
