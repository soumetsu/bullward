/**
 * Display and request-shaping helpers for the Paper Trade automation desk.
 *
 * Pure functions only. Signal evaluation, gates, sizing and exits all run in
 * the backend engine; these helpers format its state and build the start
 * request (strategy, news_mode, supervisor, risk_overrides). Quantities are risk-based and
 * computed by the backend; the page never sends a share count.
 */

export const BUILTIN_MODES = Object.freeze([
  { id: 'sma', name: '⭐ SMA crossover', help: 'Recommended starting point. Buy when the short average crosses above the long average. Sell on the reverse crossing.' },
  { id: 'ema', name: 'EMA crossover', help: 'Exponential averages weight recent closes more heavily. Buy when the short EMA crosses above the long EMA. Sell on the reverse crossing.' },
  { id: 'rsi', name: 'RSI recovery', help: 'Buy when 14-period RSI rises back above 30. Sell when it falls back below 70. Needs 16 completed candles.' },
  { id: 'macd', name: 'MACD crossover', help: 'Buy when MACD crosses above its signal line. Sell when it crosses below. Uses 12, 26 and 9 periods and needs 35 completed candles.' },
  { id: 'openai', name: '✦ OpenAI + SMA', help: 'OpenAI reviews the chart and account against the SMA crossover rules.' },
])

const MODE_ALIASES = { ai: 'openai', openai: 'openai', sma: 'sma', ema: 'ema', rsi: 'rsi', macd: 'macd' }
export const COMBINED_PREFIX = 'combined:'
/** Combined server strategies are deterministic; they run under the no-model SMA mode slot. */
export const COMBINED_BASE_MODE = 'sma'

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
  const rawIntervals = Array.isArray(source.intervals)
    ? source.intervals.map(v => typeof v === 'string' ? v.trim().toLowerCase() : '').filter(v => INTERVAL_SET.has(v))
    : []
  const intervals = rawIntervals.length ? [...new Set(rawIntervals)] : AUTOMATION_INTERVALS.map(i => i.value)
  return {
    loaded: Boolean(data && typeof data === 'object'),
    combined,
    modeHelp,
    riskDefaults,
    intervals,
    intervalDefault: normalizeAutomationInterval(source.interval_default),
    chartImageDefault: source.chart_image_default === true,
    newsAvailable: source.news_available === true,
    newsModeDefault: normalizeNewsMode(source.news_mode_default, source.ignore_news_default),
    ignoreNewsDefault: normalizeNewsMode(source.news_mode_default, source.ignore_news_default) === 'off',
    riskPctByLevel: riskPctByLevel(source.risk_pct_by_level),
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
    conservative: 'Buys only when this ticker is flat. The model favors waiting on mixed evidence.',
    balanced: 'Standard signal rules.',
    aggressive: 'Adding to a position is allowed. The model can act on supported signals with mixed secondary evidence.',
  }[level] ?? ''
  return `Risks ${percent} of portfolio equity per entry. ${formula} ${unit[0].toUpperCase() + unit.slice(1)} are capped by cash and the max position size in Advanced settings. ${behaviour}`.trim()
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

/** Adds the engine fields to the start payload. News defaults to automatic; chart_image is opt-in OpenAI-only. */
export function buildStartPayload(base, {
  strategy = null, newsMode, ignoreNews, supervisor = false, chartImage, interval, riskOverrides = {},
  horizon, gateAcknowledged, exitProfile, params,
} = {}) {
  const payload = { ...base, news_mode: normalizeNewsMode(newsMode, ignoreNews), supervisor: supervisor === true }
  if (interval !== undefined) {
    const rawInterval = typeof interval === 'string' ? interval.trim().toLowerCase() : ''
    payload.interval = rawInterval === '1d' ? '1d' : normalizeAutomationInterval(interval)
  }
  if (chartImage !== undefined) payload.chart_image = payload.mode === 'openai' && chartImage === true
  if (strategy) payload.strategy = strategy
  if (riskOverrides && Object.keys(riskOverrides).length) payload.risk_overrides = { ...riskOverrides }
  if (typeof horizon === 'string' && ['scalp', 'intraday', 'swing'].includes(horizon.trim().toLowerCase())) {
    payload.horizon = horizon.trim().toLowerCase()
  }
  if (typeof gateAcknowledged === 'boolean') payload.gate_acknowledged = gateAcknowledged
  if (params && typeof params === 'object' && !Array.isArray(params)) payload.params = { ...params }
  if (exitProfile && typeof exitProfile === 'object' && !Array.isArray(exitProfile) && Object.keys(exitProfile).length) {
    const profileHorizon = typeof exitProfile.horizon === 'string' ? exitProfile.horizon.trim().toLowerCase() : ''
    if (!profileHorizon || !payload.horizon || profileHorizon === payload.horizon) {
      payload.exit_profile = { ...exitProfile }
    }
  }
  return payload
}

const PARAM_ORDER = Object.freeze({
  ema_cross: ['short', 'long'], sma_cross: ['short', 'long'], macd: ['fast', 'slow', 'signal'],
  rsi: ['period', 'bullish', 'bearish'], adx: ['threshold', 'period'], vwap: ['deadband'], orb: ['opening_bars'],
  rsi_reversion: ['period', 'oversold', 'overbought', 'trend_sma'],
})
const PARAM_NAMES = Object.freeze({
  ema: 'EMA', ema_cross: 'EMA', sma: 'SMA', sma_cross: 'SMA', macd: 'MACD', rsi: 'RSI',
  adx: 'ADX', vwap: 'VWAP', orb: 'ORB', rsi_reversion: 'RSI reversion',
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
    }))
    const exitPlan = normalizeExitPlan(entry.exit_plan)
    if (exitPlan && !held.length) held.push({ symbol, quantity: null, exitPlan, sizing: normalizeSizing(entry.sizing), flattenAt: null })
    return {
      symbol,
      signal: normalizeSignal(entry.signal ?? signals.get(symbol)?.signal ?? signals.get(symbol)),
      sizing: normalizeSizing(entry.sizing),
      gates: normalizeGates(entry.gates),
      news: normalizeNews(entry.news),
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
