/**
 * Query-based workstation route parsing, validation, and URL builders.
 *
 * Preserves Bullward's existing query URLs (`/?source=...`) and full-document
 * navigation so paper automation lifecycles and component mounts are unchanged.
 */

import { LIVE, PAGE_ENVIRONMENT, PAPER, environmentFrom, popoutWindowName } from './environment.js'

// Broad-market default when a page has no ticker. Matches the backend's always-on feed (live_feed.SYMBOL).
export const DEFAULT_SYMBOL = 'SPY'
export const DEFAULT_SESSION = 'ALL'
export const STOCK_SYMBOL_PATTERN = /^[A-Z][A-Z0-9.\-]{0,15}$/

export const TRADING_SESSIONS = Object.freeze({
  RTH: 'Regular',
  PRE: 'Premarket',
  ATH: 'After hours',
  OVN: 'Overnight',
  ALL: 'All sessions',
})

export const POPOUT_PANELS = Object.freeze(['chart', 'inspector', 'quote', 'order', 'setup', 'decisions', 'positions', 'blotter', 'holdings', 'watchlists'])
// Chart pop-outs share the chart page and its sessionStorage snapshot; the rest are self-loading panels.
export const CHART_POPOUTS = Object.freeze(['chart', 'inspector', 'quote'])
// The panel left of the chart: both tabs can be open in their own windows, side by side.
export const LIST_POPOUTS = Object.freeze(['holdings', 'watchlists'])
// The other panels (order ticket, holdings, watchlists, automation) are paper only.
const LIVE_POPOUTS = Object.freeze({ live: new Set(CHART_POPOUTS) })
const POPOUTS_BY_VIEW = Object.freeze({
  live: new Set(['chart', 'inspector', 'quote', 'order', ...LIST_POPOUTS]),
  replay: new Set(CHART_POPOUTS),
  automation: new Set(['setup', 'decisions', 'positions', 'blotter']),
})
const popoutsOf = (view, env) => (env === LIVE ? LIVE_POPOUTS : POPOUTS_BY_VIEW)[view]

export const WORKSTATION_VIEWS = Object.freeze([
  'dashboard',
  'accounts',
  'live-automation',
  'live',
  'automation',
  'guided',
  'performance',
  'watchlists',
  'replay',
  'backtest',
  'lab',
  'crypto',
  'events',
  'futures',
  'forex',
  'fixed-income',
  'analyzer',
  'voice',
  'technical',
  'paper',
  'profile',
  // Full-screen account pages (no header, tape or chat).
  'signin',
  'signup',
  'onboarding',
])
export const ACCOUNT_VIEWS = Object.freeze(['signin', 'signup', 'onboarding'])
export const MULTI_ASSET_VIEWS = Object.freeze(['crypto', 'events', 'futures', 'forex', 'fixed-income'])

// Pages that exist in one environment only. The others (chart, watchlists, Analyzer, user accounts) work in both.
const PAPER_VIEWS = new Set([
  'dashboard', 'automation', 'guided', 'performance', 'replay', 'backtest', 'lab',
  'crypto', 'events', 'futures', 'forex', 'fixed-income', 'technical', 'paper', 'voice',
])
const LIVE_VIEWS = new Set(['accounts', 'live-automation'])
export const viewEnvironment = view => PAPER_VIEWS.has(view) ? PAPER : LIVE_VIEWS.has(view) ? LIVE : null

const VALID_VIEWS = new Set(WORKSTATION_VIEWS)
const VALID_POPOUTS = new Set(POPOUT_PANELS)
const VALID_HORIZONS = new Set(['scalp', 'intraday', 'swing'])
const VALID_AUTOMATION_INTERVALS = new Set(['1m', '5m', '15m', '1h', '1d'])
const FALLBACK_ORIGIN = 'http://localhost'
const LIST_ID = /^[\w-]{1,64}$/
const RUN_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export const PRIMARY_NAV_ITEMS = Object.freeze([
  { view: 'dashboard', label: 'Dashboard', href: routeHref('dashboard', { env: PAPER }) },
  { view: 'live', label: 'Chart', href: routeHref('live', { env: PAPER }) },
  { view: 'automation', label: 'Paper Trade automation', href: routeHref('automation', { env: PAPER }) },
  { view: 'guided', label: 'Guided Investing', href: routeHref('guided', { env: PAPER }) },
  { view: 'performance', label: 'Performance', href: routeHref('performance', { env: PAPER }) },
  { view: 'watchlists', label: 'Watchlists', href: routeHref('watchlists', { env: PAPER }) },
  { view: 'analyzer', label: 'Analyzer', href: routeHref('analyzer', { env: PAPER }) },
  { view: 'technical', label: 'Technical', href: routeHref('technical', { env: PAPER }) },
])

export const LIVE_NAV_ITEMS = Object.freeze([
  { view: 'accounts', label: 'Accounts', href: routeHref('accounts', { env: LIVE }) },
  { view: 'live-automation', label: 'Live Automation', href: routeHref('live-automation', { env: LIVE }) },
  { view: 'live', label: 'Chart', href: routeHref('live', { env: LIVE }) },
  { view: 'watchlists', label: 'Watchlists', href: routeHref('watchlists', { env: LIVE }) },
  { view: 'analyzer', label: 'Analyzer', href: routeHref('analyzer', { env: LIVE }) },
])

// Markets dropdown items (top-nav compact dropdown + NavDrawer Markets section, Prompt 100).
export const MARKET_NAV_ITEMS = Object.freeze([
  { view: 'live', assetClass: 'equities', icon: '📈', label: 'Equities & Options', subtitle: 'US stocks, ETFs & option chains', href: routeHref('live', { env: PAPER }) },
  { view: 'crypto', assetClass: 'crypto', icon: '₿', label: 'Crypto (Spot)', subtitle: '24/7 BTC, ETH, SOL & majors', href: routeHref('crypto', { env: PAPER }) },
  { view: 'events', assetClass: 'events', icon: '◎', label: 'Events (Prediction Markets)', subtitle: 'Binary YES/NO · Kalshi & Polymarket', href: routeHref('events', { env: PAPER }) },
  { view: 'futures', assetClass: 'futures', icon: '⟠', label: 'Futures (CME Micro & E-Mini)', subtitle: '~23/5 /MES, /MNQ, Gold, Oil, Rates', href: routeHref('futures', { env: PAPER }) },
  { view: 'forex', assetClass: 'forex', icon: '¤', label: 'Forex (Spot FX)', subtitle: '24/5 major currency pairs & carry', href: routeHref('forex', { env: PAPER }) },
  { view: 'fixed-income', assetClass: 'fixed_income', icon: '⚖', label: 'Fixed Income & Commodities', subtitle: 'US Treasury yield curve & spot metals', href: routeHref('fixed-income', { env: PAPER }) },
])

// Secondary tools reached from the header Settings menu instead of the main nav.
export const SETTINGS_NAV_ITEMS = Object.freeze([
  { view: 'lab', label: 'Automation Lab', href: routeHref('lab', { env: PAPER }) },
  { view: 'replay', label: 'Replay', href: routeHref('replay', { env: PAPER }) },
  { view: 'backtest', label: 'Backtest', href: routeHref('backtest', { env: PAPER }) },
  { view: 'voice', label: 'Chat & voice', href: routeHref('voice', { env: PAPER }) },
])

export function isValidSymbol(value) {
  if (typeof value !== 'string') return false
  return STOCK_SYMBOL_PATTERN.test(value.trim().toUpperCase())
}

export function normalizeSymbol(value, fallback = DEFAULT_SYMBOL) {
  if (typeof value !== 'string') return fallback
  const candidate = value.trim().toUpperCase()
  return STOCK_SYMBOL_PATTERN.test(candidate) ? candidate : fallback
}

export function normalizeSession(value, fallback = DEFAULT_SESSION) {
  if (typeof value !== 'string') return fallback
  const candidate = value.trim().toUpperCase()
  return Object.hasOwn(TRADING_SESSIONS, candidate) ? candidate : fallback
}

function toUrl(input) {
  if (input instanceof URL) return new URL(input.href)
  if (typeof input === 'string') return new URL(input, FALLBACK_ORIGIN)
  if (input && typeof input === 'object') {
    if (typeof input.href === 'string') return new URL(input.href, FALLBACK_ORIGIN)
    const pathname = typeof input.pathname === 'string' && input.pathname ? input.pathname : '/'
    const search = typeof input.search === 'string' ? input.search : ''
    return new URL(pathname + search, FALLBACK_ORIGIN)
  }
  return new URL('/', FALLBACK_ORIGIN)
}

function isKnownPathname(pathname) {
  return pathname === '/' || pathname === '/index.html'
}

export function parseRoute(input) {
  let url
  try {
    url = toUrl(input)
  } catch {
    return {
      view: 'dashboard',
      env: PAPER,
      rawSource: null,
      sandbox: false,
      symbol: DEFAULT_SYMBOL,
      session: DEFAULT_SESSION,
      popout: null,
      list: '',
      decision: '',
      symbolNotice: '',
      invalid: true,
      invalidReason: 'Unrecognized URL format. Showing Dashboard.',
    }
  }

  const params = url.searchParams
  const env = environmentFrom(params.get('env'))
  const home = env === LIVE ? 'accounts' : 'dashboard'
  const homeLabel = env === LIVE ? 'Accounts' : 'Dashboard'
  const rawSourceParam = params.get('source')
  const trimmedSource = rawSourceParam === null ? null : rawSourceParam.trim()
  const normalizedSource = trimmedSource ? trimmedSource.toLowerCase() : null

  if (!isKnownPathname(url.pathname)) {
    return {
      view: home,
      env,
      rawSource: trimmedSource,
      sandbox: false,
      symbol: DEFAULT_SYMBOL,
      session: DEFAULT_SESSION,
      popout: null,
      list: '',
      decision: '',
      symbolNotice: '',
      invalid: true,
      invalidReason: `Unknown path “${url.pathname}”. Showing ${homeLabel}.`,
    }
  }

  let view = home
  let invalid = false
  let invalidReason = null

  if (normalizedSource === null || normalizedSource === 'dashboard') {
    view = home
  } else if (VALID_VIEWS.has(normalizedSource)) {
    view = normalizedSource
  } else {
    invalid = true
    invalidReason = `Unknown view “${trimmedSource}”. Showing ${homeLabel}.`
  }

  const rawFeed = params.get('feed')?.trim().toLowerCase() ?? ''
  const sandbox = env === PAPER && view === 'live' && rawFeed === 'paper'
  const rawSymbol = params.get('symbol')
  const symbol = normalizeSymbol(rawSymbol, DEFAULT_SYMBOL)
  // A ticker the app cannot chart (e.g. "/ES", "$SPX", "BRK/B") used to open the default chart without a word.
  const symbolNotice = rawSymbol !== null && rawSymbol.trim() && !isValidSymbol(rawSymbol)
    ? `“${rawSymbol.trim().slice(0, 24)}” is not a supported US stock or ETF ticker. ${
        view === 'analyzer' ? 'Enter another ticker to analyze.' : `Showing ${symbol}.`}`
    : ''
  const session = normalizeSession(params.get('session'), DEFAULT_SESSION)

  const rawPanel = params.get('panel')?.trim().toLowerCase() ?? ''
  const popout = popoutsOf(view, env)?.has(rawPanel) ? rawPanel : null
  const rawList = params.get('list') ?? ''
  const list = popout === 'watchlists' && LIST_ID.test(rawList) ? rawList : ''
  const decision = params.get('decision')?.trim() ?? ''

  return {
    view,
    env,
    rawSource: trimmedSource,
    sandbox,
    symbol,
    session,
    popout,
    list,
    decision,
    invalid,
    invalidReason,
    symbolNotice,
  }
}

/** Links stay in the environment of the page that shows them unless `options.env` names the other one. */
export function routeHref(view = 'dashboard', options = {}) {
  const env = environmentFrom(options.env ?? PAGE_ENVIRONMENT)
  const normalizedView = VALID_VIEWS.has(view) ? view : 'dashboard'
  const params = new URLSearchParams()

  if (normalizedView !== 'dashboard') {
    params.set('source', normalizedView)
  }

  if (normalizedView === 'live') {
    if (options.symbol && isValidSymbol(options.symbol)) {
      params.set('symbol', normalizeSymbol(options.symbol))
    }
    if (options.paperFeed && env === PAPER) {
      params.set('feed', 'paper')
    }
    if (options.regular) {
      params.set('session', 'RTH')
    } else if (options.session && Object.hasOwn(TRADING_SESSIONS, String(options.session).trim().toUpperCase())) {
      params.set('session', normalizeSession(String(options.session)))
    }
    if (popoutsOf('live', env)?.has(options.panel)) {
      params.set('panel', options.panel)
    }
  } else if (normalizedView === 'performance') {
    if (typeof options.run === 'string' && RUN_ID.test(options.run)) params.set('run', options.run)
  } else if (normalizedView === 'automation') {
    if (POPOUTS_BY_VIEW.automation.has(options.panel)) {
      params.set('panel', options.panel)
    }
    if (options.symbol && isValidSymbol(options.symbol)) {
      params.set('symbol', normalizeSymbol(options.symbol))
    }
    const rawHorizon = typeof options.horizon === 'string' ? options.horizon.trim().toLowerCase() : ''
    if (VALID_HORIZONS.has(rawHorizon)) {
      params.set('horizon', rawHorizon)
    }
    const rawInterval = typeof options.interval === 'string' ? options.interval.trim().toLowerCase() : ''
    if (VALID_AUTOMATION_INTERVALS.has(rawInterval)) {
      params.set('interval', rawInterval)
    }
    if (options.riskPct !== null && options.riskPct !== undefined && options.riskPct !== '') {
      const riskPct = Number(options.riskPct)
      if (Number.isFinite(riskPct) && riskPct > 0 && riskPct <= 0.25) {
        params.set('risk_pct', String(Number(riskPct.toFixed(6))))
      }
    }
  } else if (normalizedView === 'analyzer') {
    // An unsupported ticker is passed on as typed: the Analyzer names it instead of silently opening the default.
    const raw = typeof options.symbol === 'string' ? options.symbol.trim().slice(0, 24) : ''
    if (raw) params.set('symbol', isValidSymbol(raw) ? normalizeSymbol(raw) : raw)
  } else if (normalizedView === 'replay') {
    if (POPOUTS_BY_VIEW.replay.has(options.panel)) {
      params.set('panel', options.panel)
    }
  } else if (normalizedView === 'voice') {
    if (typeof options.decision === 'string' && options.decision.trim()) {
      params.set('decision', options.decision.trim())
    }
  }

  if (env === LIVE) params.set('env', LIVE)

  const query = params.toString()
  return query ? '/?' + query : '/'
}

export function chartHref({ symbol, paperFeed = false, regular = false, session, panel, env } = {}) {
  return routeHref('live', { symbol, paperFeed, regular, session, panel, env })
}

const SHARED_PAGES = new Set(['live', 'watchlists', 'analyzer'])

/** Where the PAPER/LIVE switch goes: the same page where both have one, else the home of the other environment. */
export function switchHref(currentHref, target) {
  const url = toUrl(currentHref)
  const env = environmentFrom(target)
  const { view } = parseRoute(url)
  url.searchParams.delete('env')
  if (!SHARED_PAGES.has(view)) {
    if (env === LIVE) return routeHref(LIVE_VIEWS.has(view) ? view : 'accounts', { env })
    if (LIVE_VIEWS.has(view)) return routeHref('dashboard', { env })
  }
  if (env === LIVE) {
    url.searchParams.delete('feed')
    url.searchParams.set('env', LIVE)
  }
  return '/' + url.search
}

export function popoutHref(currentHref, { replay = false, panel, session = DEFAULT_SESSION, symbol = DEFAULT_SYMBOL, sandbox = false, list = '' } = {}) {
  const url = toUrl(currentHref)
  if (!popoutsOf(replay ? 'replay' : 'live', replay ? PAPER : parseRoute(url.href).env)?.has(panel)) return null
  url.pathname = '/'
  url.searchParams.set('source', replay ? 'replay' : 'live')
  if (replay) {
    url.searchParams.delete('session')
    url.searchParams.delete('symbol')
    url.searchParams.delete('feed')
  } else {
    url.searchParams.set('session', normalizeSession(session))
    url.searchParams.set('symbol', normalizeSymbol(symbol))
    if (sandbox) url.searchParams.set('feed', 'paper')
    else url.searchParams.delete('feed')
  }
  url.searchParams.set('panel', panel)
  if (panel === 'watchlists' && LIST_ID.test(list)) url.searchParams.set('list', list)
  else url.searchParams.delete('list')
  return url.href
}

export function withSymbolHref(currentHref, nextSymbol) {
  if (!isValidSymbol(nextSymbol)) return null
  const url = toUrl(currentHref)
  url.searchParams.set('symbol', normalizeSymbol(nextSymbol))
  return url.href
}

export function isHashOnlyNavigation(previousHref, nextHref) {
  try {
    const prev = toUrl(previousHref)
    const next = toUrl(nextHref)
    return prev.origin === next.origin && prev.pathname === next.pathname && prev.search === next.search
  } catch {
    return false
  }
}

export function liveSocketUrl(currentHref, { symbol = DEFAULT_SYMBOL, interval = '1m', session = DEFAULT_SESSION, refresh = 5, sandbox = false } = {}) {
  const url = new URL('/api/candles/live', toUrl(currentHref))
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.search = new URLSearchParams({
    symbol: normalizeSymbol(symbol),
    interval: String(interval),
    session: normalizeSession(session),
    refresh: String(refresh),
  }).toString()
  if (sandbox) url.searchParams.set('paper', 'true')
  return url.href
}

/** Opens (or refocuses) a named pop-out window so a panel can be moved to another screen. */
export function openPopoutWindow(href, panel, { width = 1100, height = 760 } = {}) {
  if (!href || typeof window === 'undefined') return null
  // The environment is part of the name, so a PAPER and a LIVE pop-out of one panel are two windows.
  const handle = window.open(href, popoutWindowName(parseRoute(href).env, panel), `popup=yes,width=${width},height=${height},resizable=yes,scrollbars=yes`)
  if (!handle) {
    // Pop-up blocked: open the panel here instead of silently doing nothing.
    window.location.assign(href)
    return null
  }
  handle.focus()
  return handle
}

export const popoutSnapshotKey = env => environmentFrom(env) === LIVE ? 'invest-popout-live' : 'invest-popout'

/**
 * Chart pop-out snapshot. Prefer the opener's sessionStorage: a named pop-out window that is already open keeps
 * its own copy from when it was first opened, so reading only local storage showed stale (or no) replay data.
 */
export function readPopoutSnapshot(win = typeof window === 'undefined' ? null : window, env = PAGE_ENVIRONMENT) {
  const sources = [() => win?.opener?.sessionStorage, () => win?.sessionStorage]
  for (const source of sources) {
    try {
      const raw = source()?.getItem(popoutSnapshotKey(env))
      if (raw) {
        const value = JSON.parse(raw)
        if (value && typeof value === 'object' && !Array.isArray(value)) return value
      }
    } catch {
      // Opener closed, navigated cross-origin, or storage blocked/corrupt: try the next source.
    }
  }
  return {}
}
