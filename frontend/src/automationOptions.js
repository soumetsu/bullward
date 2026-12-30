import { normalizeUniverseCatalog } from './universe.js'

/**
 * Display and request-shaping helpers for the Paper Trade automation desk.
 *
 * Pure functions only. Signal evaluation, gates, sizing and exits all run in
 * the backend engine; these helpers format its state and build the start
 * request (strategy, news_mode, supervisor, risk_overrides). Quantities are risk-based and
 * computed by the backend; the page never sends a share count.
 */

/**
 * Internal keys of the fixed live modes. The desk no longer offers a strategy choice (Prompt 78 E: strategies are
 * selected per ticker by the backend), but scorecard aliases and restored earlier runs still map onto these keys.
 */
export const BUILTIN_MODES = Object.freeze([
  { id: 'sma', name: 'SMA crossover', help: 'Buy when the short average crosses above the long average. Sell on the reverse crossing.' },
  { id: 'ema', name: 'EMA crossover', help: 'Buy when the short EMA crosses above the long EMA. Sell on the reverse crossing.' },
  { id: 'rsi', name: 'RSI', help: 'Relative strength momentum signal.' },
  { id: 'macd', name: 'MACD', help: 'MACD crossover signal.' },
  { id: 'openai', name: 'AI-reviewed SMA crossover (earlier runs)', help: 'Earlier runs: an AI analyst and reviewer checked the SMA crossover and the account.' },
])

const MODE_ALIASES = { ai: 'openai', openai: 'openai', sma: 'sma', ema: 'ema', rsi: 'rsi', macd: 'macd' }
export const COMBINED_PREFIX = 'combined:'
/** Combined server strategies are deterministic; they run under the no-model SMA mode slot. */
export const COMBINED_BASE_MODE = 'sma'
export const HIGH_RISK_INTRADAY_STRATEGY = 'high-risk-intraday-v1'

export const FALLBACK_HIGH_RISK_INTRADAY = Object.freeze({
  strategy: HIGH_RISK_INTRADAY_STRATEGY,
  defaultTier: 'very_high',
  defaultInterval: '15m',
  intervals: ['1m', '5m', '15m', '1h'],
  tiers: [
    {
      id: 'high', label: 'High Risk',
      summary: '3% risk/trade (3.75% on confluence), 35% max position, 8 open max, 18% stop-risk cap, 8% daily loss limit.',
      risk_pct: 0.03, confluence_boost: 1.25, max_confluence_risk_pct: 0.04,
      max_position_pct: 0.35, max_positions: 8, max_open_stop_risk: 0.18,
      daily_loss_limit: 0.08, reentry_cooldown_minutes: 2, cluster_cap: 4,
    },
    {
      id: 'very_high', label: 'Very High Risk',
      summary: '5% risk/trade (6.5% on confluence), 50% max position, 12 open max, 30% stop-risk cap, 15% daily loss limit.',
      risk_pct: 0.05, confluence_boost: 1.30, max_confluence_risk_pct: 0.065,
      max_position_pct: 0.50, max_positions: 12, max_open_stop_risk: 0.30,
      daily_loss_limit: 0.15, reentry_cooldown_minutes: 1, cluster_cap: 6,
    },
    {
      id: 'max_risk', label: 'Max Risk',
      summary: '8% risk/trade (10% on confluence), 75% max position, 15 open max, 45% stop-risk cap, 25% daily loss limit.',
      risk_pct: 0.08, confluence_boost: 1.25, max_confluence_risk_pct: 0.10,
      max_position_pct: 0.75, max_positions: 15, max_open_stop_risk: 0.45,
      daily_loss_limit: 0.25, reentry_cooldown_minutes: 1, cluster_cap: 8,
    },
  ],
  strategies: [
    { id: 'open_dip_reclaim', label: 'Opening Dip & VWAP Reclaim', style: 'liquidity_reversal',
      description: 'Buys morning washouts below session VWAP that reclaim VWAP on a bullish close (09:35-12:00 ET).' },
    { id: 'gap_and_go', label: 'Gap & Go Pullback', style: 'catalyst_momentum',
      description: 'Rides overnight gap-up leaders (+0.4% to +5%) after a controlled pullback into VWAP/EMA9 support (09:45-12:00 ET).' },
    { id: 'squeeze_breakout', label: 'Volatility Squeeze Breakout', style: 'volatility_expansion',
      description: 'Triggers on single-bar volume breakouts out of Bollinger-inside-Keltner compression coils (10:00-14:45 ET).' },
    { id: 'vwap_trend_pullback', label: 'VWAP Trend-Day Pullback', style: 'intraday_trend',
      description: 'Enters trend-aligned pullbacks to EMA20/VWAP on green trend days with stacked EMAs (10:00-14:45 ET).' },
    { id: 'ibs_flush_snapback', label: 'IBS Exhaustion Snapback', style: 'mean_reversion',
      description: 'Scalps 3+ bar down-streaks with deep RSI(2) and low Internal Bar Strength above the intraday trend filter (09:50-14:45 ET).' },
  ],
})

function normalizeHighRiskIntraday(raw) {
  if (!raw || typeof raw !== 'object') {
    return {
      ...FALLBACK_HIGH_RISK_INTRADAY,
      intervals: [...FALLBACK_HIGH_RISK_INTRADAY.intervals],
      tiers: FALLBACK_HIGH_RISK_INTRADAY.tiers.map(t => ({ ...t })),
      strategies: FALLBACK_HIGH_RISK_INTRADAY.strategies.map(s => ({ ...s })),
    }
  }
  const intervals = Array.isArray(raw.intervals)
    ? [...new Set(raw.intervals.map(v => typeof v === 'string' ? v.trim().toLowerCase() : '').filter(v => INTERVAL_SET.has(v)))]
    : []
  const tiers = (Array.isArray(raw.tiers) ? raw.tiers : [])
    .filter(t => t && typeof t === 'object' && text(t.id, 32))
    .map(t => ({
      id: text(t.id, 32).toLowerCase(),
      label: text(t.label, 60) || text(t.id, 32),
      summary: text(t.summary, 280),
      risk_pct: Number(t.risk_pct) || 0.05,
      confluence_boost: Number(t.confluence_boost) || 1.25,
      max_confluence_risk_pct: Number(t.max_confluence_risk_pct) || 0.065,
      max_position_pct: Number(t.max_position_pct) || 0.5,
      max_positions: Number(t.max_positions) || 12,
      max_open_stop_risk: Number(t.max_open_stop_risk) || 0.3,
      daily_loss_limit: Number(t.daily_loss_limit) || 0.15,
      reentry_cooldown_minutes: Number(t.reentry_cooldown_minutes) || 1,
      cluster_cap: Number(t.cluster_cap) || 6,
    }))
  const strategies = (Array.isArray(raw.strategies) ? raw.strategies : [])
    .filter(s => s && typeof s === 'object' && text(s.id, 40))
    .map(s => ({
      id: text(s.id, 40).toLowerCase(),
      label: text(s.label, 80) || text(s.id, 40),
      style: text(s.style, 40),
      description: text(s.description, 300),
    }))
  const resolvedTiers = tiers.length ? tiers : FALLBACK_HIGH_RISK_INTRADAY.tiers.map(t => ({ ...t }))
  const resolvedStrategies = strategies.length ? strategies : FALLBACK_HIGH_RISK_INTRADAY.strategies.map(s => ({ ...s }))
  const resolvedIntervals = intervals.length ? intervals : [...FALLBACK_HIGH_RISK_INTRADAY.intervals]
  const rawTier = text(raw.default_tier, 32).toLowerCase()
  const defaultTier = resolvedTiers.some(t => t.id === rawTier) ? rawTier : resolvedTiers[0].id
  const rawInterval = text(raw.default_interval, 8).toLowerCase()
  const defaultInterval = resolvedIntervals.includes(rawInterval) ? rawInterval : '15m'
  return {
    strategy: text(raw.strategy, 40) || HIGH_RISK_INTRADAY_STRATEGY,
    defaultTier,
    defaultInterval,
    intervals: resolvedIntervals,
    tiers: resolvedTiers,
    strategies: resolvedStrategies,
  }
}

export const AUTOMATION_INTERVALS = Object.freeze([
  { value: '1m', label: '1 minute' },
  { value: '5m', label: '5 minutes' },
  { value: '15m', label: '15 minutes' },
  { value: '1h', label: '1 hour' },
])
const INTERVAL_SET = new Set(AUTOMATION_INTERVALS.map(item => item.value))

export function normalizeAutomationInterval(value) {
  const key = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return INTERVAL_SET.has(key) ? key : '1m'
}

function text(value, max = 240) {
  return typeof value === 'string' ? value.trim().slice(0, max) : ''
}

function describeComponents(entry) {
  const parts = Array.isArray(entry.components) ? entry.components.filter(c => typeof c === 'string') : []
  if (!parts.length) return ''
  const rule = entry.agreement === 'all_agree' ? 'All components must agree.' : entry.agreement === 'weighted_vote' ? 'Weighted vote across components.' : ''
  return `Combines ${parts.join(', ')}. ${rule}`.trim()
}

/** Normalize GET /api/automation/options. Missing or malformed fields fall back safely. */
export function normalizeAutomationOptions(data) {
  const source = data && typeof data === 'object' ? data : {}
  const modeHelp = {}
  const combined = []
  const seen = new Set()
  for (const entry of Array.isArray(source.strategies) ? source.strategies : []) {
    if (!entry || typeof entry !== 'object') continue
    const name = text(entry.name, 80)
    if (!name || seen.has(name.toLowerCase())) continue
    seen.add(name.toLowerCase())
    const label = text(entry.label, 80) || name
    const description = text(entry.description, 400) || describeComponents(entry)
    const mode = MODE_ALIASES[name.toLowerCase()]
    if (mode) { if (description) modeHelp[mode] = description; continue }
    const kind = entry.kind === 'signal' ? 'signal' : 'combined'
    combined.push({ id: COMBINED_PREFIX + name, name, label, description, kind })
  }
  const riskDefaults = {}
  const raw = source.risk_defaults && typeof source.risk_defaults === 'object' ? source.risk_defaults : {}
  for (const [key, value] of Object.entries(raw)) {
    if (!/^[A-Za-z0-9_]{1,64}$/.test(key)) continue
    if (typeof value === 'boolean' || (typeof value === 'number' && Number.isFinite(value))) riskDefaults[key] = value
  }
  const riskOverrideBounds = { max_position_pct: { min: 0.01, max: 1.0, kind: 'float' } }
  const rawBounds = source.risk_override_bounds && typeof source.risk_override_bounds === 'object' ? source.risk_override_bounds : {}
  for (const [key, bound] of Object.entries(rawBounds)) {
    if (!/^[A-Za-z0-9_]{1,64}$/.test(key) || !bound || typeof bound !== 'object') continue
    const min = Number(bound.min), max = Number(bound.max)
    if (Number.isFinite(min) && Number.isFinite(max) && min <= max) {
      riskOverrideBounds[key] = { min, max, kind: text(bound.kind, 16) || 'float' }
    }
  }
  const rawIntervals = Array.isArray(source.intervals)
    ? source.intervals.map(v => typeof v === 'string' ? v.trim().toLowerCase() : '').filter(v => INTERVAL_SET.has(v))
    : []
  const intervals = rawIntervals.length ? [...new Set(rawIntervals)] : AUTOMATION_INTERVALS.map(i => i.value)
  return {
    loaded: Boolean(data && typeof data === 'object'),
    combined,
    modeHelp,
    riskDefaults,
    riskOverrideBounds,
    intervals,
    intervalDefault: normalizeAutomationInterval(source.interval_default),
    chartImageDefault: source.chart_image_default === true,
    newsAvailable: source.news_available === true,
    newsModeDefault: normalizeNewsMode(source.news_mode_default, source.ignore_news_default),
    ignoreNewsDefault: normalizeNewsMode(source.news_mode_default, source.ignore_news_default) === 'off',
    riskPctByLevel: riskPctByLevel(source.risk_pct_by_level),
    horizonModeDefault: source.horizon_mode_default === 'pinned' ? 'pinned' : 'auto',
    allowOvernightDefault: source.allow_overnight_default !== false,
    optionExpiryCutoffDefault: 'day_before',
    smallPortfolioOptionThreshold: Number.isFinite(Number(source.small_portfolio_option_threshold)) && Number(source.small_portfolio_option_threshold) > 0
      ? Number(source.small_portfolio_option_threshold) : 6000,
    universe: normalizeUniverseCatalog(source.universe),
    highRiskIntraday: normalizeHighRiskIntraday(source.high_risk_intraday),
    scorecardCoverage: source.scorecard_coverage && typeof source.scorecard_coverage === 'object' ? source.scorecard_coverage : {},
  }
}

export const NEWS_MODES = Object.freeze(['auto', 'off'])

/** 'auto' or 'off'. An explicit mode wins; the legacy ignore flag maps true->off, false->auto; default auto. */
export function normalizeNewsMode(mode, ignoreNews) {
  if (mode === 'auto' || mode === 'off') return mode
  if (typeof ignoreNews === 'boolean') return ignoreNews ? 'off' : 'auto'
  return 'auto'
}

const FALLBACK_RISK_PCT = Object.freeze({ conservative: 0.005, balanced: 0.01, aggressive: 0.015 })

function riskPctByLevel(raw) {
  const out = { ...FALLBACK_RISK_PCT }
  if (raw && typeof raw === 'object') {
    for (const level of Object.keys(FALLBACK_RISK_PCT)) {
      const value = raw[level]
      if (typeof value === 'number' && Number.isFinite(value) && value > 0 && value <= 1) out[level] = value
    }
  }
  return out
}

/** Honest helper text for the risk selector: percent of equity risked per entry, sized by stop distance. */
export function riskLevelHelp(level, { options = false, riskPctByLevel: table = FALLBACK_RISK_PCT } = {}) {
  const pct = table[level] ?? FALLBACK_RISK_PCT[level] ?? FALLBACK_RISK_PCT.balanced
  const percent = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 }).format(pct * 100) + '%'
  const unit = options ? 'contracts' : 'shares'
  const formula = options
    ? `Contracts = risk budget ÷ ((premium × stop % + slippage) × 100).`
    : `Shares = risk budget ÷ (stop distance + slippage).`
  const behaviour = {
    conservative: 'Max 15% per position, 3 open. Needs confirmation; tighter trailing.',
    balanced: 'Max 20% per position, 5 open. Skips opposing signals.',
    aggressive: 'Max 20% per position, 5 open. Allows complementary entries.',
  }[level] ?? ''
  return `Risks ${percent} of portfolio equity per entry. ${formula} ${unit[0].toUpperCase() + unit.slice(1)} capped by cash and max position size. ${behaviour}`.trim()
}

/** Resolve the selector value to the {mode, strategy} pair sent to the backend. */
export function resolveStrategyChoice(choice) {
  if (typeof choice === 'string' && choice.startsWith(COMBINED_PREFIX)) {
    return { mode: COMBINED_BASE_MODE, strategy: choice.slice(COMBINED_PREFIX.length) }
  }
  const mode = MODE_ALIASES[choice] ?? 'sma'
  return { mode, strategy: null }
}

const LABELS = {
  max_spread_abs: 'Max spread ($)',
  max_spread_pct: 'Max spread (fraction of mid)',
  min_bid_size: 'Min bid size',
  min_ask_size: 'Min ask size',
  min_volume: 'Min volume',
  min_open_interest: 'Min open interest',
  max_quote_age_ms: 'Max quote age (ms)',
  max_future_skew_ms: 'Max future clock skew (ms)',
  max_feed_latency_ms: 'Max feed latency (ms)',
  max_spot_skew_ms: 'Max option vs spot skew (ms)',
  require_spot_sync: 'Require option/spot timestamp sync',
  allow_delayed: 'Allow delayed quotes',
  stop_pct: 'Stop loss (fraction)',
  take_profit_pct: 'Take profit (fraction)',
  trail_pct: 'Trailing stop (fraction)',
  risk_pct: 'Risk per trade (fraction of equity)',
  max_position_pct: 'Max position size (fraction of equity)',
  reduce_fraction: 'AI reduce sells (fraction of position)',
  slippage: 'Slippage ($ per share)',
}

const WORDS = { pct: '(fraction)', ms: '(ms)', abs: '($)', oi: 'open interest', dte: 'DTE', atr: 'ATR', zero: '0', max: 'Max', min: 'Min' }

export function riskLabel(key) {
  for (const prefix of ['stock_', 'option_', 'zero_dte_', '0dte_']) {
    if (key.startsWith(prefix) && LABELS[key.slice(prefix.length)]) {
      const scope = prefix === 'stock_' ? 'Stock' : prefix === 'option_' ? 'Option' : '0DTE'
      return `${scope} · ${LABELS[key.slice(prefix.length)]}`
    }
  }
  if (LABELS[key]) return LABELS[key]
  const words = key.replace(/^zero_dte/, '0DTE').split('_').filter(Boolean).map(w => WORDS[w] ?? w)
  const label = words.join(' ').replace(/0 DTE/g, '0DTE')
  return label.charAt(0).toUpperCase() + label.slice(1)
}

export function riskGroup(key) {
  if (/zero_dte|0dte|flatten/.test(key)) return '0DTE'
  if (/stop|take_profit|trail|exit|cutoff/.test(key)) return 'Exits'
  if (/risk|equity|loss|qty|quantity|position|size_mult|slippage|atr|reduce|contracts/.test(key) && !/bid_size|ask_size/.test(key)) return 'Sizing'
  if (/_ms$|age|latency|skew|sync|delayed/.test(key)) return 'Quote freshness'
  if (/spread|bid_size|ask_size|volume|open_interest/.test(key)) return 'Liquidity'
  return 'Other'
}

const GROUP_ORDER = ['Sizing', 'Exits', 'Liquidity', 'Quote freshness', '0DTE', 'Other']

/** Field descriptors for the Advanced settings form, grouped and in a stable order. */
export function riskFields(defaults) {
  const groups = new Map(GROUP_ORDER.map(name => [name, []]))
  for (const [key, value] of Object.entries(defaults ?? {})) {
    const type = typeof value === 'boolean' ? 'boolean' : 'number'
    const integer = type === 'number' && (Number.isInteger(value) && !/_pct$|_abs$|ratio|mult/.test(key))
    groups.get(riskGroup(key)).push({
      key, label: riskLabel(key), type, default: value,
      step: type === 'number' ? (integer ? 1 : 'any') : undefined,
      fraction: /_pct$/.test(key),
    })
  }
  return [...groups].filter(([, fields]) => fields.length).map(([name, fields]) => ({ name, fields }))
}

/** Hint text such as "= 10%" for fractional thresholds. */
export function fractionHint(value) {
  const n = Number(value)
  if (!Number.isFinite(n)) return ''
  return '= ' + new Intl.NumberFormat('en-US', { maximumFractionDigits: 3 }).format(n * 100) + '%'
}

// ------------------------------------------------------------ human-readable units (display only; requests keep raw values)

const fixed = (value, min, max) => new Intl.NumberFormat('en-US', { minimumFractionDigits: min, maximumFractionDigits: max }).format(value)
const known = value => value !== null && value !== '' && typeof value !== 'boolean' && Number.isFinite(Number(value))

/** 0.07 -> "7.0%". */
export function formatPercentValue(fraction) {
  return known(fraction) ? fixed(Number(fraction) * 100, 1, 2) + '%' : '—'
}

/** 0.0025 -> "25 bps". */
export function formatBps(fraction) {
  return known(fraction) ? fixed(Number(fraction) * 10000, 0, 1) + ' bps' : '—'
}

/** Basis points below 1%, percent otherwise. */
export function formatFraction(fraction) {
  const n = Math.abs(Number(fraction))
  return known(fraction) && n > 0 && n < 0.01 ? formatBps(fraction) : formatPercentValue(fraction)
}

/** 30000 -> "30s". */
export function formatSeconds(ms) {
  return known(ms) ? fixed(Number(ms) / 1000, 0, 3) + 's' : '—'
}

/** The unit a threshold is edited in: 'percent', 'seconds' or null (as sent). */
export function riskUnit(key, defaultValue) {
  if (typeof defaultValue === 'boolean') return null
  if (/_ms$/.test(key)) return 'seconds'
  return /_(pct|fraction)$/.test(key) && !(Number(defaultValue) > 1) ? 'percent' : null
}

export function riskDisplayLabel(key, defaultValue) {
  const label = riskLabel(key), unit = riskUnit(key, defaultValue)
  if (unit === 'percent') return label.replace('(fraction', '(%')
  return unit === 'seconds' ? label.replace('(ms)', '(s)') : label
}

const tidy = value => Number(value.toPrecision(12))

/** Raw engine value -> the number shown in the input. Blank and unreadable values pass through for validation. */
export function toDisplayRisk(key, value, defaultValue) {
  const unit = riskUnit(key, defaultValue)
  if (!unit || !known(value)) return value
  return tidy(unit === 'percent' ? Number(value) * 100 : Number(value) / 1000)
}

/** The number typed in the input -> raw engine value. */
export function fromDisplayRisk(key, input, defaultValue) {
  const unit = riskUnit(key, defaultValue)
  if (!unit || !known(input)) return input
  return tidy(unit === 'percent' ? Number(input) / 100 : Number(input) * 1000)
}

export function formatRiskValue(key, value, defaultValue = value) {
  if (typeof value === 'boolean') return value ? 'on' : 'off'
  const unit = riskUnit(key, defaultValue)
  if (unit === 'percent') return formatFraction(value)
  return unit === 'seconds' ? formatSeconds(value) : String(value)
}

// ------------------------------------------------------------ portfolio heat

export const STOP_RISK_CAPS = Object.freeze({ conservative: 0.04, balanced: 0.07, aggressive: 0.10 })

/**
 * Open stop risk as a fraction of equity: entry to current stop on every open position of the observed run.
 * heldSymbols are the portfolio's holdings; one without a known stop makes the figure incomplete (`unknown`).
 * fraction is null when it cannot be computed. Flat is 0.
 */
export function openStopRisk(positions, equity, heldSymbols = []) {
  const open = (Array.isArray(positions) ? positions : []).filter(p => p && !['closed', 'cancelled', 'error'].includes(p.status))
  const covered = new Set()
  let dollars = 0, unknown = 0, measured = 0
  for (const p of open) {
    const symbol = String(p.instrument).toLowerCase() === 'option' ? p.code ?? p.symbol : p.symbol
    covered.add(String(symbol))
    const entry = num(p.entry_price), stop = num(p.active_stop ?? p.exit_plan?.stop_loss), quantity = num(p.quantity)
    if (entry == null || stop == null || quantity == null) { unknown += 1; continue }
    const multiplier = num(p.sizing?.multiplier) ?? (String(p.instrument).toLowerCase() === 'option' ? 100 : 1)
    dollars += Math.max(0, entry - stop) * quantity * multiplier
    measured += 1
  }
  unknown += heldSymbols.filter(symbol => !covered.has(String(symbol))).length
  if (!open.length && !unknown) return { fraction: 0, unknown: 0 }
  const total = num(equity)
  return { fraction: total > 0 && measured ? dollars / total : null, unknown }
}

export function validateRiskValue(defaultValue, value) {
  if (typeof defaultValue === 'boolean') return typeof value === 'boolean' ? '' : 'Choose on or off.'
  if (value === '' || value == null) return 'Enter a number.'
  const n = Number(value)
  if (!Number.isFinite(n)) return 'Enter a number.'
  if (n < 0) return 'Must be zero or more.'
  return ''
}

/**
 * Only keys known in risk_defaults and changed from their default are sent.
 * Returns {overrides, errors}. Server-side validation and clamping still apply.
 */
export function clampRiskOverride(key, value, boundsMap = {}) {
  const n = Number(value)
  if (!Number.isFinite(n)) return null
  const bound = boundsMap && typeof boundsMap === 'object' ? boundsMap[key] : null
  if (!bound || !Number.isFinite(bound.min) || !Number.isFinite(bound.max)) return n
  const clamped = Math.min(bound.max, Math.max(bound.min, n))
  return bound.kind === 'int' ? Math.round(clamped) : clamped
}

export function buildRiskOverrides(values, defaults) {
  const overrides = {}
  const errors = {}
  for (const [key, defaultValue] of Object.entries(defaults ?? {})) {
    if (!values || !(key in values)) continue
    const value = values[key]
    const problem = validateRiskValue(defaultValue, value)
    if (problem) { errors[key] = problem; continue }
    if (typeof defaultValue === 'boolean') {
      if (value !== defaultValue) overrides[key] = value
      continue
    }
    const n = Number(value)
    if (Math.abs(n - defaultValue) > 1e-12 * Math.max(1, Math.abs(defaultValue))) overrides[key] = n
  }
  return { overrides, errors }
}

/**
 * Adds the engine fields to the start payload. News defaults to automatic. Auto-selected runs (selection 'auto')
 * send ai_review and the owner's confirmations; they never send a strategy, params or the chart image.
 * The server takes scalp, intraday, options, mixed and no-overnight starts only with legacy_mode; legacyMode true or false decides it.
 */
export function buildStartPayload(base, {
  strategy = null, newsMode, ignoreNews, supervisor = false, chartImage, interval, riskOverrides = {},
  horizon, horizonMode, allowOvernight, optionExpiryCutoff, smallPortfolioOptionsOverride, universe,
  gateAcknowledged, exitProfile, params, selection, aiReview, confirmed, legacyMode,
  multiDayOptionsSleeve, aiTargetAdvisorEnabled, highRiskIntraday, requireEmpty,
} = {}) {
  const cleanHorizon = typeof horizon === 'string' ? horizon.trim().toLowerCase() : ''
  const multiSleeve = cleanHorizon === 'multi_sleeve'
  const isHighRisk = !multiSleeve && Boolean(
    (highRiskIntraday && typeof highRiskIntraday === 'object') || strategy === HIGH_RISK_INTRADAY_STRATEGY,
  )
  const payload = { ...base, news_mode: normalizeNewsMode(newsMode, ignoreNews), supervisor: supervisor === true }
  const auto = !multiSleeve && !isHighRisk && selection === 'auto'
  const autoHorizon = auto && horizonMode === 'auto'
  if (multiSleeve) {
    payload.automation_mode = 'active'
    payload.horizon = 'multi_sleeve'
    payload.horizon_mode = 'pinned'
    payload.interval = '1d'
    payload.allow_overnight = true
    payload.options = false
    payload.mixed = false
    payload.supervisor = false
    delete payload.selection
    delete payload.mode
    delete payload.strategy
    delete payload.params
    delete payload.confirmed
    delete payload.exit_profile
    delete payload.legacy_mode
    if (multiDayOptionsSleeve === true) payload.multi_day_options_sleeve = true
    if (aiTargetAdvisorEnabled === true) payload.ai_target_advisor_enabled = true
  } else if (isHighRisk) {
    const hr = highRiskIntraday && typeof highRiskIntraday === 'object' ? highRiskIntraday : {}
    const hrInterval = normalizeAutomationInterval(interval ?? hr.interval ?? '15m')
    const rawStrats = hr.strategies !== undefined ? hr.strategies : params?.strategies
    const hrParams = {
      tier: text(hr.tier ?? params?.tier, 32).toLowerCase() || FALLBACK_HIGH_RISK_INTRADAY.defaultTier,
      strategies: Array.isArray(rawStrats)
        ? [...new Set(rawStrats.map(s => text(s, 40).toLowerCase()).filter(Boolean))]
        : FALLBACK_HIGH_RISK_INTRADAY.strategies.map(s => s.id),
    }
    for (const key of ['risk_pct', 'max_position_pct', 'max_positions', 'max_open_stop_risk', 'daily_loss_limit']) {
      const val = hr[key] !== undefined ? hr[key] : params?.[key]
      if (typeof val === 'number' && Number.isFinite(val)) hrParams[key] = val
    }
    payload.automation_mode = 'legacy'
    payload.legacy_mode = true
    payload.strategy = HIGH_RISK_INTRADAY_STRATEGY
    payload.mode = 'sma'
    payload.ai_review = false
    payload.supervisor = false
    payload.horizon_mode = 'pinned'
    payload.interval = hrInterval
    payload.horizon = ['1m', '5m'].includes(hrInterval) ? 'scalp' : 'intraday'
    payload.allow_overnight = false
    payload.params = hrParams
    delete payload.selection
    delete payload.confirmed
    delete payload.exit_profile
    delete payload.chart_image
    delete payload.gate_acknowledged
  } else if (auto) {
    payload.selection = 'auto'
    payload.ai_review = aiReview !== false
    payload.supervisor = payload.ai_review && supervisor === true
    delete payload.mode
    delete payload.strategy
    delete payload.params
    const map = confirmedMap(confirmed)
    if (Object.keys(map).length) payload.confirmed = map
  }
  if (!multiSleeve && !isHighRisk) {
    if (autoHorizon) {
      payload.horizon_mode = 'auto'
      delete payload.horizon
    } else if (horizonMode === 'pinned') {
      payload.horizon_mode = 'pinned'
    }
    if (typeof allowOvernight === 'boolean') payload.allow_overnight = allowOvernight
  }
  if (optionExpiryCutoff === 'day_before') {
    payload.option_expiry_cutoff = 'day_before'
  }
  if (!multiSleeve && smallPortfolioOptionsOverride === true) {
    payload.small_portfolio_options_override = true
  }
  if (universe && typeof universe === 'object' && !Array.isArray(universe)) {
    payload.universe = { ...universe }
  }
  if (!multiSleeve && !isHighRisk && interval !== undefined) {
    const rawInterval = typeof interval === 'string' ? interval.trim().toLowerCase() : ''
    payload.interval = rawInterval === '1d' ? '1d' : normalizeAutomationInterval(interval)
  }
  if (chartImage !== undefined && !auto && !multiSleeve && !isHighRisk) payload.chart_image = payload.mode === 'openai' && chartImage === true
  if (strategy && !auto && !multiSleeve && !isHighRisk) payload.strategy = strategy
  if (riskOverrides && Object.keys(riskOverrides).length) payload.risk_overrides = { ...riskOverrides }
  if (!multiSleeve && !isHighRisk && !autoHorizon && ['scalp', 'intraday', 'swing'].includes(cleanHorizon)) {
    payload.horizon = cleanHorizon
  }
  if (typeof gateAcknowledged === 'boolean' && !auto && !multiSleeve && !isHighRisk) payload.gate_acknowledged = gateAcknowledged
  if (params && typeof params === 'object' && !Array.isArray(params) && !auto && !multiSleeve && !isHighRisk) payload.params = { ...params }
  if (!multiSleeve && !isHighRisk && !autoHorizon && exitProfile && typeof exitProfile === 'object' && !Array.isArray(exitProfile) && Object.keys(exitProfile).length) {
    const profileHorizon = typeof exitProfile.horizon === 'string' ? exitProfile.horizon.trim().toLowerCase() : ''
    if (!profileHorizon || !payload.horizon || profileHorizon === payload.horizon) {
      payload.exit_profile = { ...exitProfile }
    }
  }
  if (!multiSleeve && !isHighRisk) {
    const needsLegacy = payload.options === true || payload.mixed === true
      || payload.allow_overnight === false
      || (!autoHorizon && (payload.horizon === 'scalp' || payload.horizon === 'intraday'))
    if (legacyMode === true || (legacyMode !== false && needsLegacy)) payload.legacy_mode = true
    else delete payload.legacy_mode
  }
  if (requireEmpty === true) payload.require_empty = true
  return payload
}

// --------------------------------------------------------------------- strategy selection (Prompt 78 E)

const TICKER = /^[A-Z][A-Z0-9.-]{0,15}$/

/** {SYMBOL: strategy} from a map or a list of {symbol, strategy}; invalid entries are dropped. */
export function confirmedMap(raw) {
  const out = {}
  const entries = Array.isArray(raw) ? raw.map(item => [item?.symbol, item?.strategy])
    : raw && typeof raw === 'object' ? Object.entries(raw) : []
  for (const [symbol, strategy] of entries) {
    const key = text(symbol, 16).toUpperCase()
    const name = text(strategy, 40)
    if (TICKER.test(key) && name) out[key] = name
  }
  return out
}

const SELECTION_STATUSES = new Set(['active', 'awaiting_confirmation'])
const SELECTION_SOURCES = new Set(['ai', 'deterministic', 'owner'])

function normalizeCard(raw) {
  if (!raw || typeof raw !== 'object') return null
  return {
    passed: raw.passed === true,
    evidenceReasons: Array.isArray(raw.evidence_reasons) ? raw.evidence_reasons.map(c => text(c, 300)).filter(Boolean) : [],
    interval: text(raw.interval, 8),
    trades: num(raw.trades),
    netAfterTax: num(raw.net_after_tax),
    profitFactor: num(raw.profit_factor),
    maxDrawdownPct: num(raw.max_drawdown_pct),
    expectancy: num(raw.expectancy),
    foldsPositive: num(raw.folds_positive),
    foldsTotal: num(raw.folds_total),
    failingChecks: Array.isArray(raw.failing_checks) ? raw.failing_checks.map(c => text(c, 60)).filter(Boolean) : [],
    generatedAt: text(raw.generated_at, 40),
  }
}

function normalizeMember(raw) {
  if (!raw || typeof raw !== 'object') return null
  const strategy = text(raw.strategy, 40)
  if (!strategy) return null
  return {
    strategy,
    label: text(raw.label, 80) || strategy,
    params: raw.params && typeof raw.params === 'object' && !Array.isArray(raw.params) ? raw.params : null,
    passed: raw.passed === true ? true : raw.passed === false ? false : null,
    untested: raw.untested === true || raw.passed == null,
    fit: num(raw.fit),
    failingChecks: Array.isArray(raw.failing_checks) ? raw.failing_checks.map(c => text(c, 60)).filter(Boolean) : [],
    confirmed: raw.confirmed === true,
    // How it trades: state entries and the scorecard's exits with a card of the run's interval, else crossover entries
    // and the horizon's default exits; and the bar interval its evidence was tested on.
    entryRule: raw.entry_rule === 'state' ? 'state' : raw.entry_rule === 'edge' ? 'edge' : '',
    scorecardExits: Boolean(raw.exit_profile && typeof raw.exit_profile === 'object'),
    testedOn: text(raw.policy?.interval, 8).toLowerCase(),
    // On an owner-confirmed member: the server's key of the exact proposal that confirmation approved.
    receiptKey: /^[0-9a-f]{32}$/.test(raw.proposal_key ?? '') ? raw.proposal_key : '',
  }
}

function normalizeRoute(raw) {
  if (!raw || typeof raw !== 'object') return null
  const provider = text(raw.provider, 20)
  return provider ? { provider, model: text(raw.model, 60) } : null
}

/** One ticker's selection from GET /selection, the preview endpoint or run state (symbols[].selection). */
export function normalizeSelection(raw, symbol = '') {
  if (!raw || typeof raw !== 'object') return null
  const status = SELECTION_STATUSES.has(raw.status) ? raw.status : 'awaiting_confirmation'
  const members = list => (Array.isArray(list) ? list.map(normalizeMember).filter(Boolean) : [])
  return {
    symbol: (text(raw.symbol, 16) || symbol).toUpperCase(),
    horizon: text(raw.horizon, 16).toLowerCase(),
    interval: text(raw.interval, 8).toLowerCase(),
    focus: text(raw.focus, 12).toLowerCase() || 'normal',
    category: text(raw.category, 32),
    inPosition: raw.in_position === true || raw.inPosition === true,
    status,
    source: SELECTION_SOURCES.has(raw.source) ? raw.source : 'deterministic',
    active: status === 'active' ? members(raw.active) : [],
    proposal: members(raw.proposal),
    proposalKey: /^[0-9a-f]{32}$/.test(raw.proposal_key ?? '') ? raw.proposal_key : '',
    shortlist: members(raw.shortlist),
    check: normalizeRoute(raw.check),
    pick: normalizeRoute(raw.pick),
    fallback: raw.fallback === true,
    regime: text(raw.regime, 20),
    catalyst: text(raw.catalyst, 20),
    rationale: text(raw.rationale, 400),
    chosenAt: text(raw.chosen_at, 40),
    since: text(raw.since, 40) || text(raw.chosen_at, 40),
    trigger: text(raw.trigger, 20),
    error: text(raw.error, 200),
    estCostUsd: num(raw.est_cost_usd),
    candidates: (Array.isArray(raw.candidates) ? raw.candidates : []).map(c => c && typeof c === 'object' ? {
      strategy: text(c.strategy, 40), label: text(c.label, 80) || text(c.strategy, 40), kind: text(c.kind, 20),
      params: c.params && typeof c.params === 'object' && !Array.isArray(c.params) ? c.params : null,
      passed: c.passed === true ? true : c.passed === false ? false : null,
      eligible: typeof c.eligible === 'boolean' ? c.eligible : null,
      fit: num(c.fit), reason: text(c.reason, 200), scorecard: normalizeCard(c.scorecard),
    } : null).filter(c => c && c.strategy),
  }
}

/** Short source label: AI pick, deterministic fallback, owner confirmed or awaiting confirmation. */
export function selectionSourceLabel(selection) {
  if (!selection) return 'Not selected yet'
  if (selection.status === 'awaiting_confirmation') return 'Awaiting confirmation'
  if (selection.source === 'owner') return 'Owner confirmed'
  if (selection.source === 'ai') return selection.fallback ? 'AI pick (partial fallback)' : 'AI pick'
  return 'Deterministic fallback'
}

const PROVIDER_NAMES = { deepseek: 'DeepSeek', openai: 'OpenAI', none: 'no AI' }

/** "DeepSeek deepseek-chat check · OpenAI gpt-x pick" or the deterministic note. */
export function selectionProviderText(selection) {
  if (!selection) return ''
  const part = (route, role) => {
    if (!route) return ''
    const name = PROVIDER_NAMES[route.provider] ?? route.provider
    return route.provider === 'none' ? `${role}: no AI reply` : `${role}: ${name}${route.model ? ' ' + route.model : ''}`
  }
  const parts = [part(selection.check, 'Check'), part(selection.pick, 'Pick')].filter(Boolean)
  return parts.length ? parts.join(' · ') : 'Python only (scorecard ranking)'
}

/** Badge for one candidate row: Active, Awaiting confirmation, Shortlisted (passing, not active) or ''. */
export function candidateBadge(candidate, selection) {
  if (!candidate || !selection) return ''
  if (selection.active.some(m => m.strategy === candidate.strategy)) return 'Active'
  if (selection.proposal.some(m => m.strategy === candidate.strategy)) return 'Awaiting confirmation'
  if (selection.shortlist?.some(m => m.strategy === candidate.strategy)) return 'Shortlisted'
  return ''
}

/** Tickers whose proposal needs the owner's confirmation before they can trade. */
export function pendingConfirmations(selections) {
  return (Array.isArray(selections) ? selections : []).filter(s => s && s.status === 'awaiting_confirmation' && s.proposal.length)
    .map(s => ({ symbol: s.symbol, strategy: s.proposal[0].strategy, label: s.proposal[0].label,
      untested: s.proposal[0].untested, failingChecks: s.proposal[0].failingChecks, horizon: s.horizon,
      interval: s.interval, params: s.proposal[0].params ?? null, entryRule: s.proposal[0].entryRule,
      scorecardExits: s.proposal[0].scorecardExits, testedOn: s.proposal[0].testedOn, proposalKey: s.proposalKey,
      ...proposalVerdict(s) }))
}

/** The body of one owner confirmation: the ticker, the strategy and the server's key for the exact proposal the owner
 * reviewed, so the server refuses a proposal that changed in any material way in the meantime (Prompt 97). */
export function confirmationRequest(item) {
  return { symbol: item.symbol, strategy: item.strategy, proposal_key: item.proposalKey }
}

/** "RSI period 7 · Swing · 1d bars · tested on 5m bars · crossover entries, default exits" for a confirmation dialog. */
export function proposalDescription(item) {
  const variant = formatSignalParams(item.strategy, item.params) || item.label || item.strategy
  // A run's own exit profile takes precedence over the scorecard's, as in the engine, so exits name both sources.
  const trades = item.entryRule === 'state' ? `state entries, ${item.scorecardExits ? 'scorecard exits unless the run sets its own'
    : "the run's exits"}` : item.entryRule === 'edge' ? "crossover entries, the run's exits" : ''
  return [variant, HORIZON_NAMES[item.horizon] ?? item.horizon, item.interval && `${item.interval} bars`,
    item.testedOn && item.testedOn !== item.interval && `tested on ${item.testedOn} bars`, trades].filter(Boolean).join(' · ')
}

/** {verdict, reasons} of a ticker's proposal. A strategy that passes the base bar is never called a failure: its
 * reasons say what the full bar still misses (a refresh, the search hurdle or the SPY comparison). */
export function proposalVerdict(selection) {
  const member = selection.proposal[0]
  if (member.untested) return { verdict: 'Untested', reasons: [] }
  if (!member.passed) return { verdict: 'Fail', reasons: member.failingChecks }
  const card = selection.candidates.find(c => c.strategy === member.strategy)?.scorecard
  return { verdict: 'Passes base bar only', reasons: card?.evidenceReasons ?? [] }
}

/** Scorecard dot for one ticker: ready only when a card passes the full bar (``passing`` on an older backend). */
export function scorecardCoverageBadge(cov) {
  if (!cov) return null
  const ready = cov.eligible ?? cov.passing
  const where = (cov.horizons ?? []).join(', ')
  if (ready > 0) return { cls: 'is-ready', title: `${ready} walk-forward scorecard(s) pass the full bar across ${where}` }
  if (cov.passing > 0) return { cls: 'is-scored', title: `${cov.passing} scorecard(s) across ${where} pass the base bar only: refresh, or confirm to trade` }
  if (cov.scored) return { cls: 'is-scored', title: `Scored across ${where} (none passing current bar)` }
  return { cls: 'is-unscored', title: 'Not scored yet — run scorecard refresh or confirm to trade' }
}

/** Tickers with no stored scorecard for any strategy (refresh recommendations to evaluate them). */
export function untestedSymbols(selections) {
  return (Array.isArray(selections) ? selections : [])
    .filter(s => s && s.candidates.length && s.candidates.every(c => c.passed == null)).map(s => s.symbol)
}

const HORIZON_NAMES = Object.freeze({ scalp: 'Scalp', intraday: 'Intraday', swing: 'Swing' })
const tally = values => [...values.reduce((map, value) => map.set(value, (map.get(value) ?? 0) + 1), new Map())]
  .sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])))

/** A short summary of a run's selected strategies: how many tickers trade, wait for the owner's confirmation or only
 * watch, where the picks came from, the horizons, the strategy mix and when the latest pick was made. */
export function selectionSummary(selections) {
  const items = (Array.isArray(selections) ? selections : []).filter(Boolean)
  if (!items.length) return null
  const awaitingItems = items.filter(s => s.status === 'awaiting_confirmation' && s.proposal?.length)
  const tradingItems = items.filter(s => s.active?.length)
  const family = member => {
    const key = String(member?.strategy ?? '').toLowerCase().replaceAll('-', '_').replace(/_v\d+$/, '')
    return PARAM_NAMES[key] ?? member?.label ?? key
  }
  // The latest strategy check of any ticker (a proposal can be replaced without its status changing).
  const times = items.map(s => Date.parse(s.chosenAt || s.since)).filter(Number.isFinite)
  return {
    tickers: items.length,
    trading: tradingItems.length,
    awaiting: awaitingItems.length,
    watching: items.length - tradingItems.length - awaitingItems.filter(s => !s.active?.length).length,
    sources: tally(tradingItems.map(selectionSourceLabel)),
    horizons: tally(items.filter(s => s.horizon).map(s => [HORIZON_NAMES[s.horizon] ?? s.horizon, s.interval].filter(Boolean).join(' '))),
    strategies: tally(tradingItems.flatMap(s => s.active.map(family))),
    latest: times.length ? new Date(Math.max(...times)).toISOString() : null,
  }
}

/** Normalize POST /api/automation/selection/preview or GET /api/paper/automation/{id}/selection. */
export function normalizeSelectionPayload(raw) {
  const source = raw && typeof raw === 'object' ? raw : {}
  const items = (Array.isArray(source.items) ? source.items : []).map(item => normalizeSelection(item)).filter(Boolean)
  const calls = source.calls_per_hour && typeof source.calls_per_hour === 'object' ? source.calls_per_hour : {}
  return {
    items,
    ai: source.ai === true,
    callsPerHour: { perTicker: num(calls.per_ticker), total: num(calls.total), recheckMinutes: num(calls.recheck_minutes),
      reviewCallsPerSignal: num(calls.review_calls_per_signal) ?? 2 },
  }
}

/** Honest estimate of model calls per hour for the selection layer and the optional AI trade review. */
export function aiCallsText(callsPerHour, { tickers = 0, aiReview = true } = {}) {
  const perTicker = callsPerHour?.perTicker ?? 3
  const minutes = callsPerHour?.recheckMinutes ?? 30
  const total = callsPerHour?.total ?? perTicker * tickers
  const review = aiReview ? ` AI trade review adds ${callsPerHour?.reviewCallsPerSignal ?? 2} calls per Python signal.` : ' AI trade review is off.'
  return `Strategy selection: at most ${total} AI call${total === 1 ? '' : 's'} per hour (${perTicker} per ticker: a check every ${minutes} min plus at most one pick).${review}`
}

/** "EMA short 8, long 30 + MACD" for the active set. */
export function formatActiveSet(members) {
  return (Array.isArray(members) ? members : []).map(m => {
    const params = formatSignalParams(m.strategy, m.params)
    return params || m.label
  }).join(' + ')
}

const PARAM_ORDER = Object.freeze({
  ema_cross: ['short', 'long'], sma_cross: ['short', 'long'], macd: ['fast', 'slow', 'signal'],
  rsi: ['period', 'bullish', 'bearish'], adx: ['threshold', 'period'], vwap: ['deadband'], orb: ['opening_bars'],
  rsi_reversion: ['period', 'oversold', 'overbought', 'trend_sma'],
  donchian_breakout: ['entry_period', 'exit_period', 'trend_ema'],
})
const PARAM_NAMES = Object.freeze({
  ema: 'EMA', ema_cross: 'EMA', sma: 'SMA', sma_cross: 'SMA', macd: 'MACD', rsi: 'RSI',
  adx: 'ADX', vwap: 'VWAP', orb: 'ORB', rsi_reversion: 'RSI reversion',
  donchian_breakout: 'Donchian breakout',
})

/** Friendly run-summary text for a flat normalized mapping or one nested sweep family. */
export function formatSignalParams(strategy, params) {
  if (!params || typeof params !== 'object' || Array.isArray(params)) return ''
  let family = text(strategy, 80).toLowerCase().replaceAll('-', '_').replaceAll(' ', '')
  let values = params
  const nested = Object.entries(params).find(([, value]) => value && typeof value === 'object' && !Array.isArray(value))
  if (nested && Object.keys(params).length === 1) {
    family = nested[0].toLowerCase().replaceAll('-', '_').replaceAll(' ', '')
    values = nested[1]
  }
  const keys = PARAM_ORDER[family] ?? Object.keys(values)
  const fields = keys.filter(key => values[key] !== undefined && values[key] !== null)
    .map(key => `${key.replaceAll('_', ' ')} ${values[key]}`)
  if (!fields.length) return ''
  return `${(PARAM_NAMES[family] ?? text(strategy, 40)) || 'Strategy'} ${fields.join(', ')}`
}

// --------------------------------------------------------------------- run state

function num(value) {
  if (value == null || value === '') return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

function reasonList(raw) {
  if (!Array.isArray(raw)) return []
  return raw.map(entry => {
    if (typeof entry === 'string') return { code: '', message: text(entry, 300) }
    if (entry && typeof entry === 'object') return { code: text(entry.code, 60), message: text(entry.message ?? entry.reason, 300) }
    return null
  }).filter(entry => entry && (entry.code || entry.message))
}

/** Engine signals are -1/0/1 numbers; older or AI paths may send words. */
export function signalLabel(value) {
  if (typeof value === 'number') return value > 0 ? 'buy' : value < 0 ? 'sell' : 'hold'
  const word = text(value, 20).toLowerCase()
  return word || 'hold'
}

function normalizeVote(vote, key) {
  if (typeof vote === 'string' || typeof vote === 'number') return { name: key ?? '', signal: signalLabel(vote), weight: null, confidence: null, ready: true, reason: '' }
  if (!vote || typeof vote !== 'object') return null
  return {
    name: text(vote.name ?? vote.component ?? vote.indicator ?? key ?? '', 40),
    signal: signalLabel(vote.signal ?? vote.vote),
    weight: num(vote.weight),
    confidence: num(vote.confidence ?? vote.strength),
    ready: vote.ready !== false,
    reason: text(vote.reason ?? '', 200),
  }
}

export function normalizeSignal(raw) {
  if (!raw || typeof raw !== 'object') return null
  const rawVotes = raw.votes
  const votes = Array.isArray(rawVotes) ? rawVotes.map(v => normalizeVote(v)).filter(Boolean)
    : rawVotes && typeof rawVotes === 'object' ? Object.entries(rawVotes).map(([k, v]) => normalizeVote(v, k)).filter(Boolean) : []
  return {
    strategy: text(raw.strategy, 80),
    signal: signalLabel(raw.signal),
    score: num(raw.score),
    confidence: num(raw.confidence),
    ready: raw.ready !== false,
    regime: text(typeof raw.regime === 'string' ? raw.regime : raw.regime?.name ?? '', 40),
    votes,
    reasons: reasonList(raw.reasons).map(r => r.message || r.code),
  }
}

export function normalizeExitPlan(raw) {
  if (!raw || typeof raw !== 'object') return null
  return {
    stopLoss: num(raw.stop_loss),
    takeProfit: num(raw.take_profit),
    trailDistance: num(raw.trail_distance),
    timeCutoff: text(raw.time_cutoff, 40),
    zeroDte: raw.zero_dte === true,
  }
}

export function normalizeSizing(raw) {
  if (!raw || typeof raw !== 'object') return null
  const riskQuantity = num(raw.risk_quantity)
  const quantity = num(raw.quantity)
  const maxLoss = num(raw.max_loss ?? raw.dollars_at_risk)
  if (riskQuantity == null && quantity == null && maxLoss == null) return null
  return {
    riskQuantity,
    quantity: quantity ?? riskQuantity,
    maxLoss,
    dollarsAtRisk: num(raw.dollars_at_risk) ?? maxLoss,
    stopDistance: num(raw.stop_distance),
    equity: num(raw.equity),
    riskPct: num(raw.risk_pct),
    multiplier: num(raw.multiplier),
    limitedBy: text(raw.limited_by, 20),
    reason: text(raw.reason, 200),
    instrument: text(raw.instrument, 10),
  }
}

const LIMIT_LABELS = { risk: 'risk budget', cash: 'cash', notional: 'max position size', max_quantity: 'quantity cap' }

/** Short label for the binding sizing constraint. */
export function limitLabel(limitedBy) {
  return LIMIT_LABELS[limitedBy] ?? ''
}

/** Per-symbol news state from the engine: whether news was used and the one-line reason. */
export function normalizeNews(raw) {
  if (!raw || typeof raw !== 'object') return null
  return {
    mode: normalizeNewsMode(raw.mode),
    used: raw.used === true,
    status: text(raw.status, 30),
    reason: text(raw.reason, 200),
    horizon: text(raw.horizon, 20),
  }
}

export function normalizeGates(raw) {
  if (!raw || typeof raw !== 'object') return null
  return { ok: raw.ok === true, reasons: reasonList(raw.reasons) }
}

function keyed(collection) {
  const out = new Map()
  if (Array.isArray(collection)) {
    for (const entry of collection) if (entry && typeof entry.symbol === 'string') out.set(entry.symbol.toUpperCase(), entry)
  } else if (collection && typeof collection === 'object') {
    for (const [symbol, entry] of Object.entries(collection)) if (entry && typeof entry === 'object') out.set(symbol.toUpperCase(), entry)
  }
  return out
}

function underlying(symbol) {
  return typeof symbol === 'string' ? symbol.replace(/\s*\d{6}[CP]\d{8}$/, '').toUpperCase() : ''
}

/**
 * Collect run-level and per-symbol engine state from GET /api/paper/automation/{id}.
 * Accepts fields at the top level or inside `run`, and per-symbol data keyed by
 * symbol or as arrays with a `symbol` field.
 */
export function collectRunInsights(state, symbols = []) {
  const run = state?.run && typeof state.run === 'object' ? state.run : {}
  const pick = key => state?.[key] !== undefined ? state[key] : run[key]
  const perSymbol = keyed(pick('symbols'))
  const signals = keyed(pick('signals'))
  const positions = [pick('positions'), pick('open_positions')].flatMap(list => Array.isArray(list) ? list : [])
  const order = [...new Set([
    ...(Array.isArray(run.symbols) ? run.symbols : []), ...symbols, ...perSymbol.keys(), ...signals.keys(),
  ].map(s => String(s).toUpperCase()))]
  const runFlatten = text(pick('flatten_at'), 40) || null
  const rows = order.map(symbol => {
    const entry = perSymbol.get(symbol) ?? {}
    const held = positions.filter(p => p && underlying(p.symbol) === symbol).map(p => ({
      symbol: String(p.symbol),
      quantity: num(p.quantity ?? p.qty ?? p.shares),
      exitPlan: normalizeExitPlan(p.exit_plan),
      sizing: normalizeSizing(p.sizing),
      flattenAt: text(p.flatten_at, 40) || null,
      targetAdjustments: Array.isArray(p.target_adjustments)
        ? p.target_adjustments.filter(a => a && a.applied).map(a => ({
          oldTarget: num(a.old_target), newTarget: num(a.new_target),
          direction: text(a.direction, 20), rationale: text(a.rationale, 240), at: text(a.at, 40),
        }))
        : [],
    }))
    const exitPlan = normalizeExitPlan(entry.exit_plan)
    if (exitPlan && !held.length) held.push({ symbol, quantity: null, exitPlan, sizing: normalizeSizing(entry.sizing), flattenAt: null, targetAdjustments: [] })
    const selection = normalizeSelection(entry.selection, symbol)
    return {
      symbol,
      selection,
      signal: normalizeSignal(entry.signal ?? signals.get(symbol)?.signal ?? signals.get(symbol)),
      sizing: normalizeSizing(entry.sizing),
      gates: normalizeGates(entry.gates),
      news: normalizeNews(entry.news),
      heldNews: text(entry.held_news?.reason, 200),
      flattenAt: text(entry.flatten_at, 40) || held.find(p => p.flattenAt)?.flattenAt || null,
      positions: held,
    }
  })
  const overrides = pick('risk_overrides')
  return {
    strategy: text(pick('strategy'), 80),
    interval: text(pick('interval'), 10),
    chartImage: typeof pick('chart_image') === 'boolean' ? pick('chart_image') : null,
    ignoreNews: typeof pick('ignore_news') === 'boolean' ? pick('ignore_news') : null,
    newsMode: pick('news_mode') === 'auto' || pick('news_mode') === 'off' ? pick('news_mode')
      : typeof pick('ignore_news') === 'boolean' ? normalizeNewsMode(null, pick('ignore_news')) : null,
    supervisor: typeof pick('supervisor') === 'boolean' ? pick('supervisor') : null,
    riskOverrides: overrides && typeof overrides === 'object' && !Array.isArray(overrides) ? overrides : {},
    flattenAt: runFlatten,
    rows,
    newsUsed: rows.filter(r => r.news?.used).map(r => r.symbol),
    hasEngineDetail: rows.some(r => r.signal || r.sizing || r.gates || r.positions.length || r.flattenAt || r.news?.used) || Boolean(runFlatten),
  }
}

/** Countdown to the mandatory 0DTE flatten time. */
export function flattenCountdown(iso, nowMs = Date.now()) {
  if (!iso) return null
  const at = Date.parse(iso)
  if (!Number.isFinite(at)) return null
  const remaining = at - nowMs
  const time = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' }).format(at) + ' ET'
  if (remaining <= 0) return { label: `0DTE flatten due (${time})`, remainingMs: 0, urgent: true }
  const total = Math.floor(remaining / 1000)
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60
  const pad = v => String(v).padStart(2, '0')
  const span = h ? `${h}h ${pad(m)}m` : `${m}m ${pad(s)}s`
  return { label: `0DTE flatten in ${span} (${time})`, remainingMs: remaining, urgent: remaining <= 15 * 60_000 }
}

export function formatScore(score) {
  return score == null ? '—' : (score > 0 ? '+' : '') + score.toFixed(2)
}

export function signalTone(signal) {
  const s = String(signal || '').toLowerCase()
  if (['buy', 'long', 'up', 'bullish', 'enter_long'].includes(s)) return 'positive-change'
  if (['sell', 'short', 'down', 'bearish', 'exit', 'enter_short'].includes(s)) return 'negative-change'
  return ''
}
