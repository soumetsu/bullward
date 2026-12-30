/**
 * Local accounts, onboarding preferences and portfolio switching helpers.
 *
 * Accounts are local workstation profiles that may carry a password. The session lives in an HttpOnly cookie set by
 * the backend, so this module never sees or stores a token. Pure helpers are exported for node tests.
 */
import { postJson, putJson, requestJson } from './api.js'
import { dayChange, money } from './portfolioFormatting.js'

export const ALL_PORTFOLIOS = '__all__'
export const AUTH_CHANGED_KEY = 'bullward-auth-changed'
export const PROFILE_KEY = 'invest-workspace-profile'
export const portfolioKey = profileId => `invest-workspace-portfolio-${profileId}`
export const positionsScopeKey = profileId => `bullward-positions-scope-${profileId}`
export const onboardingSkippedKey = profileId => `bullward-onboarding-skipped-${profileId}`
export const SIGN_IN_TARGET_KEY = 'bullward-sign-in-profile'

// Mirrors backend/auth.py LOGIN_PATTERN and validate_password so errors show before a round trip.
export const LOGIN_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._+@-]{2,127}$/
export const PASSWORD_MIN = 10
export const PASSWORD_MAX = 256

// ---------------------------------------------------------------- API (cookie session, same origin)

export const fetchCurrentAccount = signal => requestJson('/api/auth/current', { signal })
export const signUp = payload => postJson('/api/auth/sign-up', payload)
export const signIn = payload => postJson('/api/auth/sign-in', payload)
export async function signOut() {
  const response = await fetch('/api/auth/sign-out', { method: 'POST', cache: 'no-store' })
  if (!response.ok && response.status !== 204) throw new Error(`Sign out failed (HTTP ${response.status}).`)
}
export const loadPreferences = (profileId, signal) =>
  requestJson(`/api/profiles/${encodeURIComponent(profileId)}/preferences`, { signal })
export const savePreferences = (profileId, preferences) =>
  putJson(`/api/profiles/${encodeURIComponent(profileId)}/preferences`, preferencesPayload(preferences))

/** Tell other tabs and pop-outs that the session changed so they re-read /api/auth/current. */
export function broadcastAuthChange(storage = globalThis.localStorage) {
  try { storage?.setItem(AUTH_CHANGED_KEY, String(Date.now())) } catch { /* storage blocked */ }
}

// ---------------------------------------------------------------- sign-up validation

const PASSWORD_GROUPS = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/]

export function passwordStrength(password = '') {
  const value = String(password)
  const groups = PASSWORD_GROUPS.filter(pattern => pattern.test(value)).length
  const hints = []
  if (value.length < PASSWORD_MIN) hints.push(`${PASSWORD_MIN - value.length} more character${PASSWORD_MIN - value.length === 1 ? '' : 's'}`)
  if (groups < 3) hints.push('mix at least three of lowercase, uppercase, number and symbol')
  const valid = value.length >= PASSWORD_MIN && value.length <= PASSWORD_MAX && groups >= 3
  let score = 0
  if (value.length) score = 1
  if (valid) score = 2
  if (valid && (value.length >= 14 || groups === 4)) score = 3
  if (valid && value.length >= 16 && groups === 4) score = 4
  const label = ['Empty', 'Too weak', 'Acceptable', 'Strong', 'Very strong'][score]
  return { score, label, valid, hints }
}

export function normalizeLogin(value = '') {
  return String(value).trim().toLowerCase()
}

/** Field errors for the sign-up form, keyed by field. Empty object when the form can be submitted. */
export function validateSignUp({ displayName = '', login = '', password = '', confirm = '' } = {}) {
  const errors = {}
  if (!displayName.trim()) errors.displayName = 'Enter a display name.'
  else if (displayName.trim().length > 48) errors.displayName = 'Use 48 characters or fewer.'
  const cleanLogin = normalizeLogin(login)
  if (!cleanLogin) errors.login = 'Enter a username or email.'
  else if (!LOGIN_PATTERN.test(cleanLogin)) errors.login = 'Use 3 to 128 letters, numbers, dots, dashes, + or @, starting with a letter or number.'
  const strength = passwordStrength(password)
  if (!password) errors.password = 'Enter a password.'
  else if (password.length > PASSWORD_MAX) errors.password = 'Password is too long.'
  else if (!strength.valid) errors.password = 'Password needs ' + strength.hints.join(' and ') + '.'
  if (!confirm) errors.confirm = 'Re-enter the password.'
  else if (confirm !== password) errors.confirm = 'Passwords do not match.'
  return errors
}

export function validateSignIn({ login = '', password = '' } = {}) {
  const errors = {}
  if (!normalizeLogin(login)) errors.login = 'Enter your username or email.'
  if (!password) errors.password = 'Enter your password.'
  return errors
}

/** Maps a backend auth error to the form field it belongs to. */
export function authErrorField(error) {
  const status = error?.status
  const message = String(error?.message || '')
  if (status === 409) return 'login'
  if (status === 401 || status === 429) return 'form'
  if (/password/i.test(message)) return 'password'
  if (/username|email|login/i.test(message)) return 'login'
  if (/display name/i.test(message)) return 'displayName'
  return 'form'
}

// ---------------------------------------------------------------- onboarding preferences

export const PREFERENCES_VERSION = 1

export const GOAL_OPTIONS = Object.freeze([
  { id: 'active_trading', label: 'Active trading', help: 'Frequent entries and exits around price moves.' },
  { id: 'growth', label: 'Long-term growth', help: 'Build positions that compound over time.' },
  { id: 'income', label: 'Income', help: 'Dividends or premium from covered strategies.' },
  { id: 'capital_preservation', label: 'Capital preservation', help: 'Limit drawdowns before chasing returns.' },
  { id: 'learning', label: 'Learn and practice', help: 'Paper trade to build skill without real money.' },
])

export const HORIZON_OPTIONS = Object.freeze([
  { id: 'scalp', label: 'Scalp', help: 'Minutes · 1m / 5m bars' },
  { id: 'intraday', label: 'Intraday', help: 'Session · 15m / 1h bars' },
  { id: 'swing', label: 'Swing', help: 'Days to weeks · 1d bars' },
  { id: 'long_term', label: 'Long-term', help: 'A year or longer · Analyzer only' },
])

export const EXPERIENCE_AREAS = Object.freeze([
  { id: 'stocks', label: 'Stocks & ETFs' },
  { id: 'options', label: 'Options' },
  { id: 'algorithmic', label: 'Algorithmic / automated' },
])
export const EXPERIENCE_LEVELS = Object.freeze([
  { id: 'none', label: 'None' },
  { id: 'beginner', label: 'Beginner' },
  { id: 'intermediate', label: 'Intermediate' },
  { id: 'advanced', label: 'Advanced' },
])

export const BROKERAGE_OPTIONS = Object.freeze([
  { id: 'webull', label: 'Webull', help: 'Paper account can be linked from Paper portfolios.' },
  { id: 'schwab', label: 'Charles Schwab', help: 'Market data link is set up by the workstation owner.' },
  { id: 'other', label: 'Another brokerage', help: 'Not linkable yet.' },
  { id: 'none', label: 'No brokerage yet', help: 'Start with local paper portfolios.' },
])

// Same steps as backend/risk.py RISK_PCT, shown in percent.
export const RISK_OPTIONS = Object.freeze([
  { id: 'conservative', label: 'Conservative', percent: 0.5, help: 'Smaller entries, wider margin for error.' },
  { id: 'balanced', label: 'Balanced', percent: 1, help: 'The workstation default.' },
  { id: 'aggressive', label: 'Aggressive', percent: 1.5, help: 'Larger entries and deeper drawdowns.' },
])
export const RISK_PERCENT_MIN = 0.1
export const RISK_PERCENT_MAX = 5

export const INSTRUMENT_OPTIONS = Object.freeze([
  { id: 'stocks', label: 'Stocks' },
  { id: 'etfs', label: 'ETFs' },
  { id: 'options', label: 'Options' },
])

export const AI_OPTIONS = Object.freeze([
  { id: 'off', label: 'Off', help: 'No AI suggestions by default. Strategies stay deterministic.' },
  { id: 'suggestions', label: 'Suggestions', help: 'Chart chat and Analyzer reviews when you ask.' },
  { id: 'automation_advice', label: 'Automation advice', help: 'AI supervisor ideas for paper automation. You still start every run.' },
])

export const ONBOARDING_STEPS = Object.freeze([
  { id: 'goals', title: 'Goals & horizon' },
  { id: 'experience', title: 'Experience' },
  { id: 'brokerages', title: 'Brokerages' },
  { id: 'risk', title: 'Risk & instruments' },
  { id: 'markets', title: 'Tickers & AI' },
  { id: 'review', title: 'Review' },
])

const TICKER = /^[A-Z][A-Z0-9.-]{0,15}$/
const pick = (value, options, fallback) => options.some(item => item.id === value) ? value : fallback
const pickMany = (values, options, limit = options.length) =>
  [...new Set(Array.isArray(values) ? values : [])].filter(value => options.some(item => item.id === value)).slice(0, limit)

export function parseTickers(value) {
  const source = Array.isArray(value) ? value.join(' ') : String(value ?? '')
  return [...new Set(source.toUpperCase().split(/[\s,;]+/).filter(item => TICKER.test(item)))].slice(0, 20)
}

export function defaultPreferences() {
  return {
    version: PREFERENCES_VERSION,
    completed: false,
    goals: [],
    horizons: [],
    default_horizon: 'intraday',
    experience: { stocks: 'none', options: 'none', algorithmic: 'none' },
    brokerages: [],
    link_timing: 'later',
    risk_tolerance: 'balanced',
    default_risk_percent: 1,
    instruments: ['stocks', 'etfs'],
    preferred_tickers: [],
    seed_watchlist: true,
    dashboard_markets: true,
    ai_assistance: 'suggestions',
  }
}

/** Accepts saved preferences (any version) and returns a complete, valid draft. */
export function normalizePreferences(raw) {
  const base = defaultPreferences()
  if (!raw || typeof raw !== 'object') return base
  const horizons = pickMany(raw.horizons, HORIZON_OPTIONS)
  const fallbackHorizon = horizons[0] ?? base.default_horizon
  const risk = Number(raw.default_risk_percent)
  const experience = { ...base.experience }
  for (const area of EXPERIENCE_AREAS) experience[area.id] = pick(raw.experience?.[area.id], EXPERIENCE_LEVELS, 'none')
  let brokerages = pickMany(raw.brokerages, BROKERAGE_OPTIONS)
  if (brokerages.includes('none') && brokerages.length > 1) brokerages = brokerages.filter(item => item !== 'none')
  return {
    version: PREFERENCES_VERSION,
    completed: raw.completed === true,
    goals: pickMany(raw.goals, GOAL_OPTIONS),
    horizons,
    default_horizon: horizons.length
      ? (horizons.includes(raw.default_horizon) ? raw.default_horizon : fallbackHorizon)
      : pick(raw.default_horizon, HORIZON_OPTIONS, base.default_horizon),
    experience,
    brokerages,
    link_timing: raw.link_timing === 'not_now' ? 'not_now' : 'later',
    risk_tolerance: pick(raw.risk_tolerance, RISK_OPTIONS, base.risk_tolerance),
    default_risk_percent: Number.isFinite(risk)
      ? Math.min(RISK_PERCENT_MAX, Math.max(RISK_PERCENT_MIN, Math.round(risk * 100) / 100))
      : base.default_risk_percent,
    instruments: Array.isArray(raw.instruments) ? pickMany(raw.instruments, INSTRUMENT_OPTIONS) : base.instruments,
    preferred_tickers: parseTickers(raw.preferred_tickers),
    seed_watchlist: raw.seed_watchlist !== false,
    dashboard_markets: raw.dashboard_markets !== false,
    ai_assistance: pick(raw.ai_assistance, AI_OPTIONS, base.ai_assistance),
  }
}

/** The JSON body for PUT /preferences: normalized, without server-owned fields. */
export function preferencesPayload(draft) {
  const clean = normalizePreferences(draft)
  return { ...clean, completed: draft?.completed === true }
}

export function toggleChoice(list, id, { exclusive = [] } = {}) {
  const current = Array.isArray(list) ? list : []
  if (current.includes(id)) return current.filter(item => item !== id)
  if (exclusive.includes(id)) return [id]
  return [...current.filter(item => !exclusive.includes(item)), id]
}

/** Light, safe uses of the answers. Never starts automation or changes execution settings. */
export function automationHorizon(preferences) {
  if (!preferences?.completed) return null
  // Automation has no long-term horizon: the closest automated horizon is swing (daily bars).
  return preferences.default_horizon === 'long_term' ? 'swing' : pick(preferences.default_horizon, HORIZON_OPTIONS.slice(0, 3), null)
}
export function analyzerHorizon(preferences) {
  return preferences?.completed ? pick(preferences.default_horizon, HORIZON_OPTIONS, null) : null
}
export function dashboardSymbols(preferences) {
  return preferences?.completed && preferences.dashboard_markets && preferences.preferred_tickers?.length
    ? preferences.preferred_tickers.slice(0, 12)
    : null
}

const GUIDED_TIER_LABELS = Object.freeze({
  conservative: 'Conservative',
  moderate: 'Moderate',
  growth: 'Growth',
  aggressive: 'Aggressive',
})
const PASSIVE_GOALS = new Set(['growth', 'income', 'capital_preservation'])

/** Suggested Guided Investing tier from onboarding risk tolerance and goals (never auto-starts a plan). */
export function recommendedGuidedTier(preferences) {
  if (!preferences || typeof preferences !== 'object') return 'moderate'
  const p = normalizePreferences(preferences)
  if (p.risk_tolerance === 'conservative' || p.goals.includes('capital_preservation')) return 'conservative'
  if (p.risk_tolerance === 'aggressive') {
    return p.goals.includes('growth') && !p.goals.includes('income') ? 'aggressive' : 'growth'
  }
  if (p.goals.includes('growth') && !p.goals.includes('income')) return 'growth'
  return 'moderate'
}

/**
 * Whether an account's onboarding answers benefit more from passive Guided Investing than active automated trading.
 * Returns null when onboarding has not been completed (unless includeDraft is true, for the onboarding Review step).
 */
export function recommendedInvestingMode(preferences, { includeDraft = false } = {}) {
  if (!preferences || typeof preferences !== 'object') return null
  if (!includeDraft && !preferences.completed) return null
  const p = normalizePreferences(preferences)
  const tier = recommendedGuidedTier(p)
  const tierLabel = GUIDED_TIER_LABELS[tier] ?? 'Moderate'
  const wantsActive = p.goals.includes('active_trading')
  const shortHorizon = p.default_horizon === 'scalp' || p.default_horizon === 'intraday'
  const hasPassiveGoal = p.goals.some(g => PASSIVE_GOALS.has(g))
  const lowAlgo = p.experience.algorithmic === 'none' || p.experience.algorithmic === 'beginner'
  const guided = (p.default_horizon === 'long_term' && !wantsActive)
    || (!wantsActive && !shortHorizon && hasPassiveGoal && lowAlgo && !p.instruments.includes('options'))
  if (guided) {
    return {
      mode: 'guided',
      tier,
      tierLabel,
      label: `Guided Investing (${tierLabel})`,
      reason: p.default_horizon === 'long_term'
        ? 'Your long-term horizon fits passive index funds and bonds with scheduled rebalancing.'
        : 'Your growth, income, or preservation goals fit passive index funds and bonds without active trading rules.',
    }
  }
  return {
    mode: 'active',
    tier,
    tierLabel,
    label: 'Active (24h+) automated trading',
    reason: 'Your trading horizon and goals fit rule-based active automation.',
  }
}

export function preferenceSummary(preferences) {
  const p = normalizePreferences(preferences)
  const rec = recommendedInvestingMode(p, { includeDraft: true })
  const label = (options, id) => options.find(item => item.id === id)?.label ?? id
  return [
    ['Recommended default', rec ? rec.label : 'Active (24h+) automated trading'],
    ['Goals', p.goals.map(id => label(GOAL_OPTIONS, id)).join(', ') || 'Not set'],
    ['Horizons', p.horizons.map(id => label(HORIZON_OPTIONS, id)).join(', ') || 'Not set'],
    ['Default horizon', label(HORIZON_OPTIONS, p.default_horizon)],
    ['Experience', EXPERIENCE_AREAS.map(area => `${area.label}: ${label(EXPERIENCE_LEVELS, p.experience[area.id])}`).join(' · ')],
    ['Brokerages', p.brokerages.map(id => label(BROKERAGE_OPTIONS, id)).join(', ') || 'Not set'],
    ['Link', p.brokerages.some(id => id === 'webull' || id === 'schwab') ? (p.link_timing === 'later' ? 'Remind me later' : 'Not now') : '—'],
    ['Risk', `${label(RISK_OPTIONS, p.risk_tolerance)} · ${p.default_risk_percent}% per trade`],
    ['Instruments', p.instruments.map(id => label(INSTRUMENT_OPTIONS, id)).join(', ') || 'Not set'],
    ['Tickers', p.preferred_tickers.join(', ') || 'None'],
    ['AI assistance', label(AI_OPTIONS, p.ai_assistance)],
  ]
}

// ---------------------------------------------------------------- portfolio switching

export function accountKind(portfolio) {
  if (portfolio?.webull) return { id: 'webull_paper', label: 'Webull paper', short: 'WB PAPER' }
  if (portfolio?.live_broker) return { id: 'linked_live', label: 'Linked live', short: 'LIVE' }
  return { id: 'local_paper', label: 'Local paper', short: 'PAPER' }
}

const num = value => value == null || value === '' || !Number.isFinite(Number(value)) ? null : Number(value)

/** Value and daily change across portfolios. Daily % is weighted by each book's prior-day value. */
export function portfolioTotals(portfolios = []) {
  let value = 0
  let change = 0
  let base = 0
  let known = true
  for (const item of portfolios) {
    const v = num(item.value)
    if (v === null) { known = false; continue }
    value += v
    const pct = num(item.day_change_percent)
    const delta = num(item.day_change)
    if (pct === null && delta === null) { known = false; continue }
    const dayDelta = delta ?? (pct === 0 ? 0 : v - v / (1 + pct / 100))
    change += dayDelta
    base += v - dayDelta
  }
  return {
    count: portfolios.length,
    value,
    day_change: change,
    day_change_percent: known && base > 0 ? (change / base) * 100 : portfolios.length && known ? 0 : null,
  }
}

const AUTOMATION_LABEL = {
  running: 'Automation running', waiting_open: 'Waiting for the open', paused: 'Automation paused',
}
// The native dropdown list can only show text, so an automated portfolio's row starts with its state.
const AUTOMATION_PREFIX = { running: '▶ AUTO RUNNING', waiting_open: '◷ AUTO · WAITING FOR OPEN', paused: '❚❚ AUTO PAUSED' }
export const AUTOMATION_SHORT = Object.freeze({ running: 'Running', waiting_open: 'Waits for open', paused: 'Paused' })
const openTime = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', weekday: 'short', hour: 'numeric', minute: '2-digit',
})

export function portfolioAutomation(portfolio) {
  if (!portfolio) return null
  if ('automation' in portfolio) {
    const state = portfolio.automation?.state
    return Object.hasOwn(AUTOMATION_LABEL, state) ? portfolio.automation : null
  }
  if (portfolio.paused_symbols?.length) return { state: 'paused', tickers: portfolio.paused_symbols }
  if (portfolio.automated_symbols?.length) return { state: 'running', tickers: portfolio.automated_symbols }
  return null
}

export function automationNextOpen(automation) {
  const time = Date.parse(automation?.next_open)
  return automation?.state === 'waiting_open' && Number.isFinite(time) ? openTime.format(time) + ' ET' : ''
}

export function automationLabel(automation) {
  if (!automation) return ''
  const tickers = automation.tickers?.length ?? 0
  return [AUTOMATION_LABEL[automation.state], tickers ? `${tickers} ticker${tickers === 1 ? '' : 's'}` : '',
    automationNextOpen(automation)].filter(Boolean).join(' · ')
}

export function automationCounts(portfolios = []) {
  const counts = { total: 0, running: 0, waiting_open: 0, paused: 0 }
  for (const portfolio of portfolios) {
    const automation = portfolioAutomation(portfolio)
    if (!automation) continue
    counts.total++
    counts[automation.state]++
  }
  return counts
}

export function automationCountLabel(counts) {
  if (!counts?.total) return ''
  return `${counts.total} automation${counts.total === 1 ? '' : 's'} · ${counts.running} running · ${counts.waiting_open} waiting · ${counts.paused} paused`
}

export function accountAutomationRows(portfolios, profileId) {
  if (!profileId) return []
  return portfolios.flatMap(portfolio => {
    if (portfolio.profile_id !== profileId) return []
    const automation = portfolioAutomation(portfolio)
    if (!automation) return []
    return [{
      id: portfolio.id, name: portfolio.name, automation, tickers: (automation.tickers ?? []).join(', '),
      nextOpen: automationNextOpen(automation), pnl: money(portfolio.day_change),
      change: dayChange(portfolio.day_change_percent), stateLabel: AUTOMATION_LABEL[automation.state],
      sinceImport: Boolean(portfolio.since_import),
    }]
  })
}

export function switcherOptionText(portfolio) {
  const imported = portfolio.since_import ? ' since import' : ''
  const automation = portfolioAutomation(portfolio)
  const prefix = automation ? AUTOMATION_PREFIX[automation.state] + ' · ' : ''
  return `${prefix}${portfolio.symbol} ${portfolio.name} · ${money(portfolio.value)} · ${dayChange(portfolio.day_change_percent)}${imported} · ${accountKind(portfolio).label}`
}

/** Switcher options in labelled groups: "All portfolios" on its own, then "Automation on" and "No automation" when at
 * least one portfolio runs automation (one unlabelled group otherwise, so nothing changes for a manual-only profile). */
export function switcherGroups(options = []) {
  const top = options.filter(item => !item.group)
  const auto = options.filter(item => item.group === 'auto')
  const manual = options.filter(item => item.group === 'manual')
  if (!auto.length) return [{ label: '', options }]
  return [{ label: '', options: top }, { label: 'Automation on', options: auto }, { label: 'No automation', options: manual }]
    .filter(group => group.options.length)
}

/** Options for the shared switcher; "All portfolios" first when requested. */
export function switcherOptions(portfolios = [], { includeAll = false } = {}) {
  const options = portfolios.map(item => ({
    value: item.id,
    text: switcherOptionText(item),
    kind: accountKind(item),
    symbol: item.symbol,
    name: item.name,
    value_text: money(item.value),
    day_change_percent: num(item.day_change_percent),
    day_text: dayChange(item.day_change_percent) + (item.since_import ? ' since import' : ''),
    webull: Boolean(item.webull),
    automation: portfolioAutomation(item),
    automated: portfolioAutomation(item)?.state === 'running',
    group: portfolioAutomation(item) ? 'auto' : 'manual',
  }))
  if (!includeAll) return options
  const totals = portfolioTotals(portfolios)
  const counts = automationCounts(portfolios)
  return [{
    value: ALL_PORTFOLIOS,
    text: `All portfolios · ${totals.count} · ${money(totals.value)} · ${dayChange(totals.day_change_percent)}`
      + (counts.total ? ` · ${counts.total} auto` : ''),
    kind: { id: 'all', label: `${totals.count} portfolio${totals.count === 1 ? '' : 's'}`, short: 'ALL' },
    symbol: '∑',
    name: 'All portfolios',
    value_text: money(totals.value),
    day_change_percent: totals.day_change_percent,
    day_text: dayChange(totals.day_change_percent),
    webull: false,
    automated: false,
    counts,
  }, ...options]
}

export function readPositionsScope(profileId, storage = globalThis.localStorage) {
  try { return storage?.getItem(positionsScopeKey(profileId)) === ALL_PORTFOLIOS ? ALL_PORTFOLIOS : 'current' }
  catch { return 'current' }
}
export function writePositionsScope(profileId, scope, storage = globalThis.localStorage) {
  try { storage?.setItem(positionsScopeKey(profileId), scope === ALL_PORTFOLIOS ? ALL_PORTFOLIOS : 'current') }
  catch { /* storage blocked */ }
}

/**
 * Flattens every portfolio's position_details (as returned by /api/workspace) into rows that carry their own
 * portfolio identity, so per-row actions can target the right book.
 */
export function aggregatePositions(portfolios = []) {
  const rows = []
  for (const portfolio of portfolios) {
    for (const item of portfolio.position_details ?? []) {
      const basis = num(item.basis) ?? 0
      const value = num(item.value)
      const marketValue = value ?? basis
      const gain = num(item.gain) ?? (value === null ? null : value - basis)
      const shares = num(item.shares) ?? 0
      if (!shares) continue // a flat line is not an open position
      const option = item.instrument === 'OPTION'
      rows.push({
        key: `${portfolio.id}:${item.instrument || 'EQUITY'}:${item.symbol}`,
        symbol: item.symbol,
        instrument: option ? 'OPTION' : 'EQUITY',
        isOption: option,
        shares,
        basis,
        marketValue,
        priced: value !== null,
        last: num(item.price),
        gain,
        gainPct: gain === null || !basis ? null : (gain / basis) * 100,
        portfolioId: portfolio.id,
        portfolioName: portfolio.name,
        portfolioSymbol: portfolio.symbol,
        kind: accountKind(portfolio),
        automation: portfolioAutomation(portfolio),
      })
    }
  }
  const marketValue = rows.reduce((sum, row) => sum + row.marketValue, 0)
  const basis = rows.reduce((sum, row) => sum + row.basis, 0)
  return {
    rows,
    totals: {
      positions: rows.length,
      portfolios: new Set(rows.map(row => row.portfolioId)).size,
      marketValue,
      basis,
      gain: marketValue - basis,
      gainPct: basis ? ((marketValue - basis) / basis) * 100 : null,
    },
  }
}

const SORT_KEYS = new Set(['symbol', 'portfolioName', 'shares', 'basis', 'marketValue', 'gain', 'gainPct'])
export function sortPositionRows(rows, { key = 'marketValue', dir = 'desc' } = {}) {
  const field = SORT_KEYS.has(key) ? key : 'marketValue'
  const sign = dir === 'asc' ? 1 : -1
  return [...rows].sort((a, b) => {
    const x = a[field]
    const y = b[field]
    if (x === y) return a.key < b.key ? -1 : a.key > b.key ? 1 : 0
    if (x === null || x === undefined) return 1
    if (y === null || y === undefined) return -1
    if (typeof x === 'string') return x.localeCompare(y) * sign
    return (x - y) * sign
  })
}

// ---------------------------------------------------------------- active account resolution

/**
 * Decide which profile a tab should show. A signed-in account wins when nothing else was chosen; a stored choice of
 * a password-protected profile that this session does not own needs sign-in. Passwordless profiles stay usable.
 */
export function resolveActiveProfile({ profiles = [], storedId = null, account = null, defaultId = null } = {}) {
  const byId = id => profiles.find(item => item.id === id)
  const stored = byId(storedId)
  const signedIn = account ? byId(account.id) : null
  const candidate = stored ?? signedIn ?? byId(defaultId) ?? profiles[0] ?? null
  if (!candidate) return { profileId: null, needsSignIn: false }
  const needsSignIn = Boolean(candidate.has_credentials) && candidate.id !== account?.id
  return { profileId: candidate.id, needsSignIn }
}

export function profileKindLabel(profile, account) {
  if (!profile) return ''
  if (!profile.has_credentials) return 'Local profile · no password'
  return profile.id === account?.id ? 'Signed in' : 'Password protected'
}
