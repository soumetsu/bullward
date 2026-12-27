/**
 * Pure helpers, request validation, response normalization, formatting, and
 * defensive HTTP adapters for the Bullward Trade Analyzer (Wave 8).
 *
 * Shared Wave 8 HTTP contract:
 *   GET  /api/analyze/reasons
 *   POST /api/analyze
 *
 * Decision support on paper only — the analyzer never places orders and
 * client-side normalization defensively enforces that gate failures or
 * stale/delayed/unauthorized market data cannot present a "do" verdict.
 */

import { chartHref, isValidSymbol, normalizeSymbol, routeHref } from './routes.js'
import {
  ANALYZER_HORIZONS,
  DEFAULT_HORIZON,
  HORIZONS,
  formatExitProfile,
  formatTimestamp,
  getHorizon,
  normalizeHorizon,
  normalizeScorecard,
} from './horizons.js'

export const ANALYZE_URL = '/api/analyze'
export const ANALYZE_REASONS_URL = '/api/analyze/reasons'

export const MIN_TARGETS = 1
export const MAX_TARGETS = 5
export const MAX_REASONS = 4
export const MAX_REASONING_LENGTH = 2000
export const HOLD_DAYS_MIN = 1
export const HOLD_DAYS_MAX = 90
export const LONG_TERM_HOLD_DAYS_MAX = 3650

/** Longest planned hold for a horizon: 90 days for trading horizons, ten years for long-term. */
export function holdDaysMax(horizon) {
  return horizon === 'long_term' ? LONG_TERM_HOLD_DAYS_MAX : HOLD_DAYS_MAX
}
export const MAX_EXPIRY_YEARS = 3
export const MAX_EXPIRY_DAYS = 366 * MAX_EXPIRY_YEARS

export const ANALYZER_STOCK_SYMBOL_PATTERN = /^[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?$/
export const ANALYZER_OPTION_ROOT_PATTERN = /^[A-Z]{1,5}(?:\.[A-Z])?$/
export const PORTFOLIO_ID_PATTERN = /^(live|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/
export const UNSUPPORTED_PAPER_PLAN_REASON =
  'Automation can run long stock plans only; contracts and short stock are analysis-only for now'

export const VALID_SIDES = Object.freeze(['long', 'short'])
export const VALID_RIGHTS = Object.freeze(['call', 'put'])
export const VALID_MODES = Object.freeze(['portfolio', 'stock_only'])
export const DEFAULT_ANALYSIS_MODE = 'portfolio'
/** LIVE never sizes against a paper portfolio: without a portfolio id the server would take the default paper one. */
export const allowedMode = (mode, live) => live ? 'stock_only' : mode
/** A portfolio analysis asked for before the page has its portfolio waits for it instead of spending a call without one. */
export const awaitsPortfolio = (mode, portfolioId) => mode === 'portfolio' && !portfolioId

/** What a portfolio id change asks of the Analyzer: 'run' the waiting click, 'invalidate' a result sized for
 * another portfolio, or 'none' (the first load with nothing waiting, or an analysis that reads no portfolio). */
export function portfolioChangeAction({ prevId = null, nextId = null, mode, pending = false } = {}) {
  if (mode !== 'portfolio') return 'none'
  if (pending && nextId) return 'run'
  return prevId && nextId !== prevId ? 'invalidate' : 'none'
}

export const ASSESSMENT_CATEGORY_META = Object.freeze({
  actionable: Object.freeze({ category: 'actionable', label: 'Actionable', tone: 'good', icon: '✓' }),
  setup_wait: Object.freeze({ category: 'setup_wait', label: 'Setup wait', tone: 'warn', icon: '‖' }),
  setup_avoid: Object.freeze({ category: 'setup_avoid', label: 'Market / contract issue', tone: 'bad', icon: '✕' }),
  portfolio_constraint: Object.freeze({ category: 'portfolio_constraint', label: 'Portfolio constraint', tone: 'warn', icon: '▣' }),
  portfolio_unavailable: Object.freeze({ category: 'portfolio_unavailable', label: 'Portfolio not read', tone: 'info', icon: '◌' }),
  market_closed: Object.freeze({ category: 'market_closed', label: 'Market closed', tone: 'info', icon: '◷' }),
  insufficient_data: Object.freeze({ category: 'insufficient_data', label: 'Insufficient data', tone: 'warn', icon: '◌' }),
  delayed_data: Object.freeze({ category: 'delayed_data', label: 'Delayed quotes', tone: 'warn', icon: '!' }),
  provider_auth: Object.freeze({ category: 'provider_auth', label: 'Schwab login needed', tone: 'bad', icon: '⊘' }),
  provider_error: Object.freeze({ category: 'provider_error', label: 'Provider issue', tone: 'warn', icon: '↻' }),
  unsupported_symbol: Object.freeze({ category: 'unsupported_symbol', label: 'Unsupported symbol', tone: 'bad', icon: '?' }),
})

export const FALLBACK_REASONS = Object.freeze([
  Object.freeze({ id: 'earnings', label: 'Earnings', description: 'Trade thesis centered on an upcoming or recent earnings release.' }),
  Object.freeze({ id: 'breakout', label: 'Breakout', description: 'Price moving out of a consolidation range or key level.' }),
  Object.freeze({ id: 'mean_reversion', label: 'Mean reversion', description: 'Expecting a stretched move to snap back toward average.' }),
  Object.freeze({ id: 'macro', label: 'Macro', description: 'Driven by rates, inflation, economic data, or broad sector flows.' }),
  Object.freeze({ id: 'hedge', label: 'Hedge', description: 'Offsetting risk in an existing paper position or portfolio.' }),
  Object.freeze({ id: 'momentum', label: 'Momentum', description: 'Following strong recent directional price and volume continuation.' }),
  Object.freeze({ id: 'trend', label: 'Trend', description: 'Aligning with a multi-session directional trend.' }),
  Object.freeze({ id: 'dip_buy', label: 'Dip buy', description: 'Buying a pullback inside a broader uptrend or support zone.' }),
  Object.freeze({ id: 'other', label: 'Other', description: 'Custom rationale described in your reasoning notes.' }),
])

export const VALID_REASON_IDS = Object.freeze(FALLBACK_REASONS.map(item => item.id))
const REASON_ID_SET = new Set(VALID_REASON_IDS)
const REASON_BY_ID = Object.freeze(Object.fromEntries(FALLBACK_REASONS.map(item => [item.id, item])))

export const VERDICT_META = Object.freeze({
  do: Object.freeze({
    verdict: 'do',
    label: 'DO',
    shortLabel: 'Do',
    icon: '✓',
    tone: 'good',
    description: 'Safety gates passed and evidence supports considering this paper setup.',
  }),
  wait: Object.freeze({
    verdict: 'wait',
    label: 'WAIT',
    shortLabel: 'Wait',
    icon: '‖',
    tone: 'warn',
    description: 'Hold off until conditions, liquidity, or data freshness improve.',
  }),
  avoid: Object.freeze({
    verdict: 'avoid',
    label: 'AVOID',
    shortLabel: 'Avoid',
    icon: '✕',
    tone: 'bad',
    description: 'Risk gates or trade flaws argue against taking this setup.',
  }),
})

export const FLAW_SEVERITY_META = Object.freeze({
  high: Object.freeze({ severity: 'high', label: 'High', icon: '!', rank: 0 }),
  medium: Object.freeze({ severity: 'medium', label: 'Medium', icon: '▲', rank: 1 }),
  low: Object.freeze({ severity: 'low', label: 'Low', icon: '•', rank: 2 }),
})

const UNAUTHORIZED_SCHWAB_STATES = new Set([
  'unauthorized',
  'expired',
  'needs_login',
  'reauth_required',
  'auth_required',
  'forbidden',
  'unconfigured',
  'error',
  'unavailable',
])

const STRICT_UNAUTHORIZED_STATES = new Set([
  'unauthorized',
  'expired',
  'needs_login',
  'reauth_required',
  'auth_required',
  'forbidden',
])

// --------------------------------------------------------------------- primitives

function text(value, max = 400) {
  return typeof value === 'string' ? value.trim().slice(0, max) : ''
}

function finiteNumber(value) {
  if (value === null || value === undefined || value === '') return null
  if (typeof value === 'boolean') return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

function plainObject(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
}

function safeIso(value) {
  const s = text(value, 64)
  if (!s) return null
  return Number.isFinite(Date.parse(s)) ? s : null
}

function stringList(value, maxItems = 30, maxLen = 400) {
  if (!Array.isArray(value)) return []
  return value
    .map(item => (typeof item === 'string' ? item.trim().slice(0, maxLen) : ''))
    .filter(Boolean)
    .slice(0, maxItems)
}

function formatNumber(value, digits = 2) {
  return Number(value).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

// --------------------------------------------------------------------- target & form validation

let nextTargetRowId = 1

export function createEmptyTarget(kind = 'stock') {
  const id = `target-${nextTargetRowId++}`
  if (kind === 'option') {
    return {
      id,
      kind: 'option',
      underlying: '',
      expiry: '',
      strike: '',
      right: 'call',
    }
  }
  return {
    id,
    kind: 'stock',
    symbol: '',
  }
}

const MS_PER_DAY = 24 * 60 * 60 * 1000

function easternTodayUtcMs(now = new Date()) {
  const d = now instanceof Date ? now : new Date(now)
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(d)
  const year = Number(parts.find(p => p.type === 'year')?.value)
  const month = Number(parts.find(p => p.type === 'month')?.value)
  const day = Number(parts.find(p => p.type === 'day')?.value)
  return Date.UTC(year, month - 1, day)
}

function utcMsToIsoDate(utcMs) {
  const d = new Date(utcMs)
  const y = String(d.getUTCFullYear()).padStart(4, '0')
  const m = String(d.getUTCMonth() + 1).padStart(2, '0')
  const day = String(d.getUTCDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function parseExpiryUtcMs(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed)
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (month < 1 || month > 12 || day < 1 || day > 31) return null
  const parsed = new Date(Date.UTC(year, month - 1, day))
  if (
    parsed.getUTCFullYear() !== year ||
    parsed.getUTCMonth() !== month - 1 ||
    parsed.getUTCDate() !== day
  ) {
    return null
  }
  return parsed.getTime()
}

export function isValidAnalyzerStockSymbol(value) {
  if (typeof value !== 'string') return false
  return ANALYZER_STOCK_SYMBOL_PATTERN.test(value.trim().toUpperCase())
}

export function isValidAnalyzerOptionRoot(value) {
  if (typeof value !== 'string') return false
  return ANALYZER_OPTION_ROOT_PATTERN.test(value.trim().toUpperCase())
}

export function isValidPortfolioId(value) {
  if (typeof value !== 'string') return false
  return PORTFOLIO_ID_PATTERN.test(value.trim())
}

export function expiryDateBounds(now = new Date()) {
  const minMs = easternTodayUtcMs(now)
  const maxMs = minMs + MAX_EXPIRY_DAYS * MS_PER_DAY
  return {
    min: utcMsToIsoDate(minMs),
    max: utcMsToIsoDate(maxMs),
  }
}

/** Validate a strict YYYY-MM-DD calendar date (rejects e.g. 2026-02-30). */
export function isValidExpiryDate(value) {
  return parseExpiryUtcMs(value) !== null
}

/** Validate an option expiration date against server bounds (Eastern today..+3 years). */
export function validateExpiryDate(value, { now = new Date() } = {}) {
  if (typeof value !== 'string' || !value.trim()) {
    return { ok: false, error: 'Choose an expiration date (YYYY-MM-DD).' }
  }
  const expiryMs = parseExpiryUtcMs(value)
  if (expiryMs === null) {
    return { ok: false, error: 'Enter a valid calendar date in YYYY-MM-DD format.' }
  }
  const todayMs = easternTodayUtcMs(now)
  if (expiryMs < todayMs) {
    return { ok: false, error: 'Expiry date cannot be in the past.' }
  }
  if (expiryMs > todayMs + MAX_EXPIRY_DAYS * MS_PER_DAY) {
    return { ok: false, error: `Expiry date cannot be more than ${MAX_EXPIRY_YEARS} years away.` }
  }
  return { ok: true, error: '' }
}

export function validateTarget(rawTarget, { now = new Date() } = {}) {
  const target = plainObject(rawTarget)
  const kind = text(target.kind, 16).toLowerCase() === 'option' ? 'option' : 'stock'
  const errors = {}

  if (kind === 'stock') {
    const rawSymbol = typeof target.symbol === 'string' ? target.symbol.trim().toUpperCase() : ''
    if (!rawSymbol) {
      errors.symbol = 'Enter a stock or ETF ticker (e.g. AAPL).'
    } else if (!isValidAnalyzerStockSymbol(rawSymbol)) {
      errors.symbol = 'Enter a valid US ticker symbol such as AAPL or BRK.B.'
    }
    return {
      ok: Object.keys(errors).length === 0,
      target: { kind: 'stock', symbol: rawSymbol },
      errors,
    }
  }

  const rawUnderlying = typeof target.underlying === 'string' ? target.underlying.trim().toUpperCase() : ''
  if (!rawUnderlying) {
    errors.underlying = 'Enter an underlying ticker (e.g. AAPL).'
  } else if (!isValidAnalyzerOptionRoot(rawUnderlying)) {
    errors.underlying = 'Enter a valid option underlying ticker such as AAPL or BRK.B.'
  }

  const rawExpiry = typeof target.expiry === 'string' ? target.expiry.trim() : ''
  const expiryCheck = validateExpiryDate(rawExpiry, { now })
  if (!expiryCheck.ok) {
    errors.expiry = expiryCheck.error
  }

  const strikeNum = finiteNumber(target.strike)
  if (strikeNum === null || strikeNum <= 0) {
    errors.strike = 'Enter a positive strike price.'
  } else if (strikeNum > 100_000) {
    errors.strike = 'Strike must be $100,000 or less.'
  } else if (Math.abs(Math.round(strikeNum * 1000) - strikeNum * 1000) > 1e-6) {
    errors.strike = 'Strike allows at most 3 decimal places.'
  }

  const right = text(target.right, 12).toLowerCase()
  if (!VALID_RIGHTS.includes(right)) {
    errors.right = 'Choose call or put.'
  }

  return {
    ok: Object.keys(errors).length === 0,
    target: {
      kind: 'option',
      underlying: rawUnderlying,
      expiry: rawExpiry,
      strike: strikeNum !== null ? Number(strikeNum) : null,
      right: VALID_RIGHTS.includes(right) ? right : 'call',
    },
    errors,
  }
}

export function validateAnalyzeInput(input = {}, { now = new Date() } = {}) {
  const source = plainObject(input)
  const errors = {}
  const targetErrors = []

  const rawTargets = Array.isArray(source.targets) ? source.targets : []
  const validatedTargets = []
  if (rawTargets.length < MIN_TARGETS) {
    errors.targets = `Add at least ${MIN_TARGETS} target to analyze.`
  } else if (rawTargets.length > MAX_TARGETS) {
    errors.targets = `Analyze at most ${MAX_TARGETS} targets at once.`
  }

  let hasTargetError = false
  const seenTargetKeys = new Set()
  for (let i = 0; i < rawTargets.length; i++) {
    const check = validateTarget(rawTargets[i], { now })
    const rowErrors = { ...check.errors }
    if (check.ok) {
      const key = check.target.kind === 'option'
        ? `option:${check.target.underlying}:${check.target.expiry}:${check.target.strike}:${check.target.right}`
        : `stock:${check.target.symbol}`
      if (seenTargetKeys.has(key)) {
        const dupMsg = 'Duplicate target — each target in a request must be unique.'
        if (check.target.kind === 'option') rowErrors.underlying = dupMsg
        else rowErrors.symbol = dupMsg
      } else {
        seenTargetKeys.add(key)
      }
    }
    targetErrors.push(rowErrors)
    if (Object.keys(rowErrors).length > 0) hasTargetError = true
    validatedTargets.push(check.target)
  }
  if (hasTargetError && !errors.targets) {
    errors.targets = 'Fix the highlighted target fields before running analysis.'
  }

  const rawHorizon = text(source.horizon, 24).toLowerCase()
  const horizon = rawHorizon in ANALYZER_HORIZONS ? rawHorizon : ''
  if (!horizon) {
    errors.horizon = 'Choose scalp, intraday, swing, or long-term.'
  }
  const maxHoldDays = holdDaysMax(horizon)

  let holdDays = null
  const rawHoldDays = source.hold_days !== undefined ? source.hold_days : source.holdDays
  if (rawHoldDays !== null && rawHoldDays !== undefined && rawHoldDays !== '') {
    const parsed = finiteNumber(rawHoldDays)
    if (parsed === null || !Number.isInteger(parsed) || parsed < HOLD_DAYS_MIN || parsed > maxHoldDays) {
      errors.hold_days = `Hold days must be a whole number between ${HOLD_DAYS_MIN} and ${maxHoldDays}.`
    } else {
      holdDays = parsed
    }
  }

  const rawReasons = Array.isArray(source.reasons) ? source.reasons : []
  const cleanedReasons = []
  const seenReasons = new Set()
  const unknownReasons = []
  for (const r of rawReasons) {
    const id = text(r, 40).toLowerCase()
    if (!id) continue
    if (!REASON_ID_SET.has(id)) {
      unknownReasons.push(id)
      continue
    }
    if (!seenReasons.has(id)) {
      seenReasons.add(id)
      cleanedReasons.push(id)
    }
  }
  if (unknownReasons.length) {
    errors.reasons = `Unrecognized reason tag: ${unknownReasons.join(', ')}.`
  } else if (cleanedReasons.length > MAX_REASONS) {
    errors.reasons = `Select at most ${MAX_REASONS} reasons.`
  }

  const rawReasoning = typeof source.reasoning === 'string' ? source.reasoning : ''
  if (rawReasoning.length > MAX_REASONING_LENGTH) {
    errors.reasoning = `Reasoning must be ${MAX_REASONING_LENGTH.toLocaleString()} characters or fewer.`
  }

  const hasOptionTarget = validatedTargets.some(t => t.kind === 'option')
  const rawSide = text(source.side ?? 'long', 16).toLowerCase()
  let side = 'long'
  if (!VALID_SIDES.includes(rawSide)) {
    errors.side = 'Choose long or short.'
  } else if (hasOptionTarget && rawSide === 'short') {
    errors.side = 'Options are long call or long put only; switch direction to Long or remove option targets.'
  } else {
    side = rawSide
  }

  const hasExplicitMode = source.mode !== undefined && source.mode !== null && source.mode !== ''
  const rawMode = hasExplicitMode ? text(source.mode, 24).toLowerCase() : DEFAULT_ANALYSIS_MODE
  let mode = DEFAULT_ANALYSIS_MODE
  if (!VALID_MODES.includes(rawMode)) {
    errors.mode = 'Choose portfolio or stock_only mode.'
  } else {
    mode = rawMode
  }

  const rawPortfolioId = source.portfolio_id !== undefined ? source.portfolio_id : source.portfolioId
  let portfolioId = ''
  if (mode === 'portfolio' && rawPortfolioId !== null && rawPortfolioId !== undefined && rawPortfolioId !== '') {
    if (typeof rawPortfolioId !== 'string' || !isValidPortfolioId(rawPortfolioId)) {
      errors.portfolio_id = 'Portfolio ID must be "live" or a valid UUID.'
    } else {
      portfolioId = rawPortfolioId.trim()
    }
  }

  const refreshHistory = source.refresh_history === true || source.refreshHistory === true

  return {
    ok: Object.keys(errors).length === 0 && !hasTargetError,
    errors,
    targetErrors,
    normalized: {
      targets: validatedTargets,
      horizon: horizon || DEFAULT_HORIZON,
      hold_days: holdDays,
      reasons: cleanedReasons,
      reasoning: rawReasoning,
      side,
      ...(hasExplicitMode ? { mode } : {}),
      ...(mode === 'portfolio' && portfolioId ? { portfolio_id: portfolioId } : {}),
      ...(refreshHistory ? { refresh_history: true } : {}),
    },
  }
}

export function buildAnalyzeRequest(input = {}, options = {}) {
  const checked = validateAnalyzeInput(input, options)
  return {
    ok: checked.ok,
    payload: checked.ok ? checked.normalized : null,
    errors: checked.errors,
    targetErrors: checked.targetErrors,
  }
}

// --------------------------------------------------------------------- reasons catalog

export function normalizeReasonsCatalog(raw) {
  const list = Array.isArray(raw)
    ? raw
    : Array.isArray(raw?.reasons)
      ? raw.reasons
      : Array.isArray(raw?.items)
        ? raw.items
        : []

  const out = []
  const seen = new Set()
  for (const entry of list) {
    let id = ''
    let label = ''
    let description = ''
    if (typeof entry === 'string') {
      id = entry.trim().toLowerCase()
    } else if (entry && typeof entry === 'object') {
      id = text(entry.id ?? entry.key ?? entry.code ?? entry.value, 40).toLowerCase()
      label = text(entry.label ?? entry.name, 80)
      description = text(entry.description ?? entry.help, 240)
    }
    if (!id || !REASON_ID_SET.has(id) || seen.has(id)) continue
    seen.add(id)
    const fallback = REASON_BY_ID[id]
    out.push({
      id,
      label: label || fallback.label,
      description: description || fallback.description,
    })
  }
  return out.length ? out : FALLBACK_REASONS.map(item => ({ ...item }))
}

export async function fetchAnalyzeReasons(fetchImpl = globalThis.fetch, { signal } = {}) {
  try {
    const response = await fetchImpl(ANALYZE_REASONS_URL, { cache: 'no-store', signal })
    if (!response.ok) {
      return {
        available: false,
        reasons: FALLBACK_REASONS.map(item => ({ ...item })),
        fallbackUsed: true,
        error: response.status === 404 || response.status === 501
          ? 'Using built-in reason tags (backend reason catalog not available).'
          : `Reason catalog returned HTTP ${response.status}; using built-in reason tags.`,
      }
    }
    const json = await response.json().catch(() => null)
    const normalized = normalizeReasonsCatalog(json)
    const fromBackend = Array.isArray(json) || Array.isArray(json?.reasons) || Array.isArray(json?.items)
    return {
      available: fromBackend,
      reasons: normalized,
      fallbackUsed: !fromBackend,
      error: '',
    }
  } catch (cause) {
    if (cause?.name === 'AbortError') throw cause
    return {
      available: false,
      reasons: FALLBACK_REASONS.map(item => ({ ...item })),
      fallbackUsed: true,
      error: 'Using built-in reason tags (could not reach reason catalog).',
    }
  }
}

// --------------------------------------------------------------------- presentation & formatting

export function presentVerdict(verdict) {
  const key = text(verdict, 16).toLowerCase()
  return VERDICT_META[key] ?? VERDICT_META.wait
}

export function presentCategory(category) {
  const key = text(category, 40).toLowerCase()
  return ASSESSMENT_CATEGORY_META[key] ?? ASSESSMENT_CATEGORY_META.setup_wait
}

/** Gate failures that are about the account, not the market. */
const ACCOUNT_GATE_CODES = new Set(['no_equity', 'size_zero'])

/** True when the gate failed only because something is missing: that is WAIT, never AVOID. */
function gateDataGap(obj) {
  const gate = plainObject(obj.gate)
  const failures = Array.isArray(gate.failures) ? gate.failures : []
  return typeof gate.passed !== 'boolean'
    || failures.some(f => f?.code === 'missing_gate')
    || plainObject(plainObject(obj.assessment).market).data_only === true
    || (failures.length > 0 && failures.every(f => ACCOUNT_GATE_CODES.has(f?.code)))
}

/** How to head the gate block: passed, failed (a real market limit), data (incomplete),
 * portfolio (could not be read) or sizing (does not fit). */
export function presentGate(result) {
  const obj = plainObject(result)
  const gate = normalizeGate(obj.gate)
  if (gate.passed) return { kind: 'passed', failures: [] }
  if (gate.failures.every(f => ACCOUNT_GATE_CODES.has(f.code))) {
    return { kind: gate.failures.some(f => f.code === 'no_equity') ? 'portfolio' : 'sizing', failures: gate.failures }
  }
  return { kind: gateDataGap({ ...obj, gate }) ? 'data' : 'failed', failures: gate.failures }
}

/** A rule's score is a fixed label, not a probability; a model's is its own uncalibrated estimate. */
export function presentConfidence(result) {
  const obj = plainObject(result)
  if (finiteNumber(obj.confidence) === null) return { value: '—', note: 'Not scored: data incomplete' }
  return (obj.confidence_basis ?? (obj.ai?.used ? 'model' : 'rule')) === 'model'
    ? { value: formatConfidence(obj.confidence), note: 'AI estimate · not calibrated' }
    : { value: 'Rule-based', note: 'Fixed rules, not a probability' }
}

const AI_ERROR_TEXT = Object.freeze({
  skipped_missing_data: 'AI review skipped (no charge): market data is incomplete',
  no_api_key: 'Rules only: no AI key is configured',
  spend_cap: 'Rules only: the daily AI spend cap is reached',
  timeout: 'Rules only: the AI review timed out',
  invalid_json: 'Rules only: the AI reply could not be used',
  invalid_schema: 'Rules only: the AI reply could not be used',
  missing_result: 'Rules only: the AI reply skipped this target',
})

export function presentAiStatus(ai) {
  const obj = plainObject(ai)
  if (obj.used === true) return 'AI review used'
  return obj.error ? AI_ERROR_TEXT[obj.error] ?? 'Rules only: the AI review was unavailable' : 'Rules only'
}

/** How long a verdict stays usable on screen. Option premiums move faster than any horizon. */
const RESULT_LIFETIME_MS = Object.freeze({ scalp: 60_000, intraday: 5 * 60_000, swing: 60 * 60_000, long_term: 24 * 60 * 60_000 })
const OPTION_RESULT_LIFETIME_MS = 15 * 60_000

export function resultFreshness({ horizon, hasOption = false, serverAgeMs = 0, receivedAt, now = Date.now() } = {}) {
  const base = RESULT_LIFETIME_MS[horizon] ?? RESULT_LIFETIME_MS.intraday
  const limitMs = hasOption ? Math.min(base, OPTION_RESULT_LIFETIME_MS) : base
  const ageMs = Math.max(0, finiteNumber(serverAgeMs) ?? 0) + Math.max(0, now - (finiteNumber(receivedAt) ?? now))
  return { ageMs, limitMs, expired: ageMs > limitMs }
}

/**
 * Presentation-layer verdict guard: never yields green "DO" styling unless
 * gate.passed === true (with no failures), and in portfolio mode suggested quantity > 0.
 * In stock_only mode, account sizing is omitted so quantity is not required.
 */
export function presentResultVerdict(result) {
  const obj = plainObject(result)
  const rawVerdict = text(obj.verdict ?? obj.verdictMeta?.verdict, 16).toLowerCase()
  const mode = text(obj.mode ?? obj.assessment?.mode ?? DEFAULT_ANALYSIS_MODE, 24).toLowerCase()
  const stockOnly = mode === 'stock_only'
  const gateObj = obj.gate && typeof obj.gate === 'object' && !Array.isArray(obj.gate) ? obj.gate : null
  const gatePassed = Boolean(
    gateObj &&
    gateObj.passed === true &&
    (!Array.isArray(gateObj.failures) || gateObj.failures.length === 0),
  )
  const qty = finiteNumber(obj.risk?.quantity)
  if (rawVerdict === 'do') {
    if (!gatePassed) return gateDataGap(obj) ? VERDICT_META.wait : VERDICT_META.avoid
    if (!stockOnly && (qty === null || qty <= 0)) return VERDICT_META.wait
    return VERDICT_META.do
  }
  return presentVerdict(rawVerdict)
}

export function formatMoney(value, { signed = false, decimals = 2 } = {}) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  const abs = formatNumber(Math.abs(n), decimals)
  if (n < 0) return `−$${abs}`
  if (signed && n > 0) return `+$${abs}`
  return `$${abs}`
}

export function formatPercent(value, { isFraction = false, signed = false, decimals = 2 } = {}) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  const scaled = isFraction ? n * 100 : n
  const abs = formatNumber(Math.abs(scaled), decimals)
  const sign = scaled < 0 ? '−' : signed && scaled > 0 ? '+' : ''
  return `${sign}${abs}%`
}

/** Format spread_pct from backend (always percent units, e.g. 4.878 -> 4.88%). */
export function formatSpreadPct(value, { decimals = 2 } = {}) {
  return formatPercent(value, { isFraction: false, decimals })
}

/** Format implied volatility from backend (always a fraction, e.g. 5.2 -> 520.00%). */
export function formatImpliedVolatility(value, { decimals = 2 } = {}) {
  return formatPercent(value, { isFraction: true, decimals })
}

/** Format iv_percentile from backend (always 0..100 percentile, e.g. 1 -> 1%). */
export function formatIvPercentile(value, { decimals = 0 } = {}) {
  return formatPercent(value, { isFraction: false, decimals })
}

/**
 * Format a percentage field that may arrive as either a fraction (0.04) or
 * percentage points (4.0), using a physical reference fraction (e.g.
 * `(ask - bid) / mid`) when available to disambiguate cleanly.
 */
export function formatRatioOrPercent(value, { referenceFraction = null, defaultFraction = false, signed = false, decimals = 2 } = {}) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  let isFraction = defaultFraction
  const ref = finiteNumber(referenceFraction)
  if (ref !== null && Math.abs(ref) > 1e-6) {
    const distAsFraction = Math.abs(Math.abs(n) - Math.abs(ref))
    const distAsPercent = Math.abs(Math.abs(n) - Math.abs(ref) * 100)
    isFraction = distAsFraction <= distAsPercent
  }
  return formatPercent(n, { isFraction, signed, decimals })
}

export function normalizeRiskPctFraction(riskPct, { equity = null, riskDollars = null } = {}) {
  const n = finiteNumber(riskPct)
  if (n === null || n <= 0) return null
  const eq = finiteNumber(equity)
  const dollars = finiteNumber(riskDollars)
  if (eq !== null && eq > 0 && dollars !== null && dollars > 0) {
    const expectedFraction = dollars / eq
    const distAsFraction = Math.abs(n - expectedFraction)
    const distAsPercent = Math.abs(n / 100 - expectedFraction)
    return distAsFraction <= distAsPercent ? n : n / 100
  }
  // Bullward's engine stores risk_pct as a fraction (e.g. 0.01 = 1%, max 0.05).
  return n > 0.25 ? n / 100 : n
}

export function formatGreek(value, { decimals = 4, signed = true } = {}) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  const abs = formatNumber(Math.abs(n), decimals)
  if (n < 0) return `−${abs}`
  if (signed && n > 0) return `+${abs}`
  return abs
}

export function formatDuration(horizon, holdDays = null) {
  const info = ANALYZER_HORIZONS[horizon] ?? getHorizon(horizon)
  const days = finiteNumber(holdDays)
  if (days !== null && Number.isInteger(days) && days >= 1) {
    const unit = days === 1 ? 'day' : 'days'
    return `${info.label} · ${days} ${unit}`
  }
  return `${info.label} (${info.intervalText})`
}

export function formatQuoteAge(ms) {
  const n = finiteNumber(ms)
  if (n === null || n < 0) return '—'
  if (n < 1000) return `${Math.round(n)} ms`
  const seconds = n / 1000
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`
  const minutes = Math.floor(seconds / 60)
  const remSeconds = Math.round(seconds % 60)
  if (minutes < 60) return remSeconds ? `${minutes}m ${remSeconds}s` : `${minutes}m`
  const hours = Math.floor(minutes / 60)
  const remMinutes = minutes % 60
  if (hours >= 48) return `${Math.floor(hours / 24)}d ${hours % 24}h`
  return remMinutes ? `${hours}h ${remMinutes}m` : `${hours}h`
}

export function formatConfidence(value) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  const clamped = Math.max(0, Math.min(1, n))
  return `${Math.round(clamped * 100)}%`
}

export function formatInteger(value) {
  const n = finiteNumber(value)
  if (n === null) return '—'
  return Math.round(n).toLocaleString('en-US')
}

export function formatTargetLabel(target) {
  const t = plainObject(target)
  if (t.kind === 'option') {
    const underlying = text(t.underlying, 20).toUpperCase() || 'OPTION'
    const expiry = text(t.expiry, 20)
    const strike = finiteNumber(t.strike)
    const strikeText = strike !== null ? `$${Number(strike.toFixed(3))}` : ''
    const right = text(t.right, 10).toLowerCase() === 'put' ? 'Put' : 'Call'
    return [underlying, expiry, strikeText, right].filter(Boolean).join(' ')
  }
  return text(t.symbol, 20).toUpperCase() || 'Unknown symbol'
}

export function prettyFactKey(key) {
  return String(key)
    .replace(/_/g, ' ')
    .replace(/\b(pct|iv|dte|oi|rsi|macd|vwap|sma|ema|atr|ms)\b/gi, match => match.toUpperCase())
    .replace(/^./, ch => ch.toUpperCase())
}

export function formatFactValue(key, value) {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  if (typeof value === 'number') {
    const k = String(key).toLowerCase()
    if (k.endsWith('_time_ms') || k.endsWith('ts_ms')) return formatTimestamp(new Date(value).toISOString())
    if (k.endsWith('_ms')) return formatQuoteAge(value)
    if (k.includes('pct') || k.includes('percent') || k === 'change_pct') {
      return formatPercent(value, { signed: k.includes('change') || k.includes('distance') })
    }
    if (k === 'size' || k.endsWith('_size') || k.includes('volume') || k.includes('interest') || k === 'bars' || k === 'count') {
      return formatInteger(value)
    }
    if (k === 'extension_atr' || (k.endsWith('_atr') && k !== 'atr') || k.includes('atr_multiple')) {
      const abs = formatNumber(Math.abs(value), 2)
      const sign = value < 0 ? '−' : k.includes('extension') && value > 0 ? '+' : ''
      return `${sign}${abs}× ATR`
    }
    if (/(price|last|bid|ask|open|high|low|close|support|resistance|vwap|sma|ema|atr|stop|target|level)/.test(k)) {
      return formatMoney(value)
    }
    return Number(value).toLocaleString('en-US', { maximumFractionDigits: 4 })
  }
  if (Array.isArray(value)) {
    return value.map(item => (typeof item === 'object' && item !== null ? JSON.stringify(item) : String(item))).join(', ')
  }
  if (typeof value === 'object') {
    return Object.entries(value)
      .filter(([, v]) => v !== null && v !== undefined && v !== '')
      .map(([k, v]) => `${prettyFactKey(k)}: ${formatFactValue(k, v)}`)
      .join(' · ')
  }
  return String(value)
}

// --------------------------------------------------------------------- response normalization

export function isUnauthorizedSchwabState(state, source = '') {
  const s = text(state, 40).toLowerCase()
  if (!s || s === 'ok' || s === 'expiring') return false
  if (STRICT_UNAUTHORIZED_STATES.has(s)) {
    return !source || source === 'schwab' || s === 'unauthorized'
  }
  return source === 'schwab' && UNAUTHORIZED_SCHWAB_STATES.has(s)
}

export function normalizeDataStatus(raw, stale = false) {
  const obj = plainObject(raw)
  const source = text(obj.source, 32).toLowerCase()
  const sourceLabel = source === 'schwab' ? 'Schwab' : source === 'webull' ? 'Webull' : source ? source : 'Unknown source'
  const delayed = obj.delayed === true
  const quoteAgeMs = finiteNumber(obj.quote_age_ms)
  const schwabState = text(obj.schwab_state, 40).toLowerCase()
  const notes = stringList(obj.notes)
  const unauthorized = isUnauthorizedSchwabState(schwabState, source)
  const degraded = Boolean(stale) || delayed || unauthorized

  return {
    source,
    sourceLabel,
    delayed,
    quoteAgeMs,
    schwabState,
    notes,
    unauthorized,
    degraded,
  }
}

export function buildDataBanners(dataStatus, stale = false, results = []) {
  const status = dataStatus && typeof dataStatus === 'object' ? dataStatus : normalizeDataStatus(null, stale)
  const banners = []

  const targets = Array.isArray(results) ? results : []
  // Name the targets a data fault belongs to: the others keep their own verdict.
  const affected = codes => {
    const names = targets.filter(r => codes.includes(r?.assessment?.data?.status)).map(r => r.targetLabel)
    return names.length && names.length < targets.length ? `${names.join(', ')}: ` : ''
  }
  if (stale) {
    banners.push({
      id: 'stale-data',
      severity: 'warn',
      icon: '!',
      title: 'Stale or missing quotes',
      detail: `${affected(['stale', 'unavailable', 'unauthorized', 'unsupported', 'error', 'rate_limited'])}no fresh quote, so the verdict is held to WAIT.`,
    })
  }

  const anyDelayedOption = targets.some(r => r?.facts?.option?.delayed === true)
  if (status.delayed || anyDelayedOption) {
    banners.push({
      id: 'delayed-data',
      severity: 'warn',
      icon: '!',
      title: 'Delayed quotes',
      detail: `${affected(['delayed'])}${status.sourceLabel} reported delayed quotes${status.quoteAgeMs !== null ? ` (quote age ${formatQuoteAge(status.quoteAgeMs)})` : ''}. Delayed feeds cannot produce a "DO" verdict.`,
    })
  }

  if (status.unauthorized) {
    banners.push({
      id: 'unauthorized-data',
      severity: 'bad',
      icon: '⊘',
      title: 'Market data authorization required',
      detail: `Schwab status is "${status.schwabState}". Re-authorize Schwab in Technical settings for real-time quotes.`,
    })
  } else if (status.schwabState === 'expiring') {
    banners.push({
      id: 'schwab-expiring',
      severity: 'info',
      icon: 'i',
      title: 'Schwab token expiring soon',
      detail: 'Your Schwab OAuth refresh token is nearing expiry. Re-authorize soon to avoid falling back to delayed data.',
    })
  } else if (status.source === 'webull' && status.schwabState && status.schwabState !== 'ok') {
    banners.push({
      id: 'webull-fallback',
      severity: 'info',
      icon: 'i',
      title: 'Using Webull market data',
      detail: `Schwab status is "${status.schwabState}"; quotes were served via Webull.`,
    })
  }

  for (let i = 0; i < status.notes.length; i++) {
    banners.push({
      id: `status-note-${i}`,
      severity: status.degraded ? 'warn' : 'info',
      icon: status.degraded ? '!' : 'i',
      title: 'Data feed note',
      detail: status.notes[i],
    })
  }

  return banners
}

function normalizeOverride(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return {
    enabled: raw.enabled === true,
    quantity: finiteNumber(raw.quantity) ?? 0,
    premium: finiteNumber(raw.premium),
    premium_pct: finiteNumber(raw.premium_pct),
    loss_at_stop: finiteNumber(raw.loss_at_stop),
    stop_risk_pct: finiteNumber(raw.stop_risk_pct),
    reason: text(raw.reason, 240) || null,
  }
}

function normalizeHolding(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return {
    direction: text(raw.direction, 16).toLowerCase() || null,
    shares: finiteNumber(raw.shares) ?? 0,
    contracts: finiteNumber(raw.contracts) ?? 0,
    value: finiteNumber(raw.value),
    pct_of_equity: finiteNumber(raw.pct_of_equity),
    max_pct: finiteNumber(raw.max_pct),
  }
}

export function normalizeGate(rawGate) {
  const hasObject = Boolean(rawGate && typeof rawGate === 'object' && !Array.isArray(rawGate))
  const g = hasObject ? rawGate : {}
  const failures = Array.isArray(g.failures)
    ? g.failures
        .filter(item => item && typeof item === 'object')
        .map(item => ({
          code: text(item.code, 80) || 'gate_failure',
          label: text(item.label, 140) || text(item.code, 80) || 'Safety gate failed',
          detail: text(item.detail ?? item.message, 400),
        }))
    : []
  const missing = !hasObject || typeof g.passed !== 'boolean'
  if (missing && failures.length === 0) {
    failures.push({
      code: 'missing_gate',
      label: 'Safety gate status missing',
      detail: 'No safety gate result was returned; treated as failed.',
    })
  }
  const passed = failures.length === 0 && g.passed === true
  return { passed, failures }
}

function normalizeRisk(rawRisk) {
  const r = plainObject(rawRisk)
  const equity = finiteNumber(r.equity)
  const riskDollars = finiteNumber(r.risk_dollars)
  const rawRiskPct = finiteNumber(r.risk_pct)
  const riskPct = normalizeRiskPctFraction(rawRiskPct, { equity, riskDollars })
  const quantity = finiteNumber(r.quantity)
  const exitProfile = r.exit_profile && typeof r.exit_profile === 'object' && !Array.isArray(r.exit_profile)
    ? { ...r.exit_profile }
    : null

  return {
    equity,
    risk_pct: riskPct,
    risk_dollars: riskDollars,
    quantity: quantity !== null ? Math.max(0, Math.trunc(quantity)) : null,
    entry: finiteNumber(r.entry),
    stop: finiteNumber(r.stop),
    target: finiteNumber(r.target),
    loss_at_stop: finiteNumber(r.loss_at_stop),
    max_loss: finiteNumber(r.max_loss),
    notional: finiteNumber(r.notional),
    break_even: finiteNumber(r.break_even),
    small_portfolio_override: normalizeOverride(r.small_portfolio_override),
    exit_profile: exitProfile,
    exit_profile_text: exitProfile ? formatExitProfile(exitProfile) : '',
    note: text(r.note, 900) || null,
  }
}

function normalizeFlaws(rawFlaws) {
  if (!Array.isArray(rawFlaws)) return []
  return rawFlaws
    .map(item => {
      if (typeof item === 'string') {
        const clean = item.trim().slice(0, 400)
        return clean ? { ...FLAW_SEVERITY_META.medium, text: clean } : null
      }
      if (!item || typeof item !== 'object') return null
      const clean = text(item.text ?? item.detail ?? item.message, 400)
      if (!clean) return null
      const sevKey = text(item.severity, 16).toLowerCase()
      const meta = FLAW_SEVERITY_META[sevKey] ?? FLAW_SEVERITY_META.medium
      return { ...meta, text: clean }
    })
    .filter(Boolean)
    .sort((a, b) => a.rank - b.rank)
}

function normalizeOptionFacts(rawOption) {
  if (!rawOption || typeof rawOption !== 'object' || Array.isArray(rawOption)) return null
  const o = rawOption
  return {
    underlying_price: finiteNumber(o.underlying_price),
    strike: finiteNumber(o.strike),
    distance_pct: finiteNumber(o.distance_pct),
    dte: finiteNumber(o.dte),
    bid: finiteNumber(o.bid),
    ask: finiteNumber(o.ask),
    spread_pct: finiteNumber(o.spread_pct),
    volume: finiteNumber(o.volume),
    open_interest: finiteNumber(o.open_interest),
    iv: finiteNumber(o.iv),
    iv_percentile: finiteNumber(o.iv_percentile),
    iv_recent_rank: finiteNumber(o.iv_recent_rank),
    iv_samples: finiteNumber(o.iv_samples),
    iv_history_days: finiteNumber(o.iv_history_days),
    delta: finiteNumber(o.delta),
    gamma: finiteNumber(o.gamma),
    theta: finiteNumber(o.theta),
    vega: finiteNumber(o.vega),
    expected_move: finiteNumber(o.expected_move),
    expected_move_hold: finiteNumber(o.expected_move_hold),
    hold_days_used: finiteNumber(o.hold_days_used),
    theta_hold_pct: finiteNumber(o.theta_hold_pct),
    leaps: o.leaps === true,
    break_even: finiteNumber(o.break_even),
    max_loss: finiteNumber(o.max_loss),
    quote_age_ms: finiteNumber(o.quote_age_ms),
    source: text(o.source, 40),
    delayed: o.delayed === true,
  }
}

function normalizeFacts(rawFacts) {
  const f = plainObject(rawFacts)
  const rawBacktest = plainObject(f.backtest)
  const rawScorecard = rawBacktest.scorecard && typeof rawBacktest.scorecard === 'object' && !Array.isArray(rawBacktest.scorecard)
    ? rawBacktest.scorecard
    : null
  const backtest = {
    scorecard: rawScorecard ? normalizeScorecard(rawScorecard) : null,
    rawScorecard,
    note: text(rawBacktest.note, 400),
  }

  return {
    price: plainObject(f.price),
    levels: plainObject(f.levels),
    trend: plainObject(f.trend),
    backtest,
    news: plainObject(f.news),
    earnings: f.earnings && typeof f.earnings === 'object' && !Array.isArray(f.earnings) ? f.earnings : null,
    option: normalizeOptionFacts(f.option),
    longTerm: f.long_term && typeof f.long_term === 'object' && !Array.isArray(f.long_term) ? f.long_term : null,
  }
}

function normalizeTargetEcho(rawTarget) {
  const t = plainObject(rawTarget)
  if (text(t.kind, 16).toLowerCase() === 'option' || (t.underlying && t.expiry)) {
    return {
      kind: 'option',
      underlying: text(t.underlying, 20).toUpperCase(),
      expiry: text(t.expiry, 20),
      strike: finiteNumber(t.strike),
      right: text(t.right, 12).toLowerCase() === 'put' ? 'put' : 'call',
    }
  }
  const rawSide = text(t.side, 16).toLowerCase()
  return {
    kind: 'stock',
    symbol: text(t.symbol, 20).toUpperCase(),
    side: rawSide === 'short' ? 'short' : 'long',
  }
}

function normalizePlan(rawPlan, rawRisk) {
  const p = rawPlan && typeof rawPlan === 'object' && !Array.isArray(rawPlan)
    ? rawPlan
    : plainObject(rawRisk)
  const exitProfile = p.exit_profile && typeof p.exit_profile === 'object' && !Array.isArray(p.exit_profile)
    ? { ...p.exit_profile }
    : null
  return {
    entry: finiteNumber(p.entry),
    stop: finiteNumber(p.stop),
    target: finiteNumber(p.target),
    break_even: finiteNumber(p.break_even),
    reward_risk: finiteNumber(p.reward_risk),
    exit_profile: exitProfile,
    exit_profile_text: exitProfile ? formatExitProfile(exitProfile) : '',
    note: text(p.note, 900) || null,
  }
}

function normalizeAssessment(rawAssessment, { mode, verdict, gate, risk, facts, cached = false, held = null }) {
  const a = plainObject(rawAssessment)
  const stockOnly = mode === 'stock_only'
  const categoryKey = held?.category || text(a.category, 40).toLowerCase() || (
    verdict === 'do' ? 'actionable' : verdict === 'avoid' ? 'setup_avoid' : 'setup_wait'
  )
  const categoryMeta = presentCategory(categoryKey)
  const rawNext = plainObject(a.next_action)
  const nextAction = held ? { kind: 'retry', label: 'Run the analysis again.', retry_helps: true, retry_note: '' } : {
    kind: text(rawNext.kind, 40).toLowerCase() || 'review_setup',
    label: text(rawNext.label, 300),
    retry_helps: rawNext.retry_helps === true,
    retry_note: text(rawNext.retry_note, 300),
  }
  const rawMarket = plainObject(a.market)
  const marketFailures = Array.isArray(rawMarket.failures)
    ? rawMarket.failures
        .filter(item => item && typeof item === 'object')
        .map(item => ({
          code: text(item.code, 80) || 'gate_failure',
          label: text(item.label, 140) || text(item.code, 80) || 'Gate failed',
          detail: text(item.detail ?? item.message, 400),
        }))
    : gate.failures
  const market = {
    status: text(rawMarket.status, 24).toLowerCase() || (gate.passed ? (verdict === 'do' ? 'pass' : 'caution') : 'fail'),
    verdict: held?.market ?? (text(rawMarket.verdict, 16).toLowerCase() || verdict),
    gate_passed: typeof rawMarket.gate_passed === 'boolean' ? rawMarket.gate_passed : gate.passed,
    data_only: rawMarket.data_only === true,
    failures: marketFailures,
    summary: text(rawMarket.summary, 300),
  }
  let portfolio = null
  if (!stockOnly) {
    const rawPort = plainObject(a.portfolio)
    const pFailures = Array.isArray(rawPort.failures)
      ? rawPort.failures
          .filter(item => item && typeof item === 'object')
          .map(item => ({
            code: text(item.code, 80) || 'sizing_failure',
            label: text(item.label, 140) || text(item.code, 80) || 'Sizing limit',
            detail: text(item.detail ?? item.message, 400),
          }))
      : []
    const defaultStatus = pFailures.some(f => f.code === 'no_equity')
      ? 'unavailable'
      : (pFailures.length || (risk && (risk.quantity === null || risk.quantity <= 0)))
        ? 'constrained'
        : 'fits'
    portfolio = {
      status: text(rawPort.status, 24).toLowerCase() || defaultStatus,
      portfolio_id: text(rawPort.portfolio_id, 64) || null,
      failures: pFailures,
      exposure: text(rawPort.exposure, 24).toLowerCase() || null,
      holding: normalizeHolding(rawPort.holding),
      open_positions: finiteNumber(rawPort.open_positions),
      max_positions: finiteNumber(rawPort.max_positions),
      summary: text(rawPort.summary, 300),
    }
  }
  const rawData = plainObject(a.data)
  const data = {
    status: text(rawData.status, 32).toLowerCase() || 'ok',
    quote_source: text(rawData.quote_source, 32).toLowerCase() || null,
    quote_as_of: safeIso(rawData.quote_as_of),
    quote_age_ms: finiteNumber(rawData.quote_age_ms),
    quote_delayed: rawData.quote_delayed === true,
    market_session: text(rawData.market_session, 24).toLowerCase() || null,
    history_interval: text(rawData.history_interval, 16) || null,
    history_status: text(rawData.history_status, 32).toLowerCase() || null,
    history_source: text(rawData.history_source, 32).toLowerCase() || null,
    history_bars: finiteNumber(rawData.history_bars),
    history_as_of: safeIso(rawData.history_as_of),
    history_recovered: rawData.history_recovered === true,
    missing_coverage: stringList(rawData.missing_coverage, 12, 240),
    from_verdict_cache: Boolean(cached),
  }
  return {
    mode,
    verdict,
    category: categoryMeta.category,
    categoryMeta,
    primary_reason: held?.reason || text(a.primary_reason, 300),
    next_action: nextAction,
    market,
    portfolio,
    data,
  }
}

// A target's own data fault, as the backend reported it. Response-level flags describe the worst target, so they only
// apply to results without an assessment of their own.
const TARGET_DATA_FAULTS = new Set(['stale', 'delayed', 'unauthorized', 'unavailable', 'unsupported', 'missing_history', 'stale_history', 'error', 'rate_limited'])

export function normalizeAnalyzeResult(raw, { dataStatus = null, stale = false, mode: responseMode = null, cached = false } = {}) {
  const r = plainObject(raw)
  const rawMode = text(r.mode ?? r.assessment?.mode ?? responseMode ?? DEFAULT_ANALYSIS_MODE, 24).toLowerCase()
  const mode = rawMode === 'stock_only' ? 'stock_only' : 'portfolio'
  const stockOnly = mode === 'stock_only'
  const target = normalizeTargetEcho(r.target)
  const gate = normalizeGate(r.gate)
  const risk = stockOnly ? null : normalizeRisk(r.risk)
  const plan = normalizePlan(r.plan, r.risk)
  const facts = normalizeFacts(r.facts)
  const rawAi = plainObject(r.ai)
  const ai = {
    used: rawAi.used === true,
    model: text(rawAi.model, 120) || null,
    overridden_by_gate: rawAi.overridden_by_gate === true,
    error: text(rawAi.error, 300) || null,
  }

  const status = dataStatus || normalizeDataStatus(null, stale)
  const ownDataStatus = text(plainObject(plainObject(r.assessment).data).status, 32).toLowerCase()
  const dataDegraded = facts.option?.delayed === true
    || (ownDataStatus ? TARGET_DATA_FAULTS.has(ownDataStatus) : Boolean(stale) || status.degraded)
  const dataGap = dataDegraded || (!gate.passed && gateDataGap({ gate, assessment: r.assessment }))

  let verdict = text(r.verdict, 16).toLowerCase()
  if (!['do', 'wait', 'avoid'].includes(verdict)) {
    verdict = gate.passed || dataGap ? 'wait' : 'avoid'
  }
  let held = null       // set when this guard, not the backend, changed the verdict: the whole card must agree

  let reasoningSummary = text(r.reasoning_summary, 1200)
  const extraNotes = []

  if (gate.failures.some(f => f.code === 'missing_gate')) {
    extraNotes.push('Safety gate status was missing from the response and treated as failed.')
  }

  // Enforce contract invariants defensively: gate failure never yields "do".
  if (!gate.passed && verdict === 'do') {
    verdict = dataGap ? 'wait' : 'avoid'
    ai.overridden_by_gate = true
    extraNotes.push('Verdict downgraded because one or more safety gates failed.')
    held = { category: dataGap ? 'insufficient_data' : 'setup_avoid', market: verdict, reason: gate.failures[0].detail || gate.failures[0].label }
  }

  // Stale, delayed, or unauthorized data forces "wait" over "do".
  if (dataDegraded && verdict === 'do') {
    verdict = 'wait'
    extraNotes.push('Verdict held to WAIT because market data is stale, delayed, or unauthorized.')
    held = { category: 'insufficient_data', market: 'wait', reason: 'The market data for this target is stale, delayed or missing.' }
  }

  // In portfolio mode, an actionable "do" requires a positive suggested position size.
  if (!stockOnly && verdict === 'do' && (risk.quantity === null || risk.quantity <= 0)) {
    verdict = 'wait'
    extraNotes.push('Verdict held to WAIT because suggested position size is 0 or unavailable.')
    held = { category: 'portfolio_constraint', reason: 'The suggested position size is 0 or unavailable.' }
  }

  if (extraNotes.length) {
    reasoningSummary = [reasoningSummary, ...extraNotes].filter(Boolean).join(' ')
  }

  const rawConfidence = finiteNumber(r.confidence)
  const confidence = rawConfidence !== null ? Math.max(0, Math.min(1, rawConfidence)) : null
  const assessment = normalizeAssessment(r.assessment, { mode, verdict, gate, risk, facts, cached, held })

  const normalized = {
    target,
    mode,
    cached: Boolean(cached),
    targetLabel: formatTargetLabel(target),
    verdict,
    verdictMeta: presentVerdict(verdict),
    confidence: held?.category === 'insufficient_data' ? null : confidence,
    confidence_basis: ['rule', 'model'].includes(r.confidence_basis) ? r.confidence_basis : null,
    headline: held ? `${presentVerdict(verdict).shortLabel} on ${formatTargetLabel(target)}: ${held.reason}` : text(r.headline, 300) || `${presentVerdict(verdict).label} on ${formatTargetLabel(target)}`,
    gate,
    risk,
    plan,
    flaws: normalizeFlaws(r.flaws),
    would_change_if: stringList(r.would_change_if, 20, 300),
    reasoning_summary: reasoningSummary,
    facts,
    ai,
    assessment,
  }
  normalized.verdictMeta = presentResultVerdict(normalized)
  return normalized
}

export function normalizeAnalyzeResponse(raw) {
  const obj = plainObject(raw)
  const stale = obj.stale === true
  const cached = obj.cached === true
  const ageMs = Math.max(0, finiteNumber(obj.age_ms) ?? 0)
  const rawMode = text(obj.mode ?? DEFAULT_ANALYSIS_MODE, 24).toLowerCase()
  const mode = rawMode === 'stock_only' ? 'stock_only' : 'portfolio'
  const dataStatus = normalizeDataStatus(obj.data_status, stale)
  const rawResults = Array.isArray(obj.results) ? obj.results : []
  const results = rawResults.map(item => normalizeAnalyzeResult(item, { dataStatus, stale, mode, cached }))
  const banners = buildDataBanners(dataStatus, stale, results)
  const notes = stringList(obj.notes, 20, 400)

  return {
    generatedAt: safeIso(obj.generated_at),
    mode,
    cached,
    ageMs,
    stale,
    dataStatus,
    banners,
    results,
    notes,
  }
}

function extractHttpError(data, status) {
  if (typeof data?.detail === 'string' && data.detail.trim()) return data.detail.trim()
  if (Array.isArray(data?.detail) && data.detail.length) {
    const parts = data.detail
      .map(item => {
        if (typeof item === 'string') return item
        const loc = Array.isArray(item?.loc) ? item.loc.filter(p => p !== 'body').join('.') : ''
        const msg = typeof item?.msg === 'string' ? item.msg : ''
        return [loc, msg].filter(Boolean).join(': ')
      })
      .filter(Boolean)
    if (parts.length) return parts.join('; ')
  }
  return `Analysis request failed (HTTP ${status}).`
}

export async function runAnalyze(payload, fetchImpl = globalThis.fetch, { signal } = {}) {
  try {
    const response = await fetchImpl(ANALYZE_URL, {
      method: 'POST',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    })
    const json = await response.json().catch(() => null)
    if (!response.ok) {
      if (response.status === 404 || response.status === 501) {
        return {
          ok: false,
          unavailable: true,
          aborted: false,
          status: response.status,
          data: null,
          error: 'Trade Analyzer is not available on this backend yet. No orders were placed.',
        }
      }
      return {
        ok: false,
        unavailable: false,
        aborted: false,
        status: response.status,
        data: null,
        error: extractHttpError(json, response.status),
      }
    }
    if (!json || typeof json !== 'object' || Array.isArray(json)) {
      return {
        ok: false,
        unavailable: false,
        aborted: false,
        status: response.status,
        data: null,
        error: 'Trade Analyzer returned an unexpected response format. No orders were placed.',
      }
    }
    return {
      ok: true,
      unavailable: false,
      aborted: false,
      status: response.status,
      data: normalizeAnalyzeResponse(json),
      error: '',
    }
  } catch (cause) {
    if (cause?.name === 'AbortError') {
      return {
        ok: false,
        unavailable: false,
        aborted: true,
        status: 0,
        data: null,
        error: 'Analysis cancelled.',
      }
    }
    return {
      ok: false,
      unavailable: true,
      aborted: false,
      status: 0,
      data: null,
      error: 'Could not reach the Trade Analyzer service. Check that the backend is running; no orders were placed.',
    }
  }
}

// --------------------------------------------------------------------- Make a paper plan

/**
 * Determine whether "Make a paper plan" should be visible and enabled for a
 * normalized analyzer result.
 * - Hidden for verdict === 'avoid'.
 * - Enabled ONLY for a long stock target with verdict 'do' or 'wait', a valid
 *   symbol, and suggested quantity > 0.
 * - Disabled with a clear explanation for option contracts, short stocks,
 *   invalid symbols, or zero/missing quantity.
 */
export function canMakePaperPlan(result, { horizon = null, expired = false } = {}) {
  if (!result || typeof result !== 'object') {
    return { visible: false, enabled: false, reason: 'No analysis result.' }
  }
  if (text(result.mode ?? result.assessment?.mode, 24).toLowerCase() === 'stock_only') {
    return {
      visible: false,
      enabled: false,
      reason: 'Switch to My portfolio to size this setup and create a paper plan.',
    }
  }
  const rawVerdict = text(result.verdict, 16).toLowerCase()
  if (rawVerdict === 'avoid') {
    return { visible: false, enabled: false, reason: 'Hidden when verdict is AVOID.' }
  }
  if (rawVerdict !== 'do' && rawVerdict !== 'wait') {
    return { visible: false, enabled: false, reason: 'Unsupported verdict.' }
  }
  const effectiveVerdict = presentResultVerdict(result).verdict
  if (effectiveVerdict === 'avoid') {
    return { visible: false, enabled: false, reason: 'Hidden when safety gates fail.' }
  }

  if (expired) {
    return { visible: true, enabled: false, reason: 'This analysis is out of date. Run it again before making a plan.' }
  }

  const target = plainObject(result.target)
  const isOption = target.kind === 'option' || Boolean(target.underlying && target.expiry)
  const isShortStock = !isOption && text(target.side, 16).toLowerCase() === 'short'
  if (isOption || target.kind !== 'stock' || isShortStock) {
    return {
      visible: true,
      enabled: false,
      reason: UNSUPPORTED_PAPER_PLAN_REASON,
    }
  }

  if (!isValidSymbol(target.symbol)) {
    return { visible: true, enabled: false, reason: 'Target symbol is not valid for paper automation.' }
  }

  const quantity = finiteNumber(result.risk?.quantity)
  if (quantity === null || quantity <= 0) {
    return {
      visible: true,
      enabled: false,
      reason: 'Suggested quantity must be at least 1 share before creating a paper plan.',
    }
  }

  return {
    visible: true,
    enabled: true,
    reason: horizon === 'long_term'
      ? 'Opens the paper order ticket for this stock: long-term holds are placed and managed manually (nothing is ordered automatically).'
      : 'Opens Paper Trade automation with this symbol and horizon pre-filled (nothing starts automatically).',
  }
}

/**
 * Build the navigation payload for "Make a paper plan":
 * - symbol (stock symbol or option underlying)
 * - horizon (normalized scalp | intraday | swing)
 * - interval (horizon's default interval: 1m | 15m | 1d)
 * - strategy: null (always left to the user)
 * - suggestedRiskPct (fraction, e.g. 0.01, or null)
 * - autoStart: false (never starts automation automatically)
 * - href (canonical Automation route with pre-fill query params)
 */
export function buildPaperPlanPayload(result, { horizon = DEFAULT_HORIZON, expired = false } = {}) {
  const eligibility = canMakePaperPlan(result, { horizon, expired })
  if (!eligibility.enabled) return null

  const target = plainObject(result.target)
  const isOption = target.kind === 'option'
  const symbol = normalizeSymbol(isOption ? target.underlying : target.symbol)
  if (horizon === 'long_term') {
    // The automation engine does not run months-long holds: open the manual paper order ticket instead.
    return {
      symbol, horizon: 'long_term', interval: '1d', strategy: null, suggestedRiskPct: null,
      targetKind: 'stock', option: null, autoStart: false, orderTicket: true,
      href: chartHref({ symbol }) + '#manual-order',
    }
  }
  const normalizedHorizon = normalizeHorizon(horizon, DEFAULT_HORIZON)
  const interval = getHorizon(normalizedHorizon).defaultInterval
  const risk = plainObject(result.risk)
  const suggestedRiskPct = normalizeRiskPctFraction(risk.risk_pct, {
    equity: risk.equity,
    riskDollars: risk.risk_dollars,
  })

  const href = routeHref('automation', {
    symbol,
    horizon: normalizedHorizon,
    interval,
    riskPct: suggestedRiskPct,
  })

  return {
    symbol,
    horizon: normalizedHorizon,
    interval,
    strategy: null,
    suggestedRiskPct,
    targetKind: isOption ? 'option' : 'stock',
    option: isOption
      ? {
          underlying: symbol,
          expiry: text(target.expiry, 20),
          strike: finiteNumber(target.strike),
          right: text(target.right, 12).toLowerCase() === 'put' ? 'put' : 'call',
        }
      : null,
    autoStart: false,
    href,
  }
}

/**
 * Parse optional Paper Trade automation pre-fill parameters from a URL search
 * string (e.g. `?source=automation&symbol=AAPL&horizon=swing&interval=1d&risk_pct=0.01`).
 */
export function parseAutomationPlanParams(search = '') {
  const params = new URLSearchParams(typeof search === 'string' ? search : '')
  const rawSymbol = params.get('symbol')
  const symbol = rawSymbol && isValidSymbol(rawSymbol) ? normalizeSymbol(rawSymbol) : null

  const rawHorizon = text(params.get('horizon'), 24).toLowerCase()
  const horizon = rawHorizon in HORIZONS ? rawHorizon : null

  const rawInterval = text(params.get('interval'), 16).toLowerCase()
  const allowedIntervals = new Set(['1m', '5m', '15m', '1h', '1d'])
  const interval = allowedIntervals.has(rawInterval)
    ? rawInterval
    : horizon
      ? getHorizon(horizon).defaultInterval
      : null

  const rawRiskPct = finiteNumber(params.get('risk_pct'))
  const riskPct = rawRiskPct !== null && rawRiskPct > 0 && rawRiskPct <= 0.25 ? rawRiskPct : null

  return {
    symbol,
    horizon,
    interval,
    riskPct,
    prefilled: Boolean(horizon || riskPct !== null),
  }
}
