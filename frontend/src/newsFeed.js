/**
 * Read-only Massive news model and polite poller for GET /api/news.
 *
 * The browser only displays headlines. News never drives orders from here;
 * the backend decides whether automation reads news (ignore_news).
 */

import { requestJson } from './api.js'

export const NEWS_POLL_MS = 90_000
export const MIN_NEWS_POLL_MS = 60_000
export const MAX_NEWS_BACKOFF_MS = 10 * 60_000
export const NEWS_STALE_AFTER_MS = 15 * 60_000
export const DEFAULT_NEWS_LIMIT = 8

const STATUSES = new Set(['ok', 'empty', 'stale', 'error', 'unavailable'])
const SENTIMENTS = new Set(['positive', 'neutral', 'negative'])
const TICKER = /^[A-Z0-9.\-:]{1,16}$/

export function normalizeTicker(value) {
  if (typeof value !== 'string') return ''
  const ticker = value.trim().toUpperCase()
  return TICKER.test(ticker) ? ticker : ''
}

export function newsUrl(symbol, limit = DEFAULT_NEWS_LIMIT) {
  const params = new URLSearchParams()
  const ticker = normalizeTicker(symbol)
  if (ticker) params.set('symbol', ticker)
  const n = Math.round(Number(limit))
  params.set('limit', String(Number.isFinite(n) ? Math.min(20, Math.max(1, n)) : DEFAULT_NEWS_LIMIT))
  return '/api/news?' + params
}

function text(value, max = 400) {
  return typeof value === 'string' ? value.trim().slice(0, max) : ''
}

function safeUrl(value) {
  if (typeof value !== 'string') return ''
  try {
    const url = new URL(value)
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : ''
  } catch { return '' }
}

export function normalizeNewsItem(raw) {
  if (!raw || typeof raw !== 'object') return null
  const title = text(raw.title, 200)
  if (!title) return null
  const insights = Array.isArray(raw.insights) ? raw.insights
    .filter(entry => entry && typeof entry === 'object' && typeof entry.ticker === 'string')
    .map(entry => ({
      ticker: entry.ticker.toUpperCase().slice(0, 12),
      sentiment: SENTIMENTS.has(entry.sentiment) ? entry.sentiment : 'unknown',
      reasoning: text(entry.reasoning, 160),
    })) : []
  const published = text(raw.published_utc, 32)
  return {
    id: text(raw.id, 80) || title,
    title,
    publisher: text(raw.publisher, 60),
    publishedUtc: published,
    publishedMs: published ? Date.parse(published) : NaN,
    url: safeUrl(raw.url),
    description: text(raw.description, 280),
    tickers: Array.isArray(raw.tickers) ? raw.tickers.filter(t => typeof t === 'string').slice(0, 8) : [],
    macro: raw.macro === true,
    insights,
  }
}

/** Defensive normalization of the news.fetch_news dict. */
export function normalizeNewsResult(data) {
  if (!data || typeof data !== 'object') {
    return { status: 'error', scope: 'market', ticker: '', items: [], error: 'invalid', fetchedAtMs: NaN }
  }
  const status = STATUSES.has(data.status) ? data.status : 'error'
  const items = Array.isArray(data.items) ? data.items.map(normalizeNewsItem).filter(Boolean) : []
  const fetched = typeof data.fetched_at === 'string' ? Date.parse(data.fetched_at) : NaN
  return {
    status,
    scope: data.scope === 'ticker' ? 'ticker' : 'market',
    ticker: normalizeTicker(data.ticker ?? ''),
    items,
    error: typeof data.error === 'string' ? data.error : '',
    fetchedAtMs: fetched,
  }
}

/** Sentiment for the focused ticker, else a single unanimous sentiment across insights. */
export function sentimentFor(item, ticker = '') {
  const insights = item?.insights ?? []
  const focus = normalizeTicker(ticker)
  if (focus) {
    const match = insights.find(entry => entry.ticker === focus && entry.sentiment !== 'unknown')
    if (match) return match.sentiment
  }
  const known = [...new Set(insights.map(entry => entry.sentiment).filter(s => s !== 'unknown'))]
  return known.length === 1 ? known[0] : ''
}

export function formatNewsAge(publishedMs, nowMs = Date.now()) {
  if (!Number.isFinite(publishedMs)) return ''
  const minutes = Math.floor(Math.max(0, nowMs - publishedMs) / 60_000)
  if (minutes < 1) return 'Just now'
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 48) return `${hours}h ago`
  return `${Math.floor(hours / 24)}d ago`
}

const ERRORS = {
  unauthorized: 'Massive rejected the API key',
  rate_limited: 'Massive rate limit reached',
  malformed: 'Massive returned an unreadable response',
  timeout: 'Massive did not respond in time',
}

export function describeNewsError(code) {
  if (!code) return ''
  if (ERRORS[code]) return ERRORS[code]
  if (/^http_\d+$/.test(code)) return 'Massive returned HTTP ' + code.slice(5)
  return 'Massive news unavailable'
}

/** Headline state for the panel: loading, unavailable, error, stale, empty or ok. */
export function newsPanelState(result, { nowMs = Date.now(), lastSuccessMs = NaN, failed = false } = {}) {
  if (!result) return failed ? { kind: 'error', message: 'News service unreachable.' } : { kind: 'loading', message: 'Loading news…' }
  if (result.status === 'unavailable') return { kind: 'unavailable', message: 'Massive news is not configured on this backend.' }
  if (result.status === 'error') return { kind: 'error', message: describeNewsError(result.error) + '.' }
  const fetched = Number.isFinite(result.fetchedAtMs) ? result.fetchedAtMs : lastSuccessMs
  const old = Number.isFinite(fetched) && nowMs - fetched > NEWS_STALE_AFTER_MS
  if (result.status === 'stale' || failed || old) {
    const reason = result.status === 'stale' && result.error ? describeNewsError(result.error) + '. ' : failed ? 'Refresh failed. ' : ''
    return { kind: 'stale', message: reason + 'Showing older headlines.' }
  }
  if (!result.items.length) return { kind: 'empty', message: 'No headlines in the last 48 hours.' }
  return { kind: 'ok', message: '' }
}

export function nextNewsDelayMs(baseMs = NEWS_POLL_MS, failures = 0) {
  const base = Math.max(MIN_NEWS_POLL_MS, Number(baseMs) || NEWS_POLL_MS)
  if (failures <= 0) return base
  return Math.min(MAX_NEWS_BACKOFF_MS, base * 2 ** Math.min(failures, 4))
}

/**
 * Polls one or more news URLs no faster than MIN_NEWS_POLL_MS, pauses while the
 * document is hidden and refreshes once when it becomes visible again.
 */
export function createNewsPoller({
  urls,
  onResult,
  onError = () => {},
  fetchJson = (url, options) => requestJson(url, options),
  intervalMs = NEWS_POLL_MS,
  isHidden = () => typeof document !== 'undefined' && document.hidden,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = id => clearTimeout(id),
  createAbort = () => (typeof AbortController === 'function' ? new AbortController() : null),
  now = () => Date.now(),
}) {
  let timer = null
  let controller = null
  let failures = 0
  let stopped = true
  let targets = [...urls]
  let lastRunMs = -Infinity

  function schedule() {
    clearTimer(timer)
    timer = null
    if (stopped || isHidden()) return
    timer = setTimer(() => run(), nextNewsDelayMs(intervalMs, failures))
  }

  async function run() {
    timer = null
    if (stopped) return
    if (isHidden()) return
    controller?.abort()
    const pending = createAbort()
    controller = pending
    lastRunMs = now()
    const batch = targets
    const results = await Promise.allSettled(batch.map(url => fetchJson(url, pending ? { signal: pending.signal } : undefined)))
    if (stopped || controller !== pending) return
    controller = null
    let anyFailed = false
    results.forEach((outcome, index) => {
      if (outcome.status === 'fulfilled') onResult(batch[index], normalizeNewsResult(outcome.value))
      else if (outcome.reason?.name !== 'AbortError') { anyFailed = true; onError(batch[index], outcome.reason) }
    })
    failures = anyFailed ? failures + 1 : 0
    schedule()
  }

  return {
    start() {
      if (!stopped) return
      stopped = false
      run()
    },
    stop() {
      stopped = true
      clearTimer(timer)
      timer = null
      controller?.abort()
      controller = null
    },
    /** Replace targets (e.g. selected symbol changed) and fetch immediately. */
    setUrls(next) {
      targets = [...next]
      if (stopped) return
      clearTimer(timer)
      run()
    },
    /** Call on visibilitychange. Refreshes when visible and the last fetch is due. */
    visibilityChanged() {
      if (stopped) return
      const current = now()
      if (isHidden()) {
        clearTimer(timer)
        timer = null
        return
      }
      if (timer || controller) return
      if (current - lastRunMs >= MIN_NEWS_POLL_MS) run()
      else timer = setTimer(() => run(), MIN_NEWS_POLL_MS - (current - lastRunMs))
    },
    refresh() {
      if (stopped || controller || now() - lastRunMs < 5_000) return
      clearTimer(timer)
      run()
    },
    get failures() { return failures },
  }
}
