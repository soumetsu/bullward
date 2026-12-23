/**
 * Pure helpers and defensive API adapters for Wave 7 trading horizons,
 * strategy scorecards, recommendations, pass-bar gate settings, and backtest
 * scorecard comparison.
 *
 * Shared Wave 7 HTTP contract:
 *   GET  /api/recommendations?horizon=&symbol=
 *   POST /api/recommendations/refresh          -> 202 { job_id }
 *   GET  /api/recommendations/jobs/{id}
 *   GET  /api/strategy-gate
 *   PUT  /api/strategy-gate
 *
 * Consumed defensively: HTTP 404/501 or network errors degrade cleanly to calm
 * unavailable states without throwing uncaught errors.
 */

import { BUILTIN_MODES, COMBINED_BASE_MODE, COMBINED_PREFIX } from './automationOptions.js'

export const RECOMMENDATIONS_URL = '/api/recommendations'
export const RECOMMENDATIONS_REFRESH_URL = '/api/recommendations/refresh'
export const RECOMMENDATIONS_JOB_URL = '/api/recommendations/jobs'
export const STRATEGY_GATE_URL = '/api/strategy-gate'

export const HORIZON_UNIVERSE = Object.freeze(['SPY', 'QQQ', 'AAPL', 'NVDA', 'TSLA', 'MSFT'])

export const HORIZONS = Object.freeze({
  scalp: Object.freeze({
    id: 'scalp',
    label: 'Scalp',
    intervalText: '1m / 5m bars',
    intervals: Object.freeze(['1m', '5m']),
    defaultInterval: '1m',
    description: 'Hold minutes; flat by session close.',
  }),
  intraday: Object.freeze({
    id: 'intraday',
    label: 'Intraday',
    intervalText: '15m / 1h bars',
    intervals: Object.freeze(['15m', '1h']),
    defaultInterval: '15m',
    description: 'Session-length holds; flat by session close.',
  }),
  swing: Object.freeze({
    id: 'swing',
    label: 'Swing',
    intervalText: '1d bars',
    intervals: Object.freeze(['1d']),
    defaultInterval: '1d',
    description: 'Multi-day holds; overnight gaps allowed.',
  }),
})

export const HORIZON_LIST = Object.freeze([HORIZONS.scalp, HORIZONS.intraday, HORIZONS.swing])
export const DEFAULT_HORIZON = 'intraday'

// Analyzer only: a months-to-years hold. Automation, sweeps and recommendations stay on the three trading horizons.
export const LONG_TERM_HORIZON = Object.freeze({
  id: 'long_term',
  label: 'Long-term',
  intervalText: '1d bars · years',
  intervals: Object.freeze(['1d']),
  defaultInterval: '1d',
  description: 'Months to years; judged on price trend, strength against SPY and drawdowns, not on valuation.',
})
export const ANALYZER_HORIZONS = Object.freeze({ ...HORIZONS, long_term: LONG_TERM_HORIZON })
export const ANALYZER_HORIZON_LIST = Object.freeze([...HORIZON_LIST, LONG_TERM_HORIZON])

/** The horizon whose candle intervals include `interval` (the backend rejects mismatches), or null. */
export function horizonForInterval(interval) {
  const key = typeof interval === 'string' ? interval.trim().toLowerCase() : ''
  const match = HORIZON_LIST.find(item => item.intervals.includes(key))
  return match ? match.id : null
}

export const INTERVAL_LABELS = Object.freeze({
  '1m': '1 minute',
  '5m': '5 minutes',
  '15m': '15 minutes',
  '1h': '1 hour',
  '1d': '1 day',
})

export const DEFAULT_PASS_BAR = Object.freeze({
  min_profit_factor: 1.3,
  max_drawdown_pct: 10,
  min_trades: 100,
  min_positive_fold_fraction: 0.5,
})

export const DEFAULT_TAX_RATE = 0.35

export const GATE_FIELDS = Object.freeze([
  {
    key: 'min_profit_factor',
    label: 'Min profit factor',
    step: 0.05,
    min: 1.0,
    max: 10.0,
    integer: false,
    fraction: false,
    help: 'Gross profits divided by gross losses required to pass (1.0–10.0).',
  },
  {
    key: 'max_drawdown_pct',
    label: 'Max drawdown (%)',
    step: 0.5,
    min: 0.5,
    max: 50.0,
    integer: false,
    fraction: false,
    help: 'Maximum peak-to-trough equity drop allowed (0.5%–50%).',
  },
  {
    key: 'min_trades',
    label: 'Min trades',
    step: 5,
    min: 10,
    max: 100000,
    integer: true,
    fraction: false,
    help: 'Minimum completed trades across the evaluated period (10–100,000).',
  },
  {
    key: 'min_positive_fold_fraction',
    label: 'Min positive fold fraction',
    step: 0.05,
    min: 0,
    max: 0.95,
    integer: false,
    fraction: true,
    help: 'Out-of-sample folds must be strictly greater than this fraction (0–0.95).',
  },
  {
    key: 'tax_rate',
    label: 'Tax rate (fraction)',
    step: 0.01,
    min: 0,
    max: 0.8,
    integer: false,
    fraction: true,
    help: 'Flat rate applied to net positive period gain (0–0.80); no credit when net is negative.',
  },
])

export const CHECK_ORDER = Object.freeze([
  'net_positive_after_tax',
  'profit_factor',
  'max_drawdown',
  'min_trades',
  'walk_forward_folds',
])

export const CHECK_LABELS = Object.freeze({
  net_positive_after_tax: 'Net P&L after tax > 0',
  profit_factor: 'Profit factor',
  max_drawdown: 'Max drawdown',
  min_trades: 'Minimum trades',
  walk_forward_folds: 'Walk-forward folds',
})

const BUILTIN_ID_SET = new Set(BUILTIN_MODES.map(item => item.id))

const STRATEGY_UI_ALIASES = Object.freeze({
  ema_cross: 'ema',
  sma_cross: 'sma',
})

const STRATEGY_CANONICAL_ALIASES = Object.freeze({
  ema: 'ema_cross',
  sma: 'sma_cross',
})

const CONTRADICTORY_PASS_NOTE = 'Marked failed: scorecard reported passed=true while one or more validation checks failed.'

/**
 * Normalize strategy names between backend sweep families and UI built-in modes
 * (ema_cross <-> ema, sma_cross <-> sma).
 *
 * - Default (`toUiMode: false`): canonical lowercased comparison key (`ema` -> `ema_cross`, `sma` -> `sma_cross`).
 * - `toUiMode: true`: UI built-in mode id when aliased (`ema_cross` -> `ema`, `sma_cross` -> `sma`), else trimmed name.
 */
export function normalizeStrategyAlias(name, { toUiMode = false } = {}) {
  const clean = text(name, 80)
  if (!clean) return ''
  const lower = clean.toLowerCase()
  if (toUiMode) {
    return STRATEGY_UI_ALIASES[lower] ?? (BUILTIN_ID_SET.has(lower) ? lower : clean)
  }
  return STRATEGY_CANONICAL_ALIASES[lower] ?? lower
}

/**
 * Unwrap single-component nested parameter dicts emitted by backend sweeps,
 * e.g. `{ ema_cross: { short: 20, long: 50 } }` -> `{ short: 20, long: 50 }`.
 */
export function unwrapParams(params) {
  const obj = plainObject(params)
  const keys = Object.keys(obj)
  if (keys.length === 1) {
    const only = obj[keys[0]]
    if (only && typeof only === 'object' && !Array.isArray(only)) {
      return { ...only }
    }
  }
  return { ...obj }
}

/**
 * Tracks abortable in-flight requests so only the latest request may commit
 * results or clear the loading flag. Aborted/superseded requests never clear
 * loading while a newer request is still pending.
 */
export function createLatestRequestController(onLoadingChange) {
  let active = null
  const setLoading = (flag) => {
    if (typeof onLoadingChange === 'function') onLoadingChange(flag)
  }
  return {
    get active() { return active },
    begin() {
      active?.abort()
      const controller = new AbortController()
      active = controller
      setLoading(true)
      return controller
    },
    isCurrent(controller) {
      return active === controller && !controller.signal.aborted
    },
    finish(controller) {
      if (active === controller) {
        active = null
        setLoading(false)
      }
    },
    abort() {
      active?.abort()
      active = null
      setLoading(false)
    },
  }
}

// --------------------------------------------------------------------- primitives

function text(value, max = 240) {
  return typeof value === 'string' ? value.trim().slice(0, max) : ''
}

function finiteNumber(value) {
  if (value === null || value === undefined || value === '') return null
  if (typeof value === 'boolean') return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

function safeIso(value) {
  const s = text(value, 64)
  if (!s) return null
  return Number.isFinite(Date.parse(s)) ? s : null
}

function plainObject(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
}

function formatNumber(value, digits = 2) {
  return Number(value).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

// --------------------------------------------------------------------- horizon helpers

export function normalizeHorizon(value, fallback = DEFAULT_HORIZON) {
  const key = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return key in HORIZONS ? key : fallback
}

export function getHorizon(value) {
  return HORIZONS[normalizeHorizon(value)]
}

export function normalizeInterval(value, horizon = DEFAULT_HORIZON) {
  const key = typeof value === 'string' ? value.trim().toLowerCase() : ''
  if (key in INTERVAL_LABELS) return key
  return getHorizon(horizon).defaultInterval
}

export function intervalLabel(value) {
  const key = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return INTERVAL_LABELS[key] || (key || '—')
}

// --------------------------------------------------------------------- formatting helpers

export function formatMoney(value) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  return (n < 0 ? '−$' : '$') + formatNumber(Math.abs(n), 2)
}

export function formatSignedMoney(value) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  if (n > 0) return '+$' + formatNumber(n, 2)
  if (n < 0) return '−$' + formatNumber(Math.abs(n), 2)
  return '$0.00'
}

export function formatPercent(value, digits = 2) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  return `${formatNumber(n, digits)}%`
}

export function formatSignedPercent(value, digits = 2) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  const sign = n > 0 ? '+' : n < 0 ? '−' : ''
  return `${sign}${formatNumber(Math.abs(n), digits)}%`
}

export function formatRatePercent(rate) {
  const n = finiteNumber(rate)
  if (n === null) return '—'
  return new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 }).format(n * 100) + '%'
}

export function formatProfitFactor(value) {
  if (value === Infinity || value === '∞' || value === 'inf' || value === 'Infinity') return '∞'
  const n = finiteNumber(value)
  if (n === null) return '—'
  return formatNumber(n, 2)
}

export function formatR(value) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  const sign = n > 0 ? '+' : n < 0 ? '−' : ''
  return `${sign}${formatNumber(Math.abs(n), 2)} R`
}

export function formatRatio(value) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  return formatNumber(n, 2)
}

export function formatFolds(positive, total) {
  const pos = finiteNumber(positive)
  const tot = finiteNumber(total)
  if (pos === null || tot === null || tot <= 0) return '—'
  return `${Math.round(pos)} / ${Math.round(tot)}`
}

export function metricTone(value) {
  const n = finiteNumber(value)
  if (n === null || n === 0) return ''
  return n > 0 ? 'positive-change' : 'negative-change'
}

export function formatTimestamp(iso) {
  if (!iso) return '—'
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return String(iso)
  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    timeZoneName: 'short',
  }).format(ms)
}

export function formatPeriod(period) {
  if (!period || typeof period !== 'object') return ''
  const start = text(period.start, 40).slice(0, 10)
  const end = text(period.end, 40).slice(0, 10)
  if (start && end) return `${start} to ${end}`
  return start || end || ''
}

function formatParamValue(value) {
  if (typeof value === 'number') return String(Number(value.toFixed(4)))
  if (typeof value === 'boolean' || typeof value === 'string') return String(value)
  if (Array.isArray(value)) {
    const items = value
      .filter(v => v !== null && v !== undefined && v !== '')
      .map(formatParamValue)
      .filter(Boolean)
    return `[${items.join(', ')}]`
  }
  if (value && typeof value === 'object') {
    const inner = formatParamsEntries(value)
    return inner ? `{${inner}}` : ''
  }
  return String(value)
}

function formatParamsEntries(obj) {
  const entries = Object.entries(plainObject(obj)).filter(([, v]) => v !== null && v !== undefined && v !== '')
  const parts = []
  for (const [k, v] of entries) {
    if (v && typeof v === 'object' && !Array.isArray(v)) {
      const inner = formatParamsEntries(v)
      if (inner) parts.push(`${k}(${inner})`)
    } else {
      const formatted = formatParamValue(v)
      if (formatted !== '') parts.push(`${k}=${formatted}`)
    }
  }
  return parts.join(', ')
}

export function formatParams(params) {
  return formatParamsEntries(unwrapParams(params))
}

/** Long-term plan: a review stop set by the stock's own volatility (percent units), no target, no ATR trail. */
function formatLongTermPlan(obj) {
  const pct = value => `${Number(value.toFixed(1))}%`
  const [stop, volatility, floor, ceiling] = [obj.stop_pct, obj.volatility_pct, obj.stop_floor_pct, obj.stop_ceiling_pct].map(finiteNumber)
  const parts = []
  if (stop !== null) {
    const range = floor !== null && ceiling !== null ? `, kept within ${pct(floor)}–${pct(ceiling)}` : ''
    parts.push(`stop ${pct(stop)} from entry (${volatility !== null ? `${pct(volatility)} yearly volatility` : 'volatility unknown'}${range})`)
  }
  parts.push('no fixed target', 'review each quarter and after earnings')
  return parts.join(' · ')
}

export function formatExitProfile(profile) {
  const obj = plainObject(profile)
  if (obj.kind === 'long_term') return formatLongTermPlan(obj)
  const parts = []
  if (text(obj.name, 60)) parts.push(text(obj.name, 60))
  const stopAtr = finiteNumber(obj.stop_atr)
  const stopPct = finiteNumber(obj.stop_pct)
  const targetAtr = finiteNumber(obj.target_atr)
  const targetPct = finiteNumber(obj.take_profit_pct ?? obj.target_pct)
  const trailAtr = finiteNumber(obj.trail_atr)
  const trailPct = finiteNumber(obj.trail_pct)
  const breakevenR = finiteNumber(obj.breakeven_after_r)
  const maxBars = finiteNumber(obj.max_hold_bars ?? obj.time_stop_bars)
  if (stopAtr !== null && stopAtr > 0) parts.push(`stop ${stopAtr}× ATR`)
  else if (stopPct !== null && stopPct > 0) parts.push(`stop ${formatRatePercent(stopPct)}`)
  if (targetAtr !== null && targetAtr > 0) parts.push(`target ${targetAtr}× ATR`)
  else if (targetPct !== null && targetPct > 0) parts.push(`target ${formatRatePercent(targetPct)}`)
  for (const level of Array.isArray(obj.scale_out) ? obj.scale_out : []) {
    const [r, fraction] = (Array.isArray(level) ? level : []).map(finiteNumber)
    if (r > 0 && fraction > 0) parts.push(`sell ${fraction === 0.5 ? 'half' : formatRatePercent(fraction)} @ ${r}R`)
  }
  if (trailAtr !== null && trailAtr > 0) parts.push(`trail ${trailAtr}× ATR`)
  else if (trailPct !== null && trailPct > 0) parts.push(`trail ${formatRatePercent(trailPct)}`)
  if (breakevenR !== null && breakevenR > 0) parts.push(`BE @ ${breakevenR}R`)
  if (obj.leaps === true && finiteNumber(obj.roll_dte) !== null) parts.push(`roll by ${finiteNumber(obj.roll_dte)} DTE`)
  if (maxBars !== null && maxBars > 0) parts.push(`max ${Math.round(maxBars)} bars`)
  if (obj.flatten === 'zero_dte') parts.push('0DTE flatten')
  else if (obj.flatten === 'session_close' || obj.flatten_eod === true || obj.flatten_session_close === true) parts.push('flat at close')
  if (obj.signal_reversal === true) parts.push('signal reversal')
  if (obj.regime_exit === true) parts.push('regime exit')
  if (obj.event_exit && obj.event_exit !== 'none') parts.push(`event ${obj.event_exit}`)
  if (!parts.length) return formatParams(obj)
  return parts.join(' · ')
}

// --------------------------------------------------------------------- check formatting & normalization

export function formatCheckScalar(name, value) {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'string') return value
  const n = finiteNumber(value)
  if (n === null) return String(value)
  switch (name) {
    case 'net_positive_after_tax':
      return formatSignedMoney(n)
    case 'profit_factor':
      return formatProfitFactor(n)
    case 'max_drawdown':
      return formatPercent(n, 2)
    case 'min_trades':
      return String(Math.round(n))
    case 'walk_forward_folds':
      return n <= 1 && n >= 0 ? formatRatePercent(n) : formatNumber(n, 2)
    default:
      return formatNumber(n, 2)
  }
}

export function checkComparator(name) {
  switch (name) {
    case 'max_drawdown':
      return '≤'
    case 'net_positive_after_tax':
    case 'walk_forward_folds':
      return '>'
    default:
      return '≥'
  }
}

export function normalizeCheck(raw) {
  if (!raw || typeof raw !== 'object') return null
  const name = text(raw.name, 64)
  if (!name) return null
  const label = text(raw.label, 120) || CHECK_LABELS[name] || name.replaceAll('_', ' ')
  const ok = raw.ok === true
  const value = raw.value ?? null
  const threshold = raw.threshold ?? null
  const valueText = formatCheckScalar(name, value)
  const thresholdText = threshold === null || threshold === undefined || threshold === ''
    ? '—'
    : `${checkComparator(name)} ${formatCheckScalar(name, threshold)}`
  return {
    name,
    label,
    value,
    threshold,
    ok,
    statusText: ok ? 'Pass' : 'Fail',
    valueText,
    thresholdText,
    summary: `${label}: ${valueText} (bar ${thresholdText})`,
  }
}

export function summarizeChecks(checks) {
  const list = Array.isArray(checks) ? checks.filter(Boolean) : []
  const passing = list.filter(c => c.ok)
  const failing = list.filter(c => !c.ok)
  const total = list.length
  const headline = total === 0
    ? 'No validation checks reported'
    : failing.length === 0
      ? `All ${total} checks passed`
      : `${failing.length} of ${total} checks failed`
  return {
    total,
    passedCount: passing.length,
    failedCount: failing.length,
    passing,
    failing,
    allPassed: total > 0 && failing.length === 0,
    headline,
  }
}

// --------------------------------------------------------------------- scorecard & recommendations adapters

export function normalizePassBar(raw, fallback = DEFAULT_PASS_BAR) {
  const src = plainObject(raw)
  const numOr = (key) => {
    const n = finiteNumber(src[key])
    return n !== null ? n : fallback[key]
  }
  return {
    min_profit_factor: numOr('min_profit_factor'),
    max_drawdown_pct: numOr('max_drawdown_pct'),
    min_trades: Math.round(numOr('min_trades')),
    min_positive_fold_fraction: numOr('min_positive_fold_fraction'),
  }
}

export function normalizeScorecard(raw, fallback = {}) {
  const src = plainObject(raw)
  const rawMetrics = plainObject(src.metrics)
  const rawChecks = Array.isArray(src.checks) ? src.checks.map(normalizeCheck).filter(Boolean) : []
  rawChecks.sort((a, b) => {
    const ai = CHECK_ORDER.indexOf(a.name)
    const bi = CHECK_ORDER.indexOf(b.name)
    return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi)
  })
  const horizon = normalizeHorizon(src.horizon ?? fallback.horizon)
  const symbol = text(src.symbol ?? fallback.symbol, 24).toUpperCase()
  const strategy = text(src.strategy ?? fallback.strategy, 80)
  const interval = normalizeInterval(src.interval ?? fallback.interval, horizon)
  const checkSummary = summarizeChecks(rawChecks)
  const hasChecks = rawChecks.length > 0
  const contradictoryPass = hasChecks && src.passed === true && !checkSummary.allPassed
  const passed = hasChecks
    ? (src.passed === false ? false : checkSummary.allPassed)
    : typeof src.passed === 'boolean'
      ? src.passed
      : typeof fallback.defaultPassed === 'boolean'
        ? fallback.defaultPassed
        : false
  const taxRate = finiteNumber(src.tax_rate ?? fallback.taxRate) ?? DEFAULT_TAX_RATE
  const metrics = {
    net_pnl: finiteNumber(rawMetrics.net_pnl),
    net_pnl_after_tax: finiteNumber(rawMetrics.net_pnl_after_tax),
    tax: finiteNumber(rawMetrics.tax),
    return_pct: finiteNumber(rawMetrics.return_pct),
    profit_factor: rawMetrics.profit_factor === '∞' || rawMetrics.profit_factor === Infinity
      ? Infinity
      : finiteNumber(rawMetrics.profit_factor),
    max_drawdown_pct: finiteNumber(rawMetrics.max_drawdown_pct),
    trades: finiteNumber(rawMetrics.trades),
    win_rate: finiteNumber(rawMetrics.win_rate),
    expectancy_r: finiteNumber(rawMetrics.expectancy_r),
    sharpe: finiteNumber(rawMetrics.sharpe),
    sortino: finiteNumber(rawMetrics.sortino),
    cost_drag_pct: finiteNumber(rawMetrics.cost_drag_pct),
    folds_total: finiteNumber(rawMetrics.folds_total),
    folds_positive: finiteNumber(rawMetrics.folds_positive),
    trials: finiteNumber(rawMetrics.trials),
  }
  const periodObj = plainObject(src.period)
  const period = {
    start: text(periodObj.start, 40) || null,
    end: text(periodObj.end, 40) || null,
  }
  const notes = Array.isArray(src.notes)
    ? src.notes.map(n => text(String(n), 300)).filter(Boolean)
    : []
  if (contradictoryPass && !notes.includes(CONTRADICTORY_PASS_NOTE)) {
    notes.push(CONTRADICTORY_PASS_NOTE)
  }
  const autoEligible = src.auto_eligible ?? src.autoEligible
  const lines = value => (Array.isArray(value) ? value.map(n => text(String(n), 300)).filter(Boolean) : [])
  const scope = src.evidence_scope ?? src.evidenceScope
  return {
    symbol,
    horizon,
    strategy,
    // The full bar (pass bar, search hurdle and SPY comparison); null when the backend sent no verdict.
    autoEligible: typeof autoEligible === 'boolean' ? autoEligible : null,
    evidenceReasons: lines(src.evidence_reasons ?? src.evidenceReasons),
    evidenceWarnings: lines(src.evidence_warnings ?? src.evidenceWarnings),
    evidenceScope: scope && typeof scope === 'object' && !Array.isArray(scope) ? scope : null,
    params: plainObject(src.params ?? fallback.params),
    exitProfile: plainObject(src.exit_profile ?? src.exitProfile ?? fallback.exitProfile),
    interval,
    passed,
    checks: rawChecks,
    checkSummary,
    metrics,
    gate: normalizePassBar(src.gate, fallback.passBar ?? DEFAULT_PASS_BAR),
    taxRate,
    period,
    notes,
  }
}

const VERDICTS = Object.freeze({
  passed: Object.freeze({ key: 'passed', label: 'PASSED', short: 'PASS', mark: '✓' }),
  weak: Object.freeze({ key: 'weak', label: 'PASSES BASE BAR ONLY', short: 'BASE BAR ONLY', mark: '!' }),
  failed: Object.freeze({ key: 'failed', label: 'FAILED', short: 'FAIL', mark: '✗' }),
})

/** The one verdict every badge and the start gate use. "weak" passes the base bar but not the full one: automatic
 * selection never activates it and a fixed-strategy start needs an acknowledgement (recommend.evidence_of). */
export function scorecardVerdict(card) {
  if (!card?.passed) return VERDICTS.failed
  return card.autoEligible === false ? VERDICTS.weak : VERDICTS.passed
}

/** What the result tested: a rule on the stock that re-picks its settings each fold, next to how the published settings did. */
export function formatEvidenceScope(scope) {
  if (!scope || scope.scope !== 'rolling_rule') return ''
  const latest = plainObject(scope.published_variant)
  const [folds, net, trades, total] = [latest.folds, latest.net_pnl, latest.trades, scope.folds].map(finiteNumber)
  const base = 'Tested as a rolling rule on the stock: settings are re-picked in every fold. Options were not tested.'
  if (folds === null || net === null || total === null) return base
  return `${base} The published settings ran ${folds} of ${total} folds: ${formatSignedMoney(net)} before tax over ${trades ?? 0} trades.`
}

export function recommendationItemId(item) {
  const sym = text(item?.symbol, 24).toUpperCase() || 'ANY'
  const hor = normalizeHorizon(item?.horizon)
  const strat = text(item?.strategy, 80) || 'unknown'
  const interval = text(item?.interval, 16) || ''
  return `${hor}:${sym}:${strat}:${interval}`
}

export function normalizeRecommendationItem(raw, { defaultPassed = true, horizon: fallbackHorizon, passBar, taxRate } = {}) {
  if (!raw || typeof raw !== 'object') return null
  const rawScorecard = plainObject(raw.scorecard)
  const horizon = normalizeHorizon(raw.horizon ?? rawScorecard.horizon ?? fallbackHorizon)
  const symbol = text(raw.symbol ?? rawScorecard.symbol, 24).toUpperCase()
  const strategy = text(raw.strategy ?? rawScorecard.strategy, 80)
  if (!strategy) return null
  const params = plainObject(raw.params ?? rawScorecard.params)
  const exitProfile = plainObject(raw.exit_profile ?? raw.exitProfile ?? rawScorecard.exit_profile)
  const interval = normalizeInterval(raw.interval ?? rawScorecard.interval, horizon)
  const scorecard = normalizeScorecard(
    Object.keys(rawScorecard).length ? rawScorecard : raw,
    { symbol, horizon, strategy, params, exitProfile, interval, defaultPassed, passBar, taxRate },
  )
  const item = {
    symbol: symbol || scorecard.symbol,
    horizon,
    strategy,
    params,
    exitProfile,
    interval,
    scorecard,
  }
  return { ...item, id: recommendationItemId(item) }
}

export function unavailableRecommendations(horizon = DEFAULT_HORIZON, reason = 'Recommendations are not available yet.') {
  const normHorizon = normalizeHorizon(horizon)
  return {
    available: false,
    horizon: normHorizon,
    generatedAt: null,
    stale: false,
    passBar: { ...DEFAULT_PASS_BAR },
    taxRate: DEFAULT_TAX_RATE,
    nonePass: false,
    items: [],
    failing: [],
    unavailableReason: text(reason, 240) || 'Recommendations are not available yet.',
  }
}

export function normalizeRecommendationsPayload(raw, fallbackHorizon = DEFAULT_HORIZON) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return unavailableRecommendations(fallbackHorizon)
  }
  const horizon = normalizeHorizon(raw.horizon, normalizeHorizon(fallbackHorizon))
  const passBar = normalizePassBar(raw.pass_bar)
  const taxRate = finiteNumber(raw.tax_rate) ?? DEFAULT_TAX_RATE
  const rawItems = Array.isArray(raw.items) ? raw.items : []
  const rawFailing = Array.isArray(raw.failing) ? raw.failing : []
  const normalizedItems = rawItems
    .map(entry => normalizeRecommendationItem(entry, { defaultPassed: true, horizon, passBar, taxRate }))
    .filter(Boolean)
  // Primary items must only contain passing strategies; any item with passed === false goes into failing.
  const items = normalizedItems.filter(entry => entry.scorecard.passed)
  const demoted = normalizedItems.filter(entry => !entry.scorecard.passed)
  const failing = [
    ...demoted,
    ...rawFailing
      .map(entry => normalizeRecommendationItem(entry, { defaultPassed: false, horizon, passBar, taxRate }))
      .filter(Boolean),
  ]
  const nonePass = raw.none_pass === true || items.length === 0
  return {
    available: true,
    horizon,
    generatedAt: safeIso(raw.generated_at),
    stale: raw.stale === true,
    passBar,
    taxRate,
    nonePass,
    items,
    failing,
    unavailableReason: '',
  }
}

export function buildRecommendationsUrl(horizon, symbol = '') {
  const params = new URLSearchParams()
  if (horizon) params.set('horizon', normalizeHorizon(horizon))
  const cleanSymbol = text(symbol, 24).toUpperCase()
  if (cleanSymbol) params.set('symbol', cleanSymbol)
  const qs = params.toString()
  return qs ? `${RECOMMENDATIONS_URL}?${qs}` : RECOMMENDATIONS_URL
}

/**
 * Fetch GET /api/recommendations defensively.
 * HTTP 404/501 or network errors return a calm unavailable state (never throws).
 */
export async function fetchRecommendations(
  { horizon = DEFAULT_HORIZON, symbol = '' } = {},
  fetchImpl = globalThis.fetch,
  { signal } = {},
) {
  const normHorizon = normalizeHorizon(horizon)
  if (typeof fetchImpl !== 'function') {
    return unavailableRecommendations(normHorizon)
  }
  try {
    const response = await fetchImpl(buildRecommendationsUrl(normHorizon, symbol), { cache: 'no-store', signal })
    if (response.status === 404 || response.status === 501) {
      return unavailableRecommendations(normHorizon, 'Recommendations are not available yet.')
    }
    if (!response.ok) {
      return unavailableRecommendations(normHorizon, `Recommendations are not available yet (HTTP ${response.status}).`)
    }
    const data = await response.json()
    return normalizeRecommendationsPayload(data, normHorizon)
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    return unavailableRecommendations(normHorizon, 'Recommendations are not available yet.')
  }
}

export async function triggerRecommendationsRefresh(
  { horizon = DEFAULT_HORIZON, symbol = '' } = {},
  fetchImpl = globalThis.fetch,
  { signal } = {},
) {
  if (typeof fetchImpl !== 'function') {
    return { ok: false, unavailable: true, jobId: null, error: 'Recommendations are not available yet.' }
  }
  const body = { horizon: normalizeHorizon(horizon) }
  const cleanSymbol = text(symbol, 24).toUpperCase()
  if (cleanSymbol) body.symbol = cleanSymbol
  try {
    const response = await fetchImpl(RECOMMENDATIONS_REFRESH_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      cache: 'no-store',
      signal,
    })
    if (response.status === 404 || response.status === 501) {
      return { ok: false, unavailable: true, jobId: null, error: 'Recommendations are not available yet.' }
    }
    let data = null
    try { data = await response.json() } catch { data = null }
    if (!response.ok) {
      const detail = typeof data?.detail === 'string' ? data.detail : `Refresh failed (HTTP ${response.status}).`
      return { ok: false, unavailable: false, jobId: null, error: detail }
    }
    const jobId = text(data?.job_id ?? data?.id, 120)
    if (!jobId) {
      return { ok: false, unavailable: false, jobId: null, error: 'Refresh did not return a job ID.' }
    }
    return { ok: true, unavailable: false, jobId, error: '' }
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    return { ok: false, unavailable: true, jobId: null, error: 'Recommendations are not available yet.' }
  }
}

export async function pollRecommendationJob(
  jobId,
  fetchImpl = globalThis.fetch,
  { intervalMs = 1000, timeoutMs = 180_000, wait, now = Date.now, signal, onProgress } = {},
) {
  const sleep = wait ?? (ms => new Promise((resolve, reject) => {
    const timer = setTimeout(resolve, ms)
    if (signal) {
      signal.addEventListener('abort', () => {
        clearTimeout(timer)
        reject(new DOMException('Aborted', 'AbortError'))
      }, { once: true })
    }
  }))
  let deadline = now() + timeoutMs
  let lastDone = -1
  for (;;) {
    if (signal?.aborted) throw new DOMException('Aborted', 'AbortError')
    const response = await fetchImpl(`${RECOMMENDATIONS_JOB_URL}/${encodeURIComponent(jobId)}`, {
      cache: 'no-store',
      signal,
    })
    if (!response.ok) {
      let detail = `Job status check failed (HTTP ${response.status}).`
      try {
        const body = await response.json()
        if (typeof body?.detail === 'string') detail = body.detail
      } catch { /* ignore */ }
      throw new Error(detail)
    }
    const job = await response.json()
    if (typeof onProgress === 'function') {
      try { onProgress(job) } catch { /* ignore observer errors */ }
    }
    const done = Number(job?.progress?.done)
    if (Number.isFinite(done) && done > lastDone) {
      lastDone = done
      deadline = now() + timeoutMs
    }
    const status = text(job?.status, 32).toLowerCase()
    if (status === 'done' || status === 'completed' || status === 'succeeded') return job
    if (status === 'error' || status === 'failed') {
      throw new Error(text(job?.error ?? job?.detail, 300) || 'Recommendation refresh failed.')
    }
    if (now() >= deadline) {
      throw new Error('Recommendation refresh is still running. Check back shortly.')
    }
    await sleep(intervalMs)
  }
}

// --------------------------------------------------------------------- strategy gate settings

export function unavailableStrategyGate(reason = 'Pass-bar settings are not available on this backend yet.') {
  return {
    available: false,
    values: { ...DEFAULT_PASS_BAR, tax_rate: DEFAULT_TAX_RATE },
    defaults: { ...DEFAULT_PASS_BAR, tax_rate: DEFAULT_TAX_RATE },
    unavailableReason: reason,
  }
}

export function normalizeStrategyGate(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return unavailableStrategyGate()
  }
  const rawDefaults = plainObject(raw.defaults)
  const defaultPassBarSrc = Object.keys(plainObject(rawDefaults.pass_bar)).length
    ? rawDefaults.pass_bar
    : rawDefaults
  const defaultsPassBar = normalizePassBar(defaultPassBarSrc, DEFAULT_PASS_BAR)
  const defaultTaxRate = finiteNumber(rawDefaults.tax_rate) ?? DEFAULT_TAX_RATE
  const defaults = { ...defaultsPassBar, tax_rate: defaultTaxRate }

  const passBarSrc = Object.keys(plainObject(raw.pass_bar)).length ? raw.pass_bar : raw
  const passBar = normalizePassBar(passBarSrc, defaultsPassBar)
  const taxRate = finiteNumber(raw.tax_rate) ?? defaultTaxRate
  return {
    available: true,
    values: { ...passBar, tax_rate: taxRate },
    defaults,
    unavailableReason: '',
  }
}

export function validateStrategyGate(values) {
  const src = plainObject(values)
  const errors = {}
  for (const field of GATE_FIELDS) {
    const raw = src[field.key]
    if (raw === '' || raw === null || raw === undefined) {
      errors[field.key] = 'Enter a number.'
      continue
    }
    const n = Number(raw)
    if (!Number.isFinite(n)) {
      errors[field.key] = 'Enter a valid number.'
      continue
    }
    if (field.integer && !Number.isInteger(n)) {
      errors[field.key] = 'Enter a whole number.'
      continue
    }
    if (n < field.min) {
      errors[field.key] = `Must be at least ${field.min}.`
      continue
    }
    if (n > field.max) {
      errors[field.key] = `Must be at most ${field.max}.`
    }
  }
  return { valid: Object.keys(errors).length === 0, errors }
}

export function buildStrategyGatePayload(values) {
  const src = plainObject(values)
  return {
    pass_bar: {
      min_profit_factor: Number(src.min_profit_factor),
      max_drawdown_pct: Number(src.max_drawdown_pct),
      min_trades: Math.round(Number(src.min_trades)),
      min_positive_fold_fraction: Number(src.min_positive_fold_fraction),
    },
    tax_rate: Number(src.tax_rate),
  }
}

export function isStrategyGateDefault(values, defaults = { ...DEFAULT_PASS_BAR, tax_rate: DEFAULT_TAX_RATE }) {
  const src = plainObject(values)
  const ref = plainObject(defaults)
  return GATE_FIELDS.every(({ key }) => {
    const a = finiteNumber(src[key])
    const b = finiteNumber(ref[key])
    if (a === null || b === null) return false
    return Math.abs(a - b) <= 1e-9
  })
}

export async function fetchStrategyGate(fetchImpl = globalThis.fetch, { signal } = {}) {
  if (typeof fetchImpl !== 'function') return unavailableStrategyGate()
  try {
    const response = await fetchImpl(STRATEGY_GATE_URL, { cache: 'no-store', signal })
    if (response.status === 404 || response.status === 501) {
      return unavailableStrategyGate()
    }
    if (!response.ok) {
      return unavailableStrategyGate(`Pass-bar settings unavailable (HTTP ${response.status}).`)
    }
    const data = await response.json()
    return normalizeStrategyGate(data)
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    return unavailableStrategyGate()
  }
}

export async function saveStrategyGate(values, fetchImpl = globalThis.fetch, { signal } = {}) {
  const check = validateStrategyGate(values)
  if (!check.valid) {
    return { ok: false, unavailable: false, gate: null, errors: check.errors, error: 'Fix invalid pass-bar values.' }
  }
  if (typeof fetchImpl !== 'function') {
    return { ok: false, unavailable: true, gate: null, errors: {}, error: 'Pass-bar settings are not available on this backend yet.' }
  }
  try {
    const response = await fetchImpl(STRATEGY_GATE_URL, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(buildStrategyGatePayload(values)),
      cache: 'no-store',
      signal,
    })
    if (response.status === 404 || response.status === 501) {
      return { ok: false, unavailable: true, gate: null, errors: {}, error: 'Pass-bar settings are not available on this backend yet.' }
    }
    let data = null
    try { data = await response.json() } catch { data = null }
    if (!response.ok) {
      const detail = typeof data?.detail === 'string' ? data.detail : `Could not save pass bar (HTTP ${response.status}).`
      return { ok: false, unavailable: false, gate: null, errors: {}, error: detail }
    }
    return { ok: true, unavailable: false, gate: normalizeStrategyGate(data), errors: {}, error: '' }
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    return { ok: false, unavailable: true, gate: null, errors: {}, error: 'Pass-bar settings are not available on this backend yet.' }
  }
}

// --------------------------------------------------------------------- automation integration & Start gating

export function currentStrategyName(mode, combined) {
  const comb = text(combined, 80)
  if (comb) return comb
  return text(mode, 40) || 'sma'
}

/**
 * Map a recommendation item onto AutomationDesk form fields.
 * Built-in modes select their native mode; all other strategies use the combined slot.
 */
export function applyRecommendationToSelection(item, riskDefaults = {}) {
  const strategy = text(item?.strategy, 80)
  const uiStrategy = normalizeStrategyAlias(strategy, { toUiMode: true })
  const lower = uiStrategy.toLowerCase()
  const isBuiltin = BUILTIN_ID_SET.has(lower)
  const mode = isBuiltin ? lower : COMBINED_BASE_MODE
  const combined = isBuiltin ? '' : strategy
  const choice = combined ? COMBINED_PREFIX + combined : mode
  const horizon = normalizeHorizon(item?.horizon)
  const interval = normalizeInterval(item?.interval, horizon)
  const params = unwrapParams(item?.params)
  const exitProfile = plainObject(item?.exitProfile ?? item?.exit_profile)

  const shortVal = finiteNumber(params.short ?? params.fast ?? params.sma_short ?? params.ema_short)
  const longVal = finiteNumber(params.long ?? params.slow ?? params.sma_long ?? params.ema_long)
  const short = shortVal !== null && shortVal >= 1 ? Math.round(shortVal) : (mode === 'ema' ? 9 : 2)
  const long = longVal !== null && longVal > short ? Math.round(longVal) : (mode === 'ema' ? 21 : Math.max(3, short + 1))

  // Copy any overlapping numeric/boolean exit keys into risk overrides when the backend recognizes them.
  const riskUpdates = {}
  const defaults = plainObject(riskDefaults)
  for (const [key, value] of Object.entries(exitProfile)) {
    if (!(key in defaults)) continue
    if (typeof defaults[key] === 'boolean' && typeof value === 'boolean') riskUpdates[key] = value
    else if (typeof defaults[key] === 'number' && finiteNumber(value) !== null) riskUpdates[key] = Number(value)
  }

  return {
    choice,
    mode,
    combined,
    short,
    long,
    horizon,
    interval,
    params: { ...params },
    exitProfile: { ...exitProfile },
    riskUpdates,
  }
}

/**
 * Match the active AutomationDesk selection against available recommendations.
 * Uses strategy aliasing (ema_cross <-> ema, sma_cross <-> sma).
 * Checks exact interval matches across BOTH passing and failing lists first so
 * a passing card for another interval can never override a failing exact-interval config.
 */
export function findMatchingRecommendation(recommendations, { selectedItem, mode, combined, symbol, interval, horizon } = {}) {
  if (!recommendations?.available) return null
  const strategyKey = normalizeStrategyAlias(currentStrategyName(mode, combined))
  const cleanSymbol = text(symbol, 24).toUpperCase()
  const cleanInterval = text(interval, 16).toLowerCase()
  const cleanHorizon = horizon ? normalizeHorizon(horizon) : recommendations.horizon

  const matches = (entry, requireInterval = false) => {
    if (!entry || normalizeStrategyAlias(entry.strategy) !== strategyKey) return false
    if (cleanHorizon && entry.horizon !== cleanHorizon) return false
    if (cleanSymbol && entry.symbol && entry.symbol.toUpperCase() !== cleanSymbol) return false
    if (requireInterval && cleanInterval && entry.interval.toLowerCase() !== cleanInterval) return false
    return true
  }

  const allPassing = Array.isArray(recommendations.items) ? recommendations.items : []
  const allFailing = Array.isArray(recommendations.failing) ? recommendations.failing : []

  // 1. Exact interval match across BOTH passing and failing lists first.
  const exactPassing = allPassing.filter(item => matches(item, true))
  const exactFailing = allFailing.filter(item => matches(item, true))
  if (exactPassing.length || exactFailing.length) {
    if (selectedItem) {
      const selPass = exactPassing.find(item => item.id === selectedItem.id)
      if (selPass) return selPass
    }
    if (exactPassing.length) return exactPassing[0]
    if (selectedItem) {
      const selFail = exactFailing.find(item => item.id === selectedItem.id)
      if (selFail) return selFail
    }
    return exactFailing[0]
  }

  // 2. Only when no exact-interval card exists in either list, check cross-interval fallback.
  return (
    allPassing.find(item => matches(item, false)) ??
    allFailing.find(item => matches(item, false)) ??
    null
  )
}

function payloadHasEvidence(payload) {
  return Boolean(payload?.available && ((payload.items?.length ?? 0) > 0 || (payload.failing?.length ?? 0) > 0))
}

/**
 * Pure gate evaluation for AutomationDesk's Start button and failing-strategy banner.
 *
 * - When recommendations are unavailable (404 / network error):
 *   calmly degrade — do NOT show the failing banner and do NOT block Start
 *   (so existing SmokeTest and pre-Wave-7 backends keep working).
 * - While loading:
 *   once the recommendations endpoint is known to be available, fail closed (`canStart = false`)
 *   unless the selected strategy has no evidence at all AND the endpoint reported none.
 * - When recommendations are available:
 *   evaluates every symbol in `symbols` (or `symbol`); requires confirmation if any symbol
 *   failed or lacks a passing scorecard, naming which symbol(s).
 */
export function evaluateStartGate({
  loading = false,
  recommendations = null,
  recommendationsBySymbol = null,
  endpointAvailable = null,
  selectedItem = null,
  mode = 'sma',
  combined = '',
  symbol = '',
  symbols = null,
  interval = '1m',
  horizon = DEFAULT_HORIZON,
  acknowledged = false,
} = {}) {
  const bySymbol = plainObject(recommendationsBySymbol)
  const extraPayloads = Object.values(bySymbol)
  const knownAvailable = endpointAvailable === true
    || Boolean(recommendations?.available)
    || extraPayloads.some(p => p?.available)

  if (loading) {
    const hasEvidence = Boolean(selectedItem?.scorecard)
      || payloadHasEvidence(recommendations)
      || extraPayloads.some(payloadHasEvidence)
    const canStartWhileLoading = !knownAvailable || !hasEvidence
    return {
      status: 'loading',
      showFailingBanner: false,
      requiresAcknowledgement: false,
      canStart: canStartWhileLoading,
      gateAcknowledgedForPayload: false,
      bannerTitle: '',
      bannerReason: canStartWhileLoading ? '' : 'Checking strategy validation…',
      failingChecks: [],
      scorecard: null,
      unpassedSymbols: [],
    }
  }

  if (!knownAvailable) {
    return {
      status: 'unavailable',
      showFailingBanner: false,
      requiresAcknowledgement: false,
      canStart: true,
      gateAcknowledgedForPayload: false,
      bannerTitle: '',
      bannerReason: '',
      failingChecks: [],
      scorecard: null,
      unpassedSymbols: [],
    }
  }

  const rawList = Array.isArray(symbols) && symbols.length
    ? symbols
    : (symbol ? [symbol] : [])
  const symbolList = [...new Set(rawList.map(s => text(s, 24).toUpperCase()).filter(Boolean))]
  const strategy = currentStrategyName(mode, combined)
  const horizonInfo = getHorizon(horizon)
  const ack = acknowledged === true

  const evalSingle = (sym) => {
    const rec = (sym && bySymbol[sym]) ? bySymbol[sym] : recommendations
    if (!rec?.available) {
      return { symbol: sym, status: 'unavailable', matched: null, failingChecks: [] }
    }
    const matched = findMatchingRecommendation(rec, {
      selectedItem,
      mode,
      combined,
      symbol: sym,
      interval,
      horizon,
    })
    const verdict = matched?.scorecard ? scorecardVerdict(matched.scorecard).key : ''
    if (verdict === 'passed' || verdict === 'weak') {
      return { symbol: sym, status: verdict, matched, failingChecks: [] }
    }
    if (matched?.scorecard) {
      return {
        symbol: sym,
        status: 'failed',
        matched,
        failingChecks: matched.scorecard.checks.filter(c => !c.ok),
      }
    }
    return { symbol: sym, status: 'unvalidated', matched: null, failingChecks: [] }
  }

  if (symbolList.length <= 1) {
    const sym = symbolList[0] || ''
    const res = evalSingle(sym)
    if (res.status === 'unavailable') {
      return {
        status: 'unavailable',
        showFailingBanner: false,
        requiresAcknowledgement: false,
        canStart: true,
        gateAcknowledgedForPayload: false,
        bannerTitle: '',
        bannerReason: '',
        failingChecks: [],
        scorecard: null,
        unpassedSymbols: [],
      }
    }
    if (res.status === 'passed') {
      return {
        status: 'passed',
        showFailingBanner: false,
        requiresAcknowledgement: false,
        canStart: true,
        gateAcknowledgedForPayload: false,
        bannerTitle: '',
        bannerReason: '',
        failingChecks: [],
        scorecard: res.matched.scorecard,
        unpassedSymbols: [],
      }
    }
    if (res.status === 'weak') {
      return {
        status: 'weak',
        showFailingBanner: true,
        requiresAcknowledgement: true,
        canStart: ack,
        gateAcknowledgedForPayload: ack,
        bannerTitle: 'This strategy passes the base bar only',
        bannerReason: `${strategy} on ${res.matched.symbol || sym || 'this symbol'} (${horizonInfo.label}): `
          + (res.matched.scorecard.evidenceReasons.join(' ') || 'it does not pass the full validation bar.'),
        failingChecks: [],
        scorecard: res.matched.scorecard,
        unpassedSymbols: sym ? [sym] : [],
      }
    }
    if (res.status === 'failed') {
      return {
        status: 'failed',
        showFailingBanner: true,
        requiresAcknowledgement: true,
        canStart: ack,
        gateAcknowledgedForPayload: ack,
        bannerTitle: 'This strategy did not pass the validation bar',
        bannerReason: res.failingChecks.length
          ? `${strategy} failed ${res.failingChecks.length} validation ${res.failingChecks.length === 1 ? 'check' : 'checks'} for ${res.matched.symbol || sym || 'this symbol'} (${horizonInfo.label}).`
          : `${strategy} did not pass the ${horizonInfo.label.toLowerCase()} validation bar.`,
        failingChecks: res.failingChecks,
        scorecard: res.matched.scorecard,
        unpassedSymbols: sym ? [sym] : [],
      }
    }
    return {
      status: 'unvalidated',
      showFailingBanner: true,
      requiresAcknowledgement: true,
      canStart: ack,
      gateAcknowledgedForPayload: ack,
      bannerTitle: 'This strategy did not pass the validation bar',
      bannerReason: `No passing validation scorecard exists for ${strategy}${sym ? ` on ${sym}` : ''} (${horizonInfo.label} horizon).`,
      failingChecks: [],
      scorecard: null,
      unpassedSymbols: sym ? [sym] : [],
    }
  }

  // Multi-symbol evaluation: every ticker must have a passing scorecard.
  const results = symbolList.map(evalSingle)
  if (results.every(r => r.status === 'unavailable')) {
    return {
      status: 'unavailable',
      showFailingBanner: false,
      requiresAcknowledgement: false,
      canStart: true,
      gateAcknowledgedForPayload: false,
      bannerTitle: '',
      bannerReason: '',
      failingChecks: [],
      scorecard: null,
      unpassedSymbols: [],
    }
  }

  const failedResults = results.filter(r => r.status === 'failed')
  const weakResults = results.filter(r => r.status === 'weak')
  const unvalidatedResults = results.filter(r => r.status === 'unvalidated' || r.status === 'unavailable')
  const unpassedSymbols = results.filter(r => r.status !== 'passed').map(r => r.symbol)

  if (!unpassedSymbols.length) {
    return {
      status: 'passed',
      showFailingBanner: false,
      requiresAcknowledgement: false,
      canStart: true,
      gateAcknowledgedForPayload: false,
      bannerTitle: '',
      bannerReason: '',
      failingChecks: [],
      scorecard: results[0].matched?.scorecard ?? null,
      unpassedSymbols: [],
    }
  }

  const failedSymbols = failedResults.map(r => r.symbol)
  const unvalidatedSymbols = unvalidatedResults.map(r => r.symbol)
  let bannerReason
  if (failedSymbols.length && unvalidatedSymbols.length) {
    bannerReason = `${strategy} (${horizonInfo.label}): failed validation for ${failedSymbols.join(', ')}; no passing scorecard for ${unvalidatedSymbols.join(', ')}.`
  } else if (failedSymbols.length) {
    bannerReason = `${strategy} failed validation for ${failedSymbols.join(', ')} (${horizonInfo.label} horizon).`
  } else {
    bannerReason = `No passing validation scorecard exists for ${strategy} on ${unvalidatedSymbols.join(', ')} (${horizonInfo.label} horizon).`
  }

  if (weakResults.length) {
    const weak = `${strategy} passes the base bar only for ${weakResults.map(r => r.symbol).join(', ')} (${horizonInfo.label} horizon).`
    bannerReason = failedSymbols.length || unvalidatedSymbols.length ? `${bannerReason} ${weak}` : weak
  }

  const failingChecks = failedResults.flatMap(r =>
    r.failingChecks.map(check => ({ ...check, symbol: r.symbol })),
  )

  return {
    status: failedResults.length ? 'failed' : unvalidatedResults.length ? 'unvalidated' : 'weak',
    showFailingBanner: true,
    requiresAcknowledgement: true,
    canStart: ack,
    gateAcknowledgedForPayload: ack,
    bannerTitle: 'This strategy did not pass the validation bar',
    bannerReason,
    failingChecks,
    scorecard: (failedResults[0] ?? weakResults[0])?.matched?.scorecard ?? null,
    unpassedSymbols,
  }
}

// --------------------------------------------------------------------- Backtest comparison view helpers

export function buildComparisonRows(payloadsByHorizon, { horizon = 'all', symbol = 'all', includeFailing = true, sortBy = 'net_after_tax' } = {}) {
  const list = Array.isArray(payloadsByHorizon)
    ? payloadsByHorizon
    : Object.values(plainObject(payloadsByHorizon))
  const rows = []
  const seen = new Set()

  for (const payload of list) {
    if (!payload?.available) continue
    const entries = includeFailing
      ? [...(payload.items ?? []), ...(payload.failing ?? [])]
      : [...(payload.items ?? [])]
    for (const item of entries) {
      if (!item?.scorecard) continue
      const rowHorizon = normalizeHorizon(item.horizon ?? payload.horizon)
      const rowSymbol = text(item.symbol ?? item.scorecard.symbol, 24).toUpperCase()
      if (horizon !== 'all' && rowHorizon !== normalizeHorizon(horizon)) continue
      if (symbol !== 'all' && rowSymbol !== text(symbol, 24).toUpperCase()) continue
      const key = `${item.id}:${item.scorecard.passed ? 'P' : 'F'}`
      if (seen.has(key)) continue
      seen.add(key)

      const m = item.scorecard.metrics
      const foldsPos = m.folds_positive
      const foldsTot = m.folds_total
      const foldsFraction = foldsPos !== null && foldsTot !== null && foldsTot > 0 ? foldsPos / foldsTot : null
      rows.push({
        id: key,
        symbol: rowSymbol || '—',
        horizon: rowHorizon,
        horizonLabel: getHorizon(rowHorizon).label,
        strategy: item.strategy,
        interval: item.interval,
        passed: item.scorecard.passed,
        verdict: scorecardVerdict(item.scorecard),
        netAfterTax: m.net_pnl_after_tax,
        netAfterTaxText: formatSignedMoney(m.net_pnl_after_tax),
        netTone: metricTone(m.net_pnl_after_tax),
        profitFactor: m.profit_factor,
        profitFactorText: formatProfitFactor(m.profit_factor),
        maxDrawdownPct: m.max_drawdown_pct,
        maxDrawdownText: formatPercent(m.max_drawdown_pct, 2),
        trades: m.trades,
        tradesText: m.trades === null ? '—' : String(Math.round(m.trades)),
        foldsPositive: foldsPos,
        foldsTotal: foldsTot,
        foldsFraction,
        foldsText: formatFolds(foldsPos, foldsTot),
        taxRate: item.scorecard.taxRate,
        scorecard: item.scorecard,
      })
    }
  }

  const numDesc = (a, b) => {
    if (a === null && b === null) return 0
    if (a === null) return 1
    if (b === null) return -1
    return b - a
  }
  const numAsc = (a, b) => {
    if (a === null && b === null) return 0
    if (a === null) return 1
    if (b === null) return -1
    return a - b
  }

  rows.sort((a, b) => {
    if (sortBy === 'profit_factor') return numDesc(a.profitFactor, b.profitFactor) || numDesc(a.netAfterTax, b.netAfterTax)
    if (sortBy === 'drawdown') return numAsc(a.maxDrawdownPct, b.maxDrawdownPct) || numDesc(a.netAfterTax, b.netAfterTax)
    if (sortBy === 'trades') return numDesc(a.trades, b.trades) || numDesc(a.netAfterTax, b.netAfterTax)
    if (sortBy === 'symbol') return a.symbol.localeCompare(b.symbol) || a.horizon.localeCompare(b.horizon)
    // Default: full bar first, then base bar only, then failing; inside each the highest net after tax
    const order = ['passed', 'weak', 'failed']
    const byVerdict = order.indexOf(a.verdict.key) - order.indexOf(b.verdict.key)
    if (byVerdict) return byVerdict
    return numDesc(a.netAfterTax, b.netAfterTax) || numDesc(a.profitFactor, b.profitFactor)
  })

  return rows
}

export function extractComparisonSymbols(payloadsByHorizon) {
  const list = Array.isArray(payloadsByHorizon)
    ? payloadsByHorizon
    : Object.values(plainObject(payloadsByHorizon))
  const set = new Set()
  for (const payload of list) {
    if (!payload?.available) continue
    for (const item of [...(payload.items ?? []), ...(payload.failing ?? [])]) {
      const sym = text(item?.symbol ?? item?.scorecard?.symbol, 24).toUpperCase()
      if (sym) set.add(sym)
    }
  }
  return [...set].sort()
}
