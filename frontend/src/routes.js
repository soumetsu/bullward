/**
 * Query-based workstation route parsing, validation, and URL builders.
 *
 * Preserves Bullward's existing query URLs (`/?source=...`) and full-document
 * navigation so paper automation lifecycles and component mounts are unchanged.
 */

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

export const POPOUT_PANELS = Object.freeze(['chart', 'inspector', 'quote', 'order', 'setup', 'decisions', 'positions', 'blotter'])
// Chart pop-outs share the chart page and its sessionStorage snapshot; the rest are self-loading panels.
export const CHART_POPOUTS = Object.freeze(['chart', 'inspector', 'quote'])
const POPOUTS_BY_VIEW = Object.freeze({
  live: new Set(['chart', 'inspector', 'quote', 'order']),
  replay: new Set(CHART_POPOUTS),
  automation: new Set(['setup', 'decisions', 'positions', 'blotter']),
})

export const WORKSTATION_VIEWS = Object.freeze([
  'dashboard',
  'live',
  'automation',
  'watchlists',
  'replay',
  'backtest',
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

const VALID_VIEWS = new Set(WORKSTATION_VIEWS)
const VALID_POPOUTS = new Set(POPOUT_PANELS)
const VALID_HORIZONS = new Set(['scalp', 'intraday', 'swing'])
const VALID_AUTOMATION_INTERVALS = new Set(['1m', '5m', '15m', '1h', '1d'])
const FALLBACK_ORIGIN = 'http://localhost'

export const PRIMARY_NAV_ITEMS = Object.freeze([
  { view: 'dashboard', label: 'Dashboard', href: routeHref('dashboard') },
  { view: 'live', label: 'Live chart', href: routeHref('live') },
  { view: 'automation', label: 'Paper Trade automation', href: routeHref('automation') },
  { view: 'watchlists', label: 'Watchlists', href: routeHref('watchlists') },
  { view: 'analyzer', label: 'Analyzer', href: routeHref('analyzer') },
  { view: 'technical', label: 'Technical', href: routeHref('technical') },
])

// Secondary tools reached from the header Settings menu instead of the main nav.
export const SETTINGS_NAV_ITEMS = Object.freeze([
  { view: 'replay', label: 'Replay', href: routeHref('replay') },
  { view: 'backtest', label: 'Backtest', href: routeHref('backtest') },
  { view: 'voice', label: 'Chat & voice', href: routeHref('voice') },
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
      rawSource: null,
      sandbox: false,
      symbol: DEFAULT_SYMBOL,
      session: DEFAULT_SESSION,
      popout: null,
      decision: '',
      symbolNotice: '',
      invalid: true,
      invalidReason: 'Unrecognized URL format. Showing Dashboard.',
    }
  }

  const params = url.searchParams
  const rawSourceParam = params.get('source')
  const trimmedSource = rawSourceParam === null ? null : rawSourceParam.trim()
  const normalizedSource = trimmedSource ? trimmedSource.toLowerCase() : null

  if (!isKnownPathname(url.pathname)) {
    return {
      view: 'dashboard',
      rawSource: trimmedSource,
      sandbox: false,
      symbol: DEFAULT_SYMBOL,
      session: DEFAULT_SESSION,
      popout: null,
      decision: '',
      symbolNotice: '',
      invalid: true,
      invalidReason: `Unknown path “${url.pathname}”. Showing Dashboard.`,
    }
  }

  let view = 'dashboard'
  let invalid = false
  let invalidReason = null

  if (normalizedSource === null) {
    view = 'dashboard'
  } else if (VALID_VIEWS.has(normalizedSource)) {
    view = normalizedSource
  } else {
    view = 'dashboard'
    invalid = true
    invalidReason = `Unknown view “${trimmedSource}”. Showing Dashboard.`
  }

  const rawFeed = params.get('feed')?.trim().toLowerCase() ?? ''
  const sandbox = view === 'live' && rawFeed === 'paper'
  const rawSymbol = params.get('symbol')
  const symbol = normalizeSymbol(rawSymbol, DEFAULT_SYMBOL)
  // A ticker the app cannot chart (e.g. "/ES", "$SPX", "BRK/B") used to open the default chart without a word.
  const symbolNotice = rawSymbol !== null && rawSymbol.trim() && !isValidSymbol(rawSymbol)
    ? `“${rawSymbol.trim().slice(0, 24)}” is not a supported US stock or ETF ticker. ${
        view === 'analyzer' ? 'Enter another ticker to analyze.' : `Showing ${symbol}.`}`
    : ''
  const session = normalizeSession(params.get('session'), DEFAULT_SESSION)

  const rawPanel = params.get('panel')?.trim().toLowerCase() ?? ''
  const popout = POPOUTS_BY_VIEW[view]?.has(rawPanel) ? rawPanel : null
  const decision = params.get('decision')?.trim() ?? ''

  return {
    view,
    rawSource: trimmedSource,
    sandbox,
    symbol,
    session,
    popout,
    decision,
    invalid,
    invalidReason,
    symbolNotice,
  }
}

export function routeHref(view = 'dashboard', options = {}) {
  const normalizedView = VALID_VIEWS.has(view) ? view : 'dashboard'
  const params = new URLSearchParams()

  if (normalizedView !== 'dashboard') {
    params.set('source', normalizedView)
  }

  if (normalizedView === 'live') {
    if (options.symbol && isValidSymbol(options.symbol)) {
      params.set('symbol', normalizeSymbol(options.symbol))
    }
    if (options.paperFeed) {
      params.set('feed', 'paper')
    }
    if (options.regular) {
      params.set('session', 'RTH')
    } else if (options.session && Object.hasOwn(TRADING_SESSIONS, String(options.session).trim().toUpperCase())) {
      params.set('session', normalizeSession(String(options.session)))
    }
    if (POPOUTS_BY_VIEW.live.has(options.panel)) {
      params.set('panel', options.panel)
    }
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

  const query = params.toString()
  return query ? '/?' + query : '/'
}

export function chartHref({ symbol, paperFeed = false, regular = false, session, panel } = {}) {
  return routeHref('live', { symbol, paperFeed, regular, session, panel })
}

export function popoutHref(currentHref, { replay = false, panel, session = DEFAULT_SESSION, symbol = DEFAULT_SYMBOL, sandbox = false } = {}) {
  if (!POPOUTS_BY_VIEW[replay ? 'replay' : 'live'].has(panel)) return null
  const url = toUrl(currentHref)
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
  const handle = window.open(href, 'bullward-' + panel, `popup=yes,width=${width},height=${height},resizable=yes,scrollbars=yes`)
  if (!handle) {
    // Pop-up blocked: open the panel here instead of silently doing nothing.
    window.location.assign(href)
    return null
  }
  handle.focus()
  return handle
}

export const POPOUT_SNAPSHOT_KEY = 'invest-popout'

/**
 * Chart pop-out snapshot. Prefer the opener's sessionStorage: a named pop-out window that is already open keeps
 * its own copy from when it was first opened, so reading only local storage showed stale (or no) replay data.
 */
export function readPopoutSnapshot(win = typeof window === 'undefined' ? null : window) {
  const sources = [() => win?.opener?.sessionStorage, () => win?.sessionStorage]
  for (const source of sources) {
    try {
      const raw = source()?.getItem(POPOUT_SNAPSHOT_KEY)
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
