import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  MIN_NEWS_POLL_MS,
  NEWS_POLL_MS,
  createNewsPoller,
  describeNewsError,
  formatNewsAge,
  newsPanelState,
  newsUrl,
  nextNewsDelayMs,
  normalizeNewsResult,
  sentimentFor,
} from './newsFeed.js'

const NOW = Date.parse('2026-12-15T15:00:00Z')

const okPayload = {
  status: 'ok', scope: 'ticker', ticker: 'AAPL', fetched_at: '2026-12-15T14:59:00Z', error: null,
  items: [
    {
      id: 'a1', title: 'Apple beats estimates', publisher: 'Reuters', published_utc: '2026-12-15T14:30:00Z',
      tickers: ['AAPL'], url: 'https://example.com/a1', description: 'Strong quarter.', keywords: [], macro: false,
      insights: [{ ticker: 'AAPL', sentiment: 'positive', reasoning: 'Beat' }, { ticker: 'MSFT', sentiment: 'neutral' }],
    },
    { id: 'bad', title: '', publisher: 'X' },
    { id: 'js', title: 'Script link', url: 'javascript:alert(1)', insights: 'nope' },
  ],
}

function fakeClock(start = NOW) {
  let current = start
  let nextId = 1
  const timers = new Map()
  return {
    now: () => current,
    setTimer(fn, ms) { const id = nextId++; timers.set(id, { fn, at: current + ms }); return id },
    clearTimer(id) { timers.delete(id) },
    delays: () => [...timers.values()].map(t => t.at - current),
    pending: () => timers.size,
    async advance(ms) {
      const target = current + ms
      for (;;) {
        const due = [...timers.entries()].filter(([, t]) => t.at <= target).sort((a, b) => a[1].at - b[1].at)[0]
        if (!due) break
        timers.delete(due[0])
        current = due[1].at
        await due[1].fn()
        await new Promise(resolve => setImmediate(resolve))
      }
      current = target
    },
  }
}

const flush = () => new Promise(resolve => setImmediate(resolve))

test('newsUrl normalizes ticker and clamps limit to 1-20', () => {
  assert.equal(newsUrl(' aapl ', 8), '/api/news?symbol=AAPL&limit=8')
  assert.equal(newsUrl('', 50), '/api/news?limit=20')
  assert.equal(newsUrl(null, 0), '/api/news?limit=1')
  assert.equal(newsUrl('bad ticker!', 5), '/api/news?limit=5')
})

test('normalizeNewsResult drops untitled items and unsafe links', () => {
  const result = normalizeNewsResult(okPayload)
  assert.equal(result.status, 'ok')
  assert.equal(result.scope, 'ticker')
  assert.equal(result.ticker, 'AAPL')
  assert.equal(result.items.length, 2)
  assert.equal(result.items[0].publisher, 'Reuters')
  assert.equal(result.items[0].url, 'https://example.com/a1')
  assert.equal(result.items[1].url, '')
  assert.deepEqual(result.items[1].insights, [])
  assert.equal(result.fetchedAtMs, Date.parse('2026-12-15T14:59:00Z'))
})

test('normalizeNewsResult tolerates missing and malformed payloads', () => {
  assert.equal(normalizeNewsResult(null).status, 'error')
  const unavailable = normalizeNewsResult({ status: 'unavailable', scope: 'market', ticker: null, items: null })
  assert.equal(unavailable.status, 'unavailable')
  assert.deepEqual(unavailable.items, [])
  assert.equal(normalizeNewsResult({ status: 'weird' }).status, 'error')
})

test('sentimentFor prefers the focused ticker, else a unanimous tag', () => {
  const [item] = normalizeNewsResult(okPayload).items
  assert.equal(sentimentFor(item, 'AAPL'), 'positive')
  assert.equal(sentimentFor(item, 'MSFT'), 'neutral')
  assert.equal(sentimentFor(item, ''), '')
  assert.equal(sentimentFor({ insights: [{ ticker: 'A', sentiment: 'negative' }] }), 'negative')
  assert.equal(sentimentFor({ insights: [] }), '')
})

test('formatNewsAge renders relative ages', () => {
  assert.equal(formatNewsAge(NOW - 20_000, NOW), 'Just now')
  assert.equal(formatNewsAge(NOW - 30 * 60_000, NOW), '30m ago')
  assert.equal(formatNewsAge(NOW - 5 * 3_600_000, NOW), '5h ago')
  assert.equal(formatNewsAge(NOW - 72 * 3_600_000, NOW), '3d ago')
  assert.equal(formatNewsAge(NaN, NOW), '')
})

test('newsPanelState covers loading, unavailable, error, stale, empty and ok', () => {
  assert.equal(newsPanelState(null).kind, 'loading')
  assert.equal(newsPanelState(null, { failed: true }).kind, 'error')
  assert.equal(newsPanelState(normalizeNewsResult({ status: 'unavailable', items: [] })).kind, 'unavailable')
  const error = newsPanelState(normalizeNewsResult({ status: 'error', error: 'rate_limited', items: [] }))
  assert.equal(error.kind, 'error')
  assert.match(error.message, /rate limit/)
  const stale = newsPanelState(normalizeNewsResult({ ...okPayload, status: 'stale', error: 'http_503' }), { nowMs: NOW })
  assert.equal(stale.kind, 'stale')
  assert.match(stale.message, /HTTP 503/)
  assert.equal(newsPanelState(normalizeNewsResult(okPayload), { nowMs: NOW + 60 * 60_000 }).kind, 'stale')
  assert.equal(newsPanelState(normalizeNewsResult(okPayload), { nowMs: NOW, failed: true }).kind, 'stale')
  assert.equal(newsPanelState(normalizeNewsResult({ ...okPayload, status: 'empty', items: [] }), { nowMs: NOW }).kind, 'empty')
  assert.equal(newsPanelState(normalizeNewsResult(okPayload), { nowMs: NOW }).kind, 'ok')
  assert.equal(describeNewsError('unauthorized'), 'Massive rejected the API key')
})

test('nextNewsDelayMs never polls faster than 60s and backs off on failure', () => {
  assert.equal(nextNewsDelayMs(1000, 0), MIN_NEWS_POLL_MS)
  assert.equal(nextNewsDelayMs(NEWS_POLL_MS, 0), NEWS_POLL_MS)
  assert.equal(nextNewsDelayMs(NEWS_POLL_MS, 1), NEWS_POLL_MS * 2)
  assert.equal(nextNewsDelayMs(NEWS_POLL_MS, 20), 10 * 60_000)
})

test('poller fetches market and ticker news, then waits at least 60s', async () => {
  const clock = fakeClock()
  const calls = []
  const results = []
  const poller = createNewsPoller({
    urls: [newsUrl('', 8), newsUrl('AAPL', 8)], intervalMs: 1000,
    fetchJson: async url => { calls.push(url); return url.includes('AAPL') ? okPayload : { status: 'empty', scope: 'market', items: [] } },
    onResult: (url, result) => results.push([url, result.status]),
    isHidden: () => false, setTimer: clock.setTimer, clearTimer: clock.clearTimer, now: clock.now, createAbort: () => null,
  })
  poller.start()
  await flush()
  assert.deepEqual(calls, ['/api/news?limit=8', '/api/news?symbol=AAPL&limit=8'])
  assert.deepEqual(results.map(r => r[1]), ['empty', 'ok'])
  assert.deepEqual(clock.delays(), [MIN_NEWS_POLL_MS])
  await clock.advance(59_000)
  assert.equal(calls.length, 2)
  await clock.advance(1_000)
  assert.equal(calls.length, 4)
  poller.stop()
  assert.equal(clock.pending(), 0)
})

test('poller pauses while hidden and resumes on visibility', async () => {
  const clock = fakeClock()
  let hidden = false
  let calls = 0
  const poller = createNewsPoller({
    urls: ['/api/news?limit=8'], fetchJson: async () => { calls++; return okPayload }, onResult: () => {},
    isHidden: () => hidden, setTimer: clock.setTimer, clearTimer: clock.clearTimer, now: clock.now, createAbort: () => null,
  })
  poller.start()
  await flush()
  assert.equal(calls, 1)
  hidden = true
  poller.visibilityChanged()
  assert.equal(clock.pending(), 0)
  await clock.advance(10 * 60_000)
  assert.equal(calls, 1)
  hidden = false
  poller.visibilityChanged()
  await flush()
  assert.equal(calls, 2)
  // Becoming visible again soon after a fetch waits out the minimum interval.
  hidden = true; poller.visibilityChanged(); hidden = false
  await clock.advance(10_000)
  poller.visibilityChanged()
  await flush()
  assert.equal(calls, 2)
  assert.deepEqual(clock.delays(), [MIN_NEWS_POLL_MS - 10_000])
  poller.stop()
})

test('poller reports failures and backs off', async () => {
  const clock = fakeClock()
  const errors = []
  const poller = createNewsPoller({
    urls: ['/api/news?limit=8'], fetchJson: async () => { throw new Error('offline') }, onResult: () => {},
    onError: (url, error) => errors.push(error.message),
    isHidden: () => false, setTimer: clock.setTimer, clearTimer: clock.clearTimer, now: clock.now, createAbort: () => null,
  })
  poller.start()
  await flush()
  assert.deepEqual(errors, ['offline'])
  assert.equal(poller.failures, 1)
  assert.deepEqual(clock.delays(), [NEWS_POLL_MS * 2])
  poller.stop()
})

test('setUrls refetches immediately for a new symbol', async () => {
  const clock = fakeClock()
  const calls = []
  const poller = createNewsPoller({
    urls: [newsUrl('AAPL')], fetchJson: async url => { calls.push(url); return okPayload }, onResult: () => {},
    isHidden: () => false, setTimer: clock.setTimer, clearTimer: clock.clearTimer, now: clock.now, createAbort: () => null,
  })
  poller.start()
  await flush()
  poller.setUrls([newsUrl('MSFT')])
  await flush()
  assert.deepEqual(calls, ['/api/news?symbol=AAPL&limit=8', '/api/news?symbol=MSFT&limit=8'])
  assert.equal(clock.pending(), 1)
  poller.stop()
})
