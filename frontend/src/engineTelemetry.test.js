import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_POLL_MS,
  MAX_BACKOFF_MS,
  STALE_AFTER_MS,
  createEngineTelemetryPoller,
  formatFreshness,
  initialEngineTelemetryState,
  isTelemetryStale,
  nextPollDelayMs,
  summarizeEngineTelemetry,
} from './engineTelemetry.js'

function createFakeClock(startMs = 1_700_000_000_000) {
  let current = startMs
  let nextId = 1
  const timers = new Map()
  return {
    now: () => current,
    setTimer(fn, ms) {
      const id = nextId++
      timers.set(id, { fn, at: current + ms })
      return id
    },
    clearTimer(id) {
      timers.delete(id)
    },
    pendingCount: () => timers.size,
    async advance(ms) {
      const target = current + ms
      while (true) {
        let earliestId = null
        let earliest = null
        for (const [id, entry] of timers.entries()) {
          if (entry.at <= target && (!earliest || entry.at < earliest.at)) {
            earliest = entry
            earliestId = id
          }
        }
        if (!earliest) break
        timers.delete(earliestId)
        current = earliest.at
        earliest.fn()
        for (let i = 0; i < 10; i += 1) await Promise.resolve()
      }
      current = target
    },
  }
}

test('nextPollDelayMs applies bounded exponential backoff', () => {
  assert.equal(nextPollDelayMs({ baseMs: 15_000, consecutiveFailures: 0, maxBackoffMs: 60_000 }), 15_000)
  assert.equal(nextPollDelayMs({ baseMs: 15_000, consecutiveFailures: 1, maxBackoffMs: 60_000 }), 15_000)
  assert.equal(nextPollDelayMs({ baseMs: 15_000, consecutiveFailures: 2, maxBackoffMs: 60_000 }), 30_000)
  assert.equal(nextPollDelayMs({ baseMs: 15_000, consecutiveFailures: 3, maxBackoffMs: 60_000 }), 60_000)
  assert.equal(nextPollDelayMs({ baseMs: 15_000, consecutiveFailures: 10, maxBackoffMs: 60_000 }), 60_000)
  assert.equal(nextPollDelayMs({ baseMs: DEFAULT_POLL_MS, consecutiveFailures: 5, maxBackoffMs: MAX_BACKOFF_MS }), MAX_BACKOFF_MS)
})

test('formatFreshness and isTelemetryStale report readable age and staleness', () => {
  const base = 1_700_000_000_000
  assert.equal(formatFreshness(null, base), 'Not checked yet')
  assert.equal(formatFreshness(base - 2_000, base), 'Just now')
  assert.equal(formatFreshness(base - 18_000, base), '18s ago')
  assert.equal(formatFreshness(base - 125_000, base), '2m ago')
  assert.equal(formatFreshness(base - 3_900_000, base), '1h 5m ago')
  assert.equal(isTelemetryStale(base - 30_000, base, STALE_AFTER_MS), false)
  assert.equal(isTelemetryStale(base - STALE_AFTER_MS - 1, base, STALE_AFTER_MS), true)
})

test('summarizeEngineTelemetry distinguishes server/feed status from selected-portfolio automation and unknown workspace states', () => {
  const nowMs = 1_700_000_100_000

  const disabledWithFreshWorkspace = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'ready',
    healthOk: true,
    checkedAtMs: nowMs - 2_000,
    status: {
      snapshot: 'disabled',
      history: { RTH: 'disabled', PRE: 'disabled', ATH: 'disabled', OVN: 'disabled' },
      saved_minutes: { RTH: 500 },
      recordings: {},
    },
  }, {
    nowMs,
    workspaceFresh: true,
    workspaceCheckedAtMs: nowMs - 2_000,
    selectedPortfolioName: 'Default',
    selectedPortfolioAutomatedSymbols: [],
  })
  assert.equal(disabledWithFreshWorkspace.tone, 'disabled')
  assert.equal(disabledWithFreshWorkspace.badge, 'Server · Feed off')
  assert.equal(disabledWithFreshWorkspace.feedLabel, 'Live feed disabled')
  assert.equal(disabledWithFreshWorkspace.savedMinutes, 500)
  assert.equal(disabledWithFreshWorkspace.automation.state, 'off')
  assert.equal(disabledWithFreshWorkspace.automation.label, 'Not enabled for Default')
  assert.doesNotMatch(disabledWithFreshWorkspace.announcement, /ago|Just now/)

  // When workspace is not polled (e.g. replay/backtest/voice/profile) or stale/errored, automation must be Unknown
  const nonWorkspacePage = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'ready',
    healthOk: true,
    checkedAtMs: nowMs - 2_000,
    status: { snapshot: 'disabled', history: { RTH: 'disabled' }, saved_minutes: {} },
  }, {
    nowMs,
    workspaceFresh: false,
    workspaceCheckedAtMs: nowMs - 2_000,
    selectedPortfolioName: 'Default',
    selectedPortfolioAutomatedSymbols: ['AAPL'],
  })
  assert.equal(nonWorkspacePage.automation.state, 'unknown')
  assert.equal(nonWorkspacePage.automation.label, 'Unknown')

  const staleWorkspace = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'ready',
    healthOk: true,
    checkedAtMs: nowMs - 2_000,
    status: { snapshot: 'disabled', history: { RTH: 'disabled' }, saved_minutes: {} },
  }, {
    nowMs,
    workspaceFresh: true,
    workspaceCheckedAtMs: nowMs - STALE_AFTER_MS - 1_000,
    selectedPortfolioName: 'Default',
    selectedPortfolioAutomatedSymbols: [],
  })
  assert.equal(staleWorkspace.automation.state, 'unknown')

  const erroredWorkspace = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'ready',
    healthOk: true,
    checkedAtMs: nowMs - 2_000,
    status: { snapshot: 'disabled', history: { RTH: 'disabled' }, saved_minutes: {} },
  }, {
    nowMs,
    workspaceFresh: true,
    workspaceCheckedAtMs: nowMs - 1_000,
    workspaceError: 'HTTP 500',
    selectedPortfolioName: 'Default',
    selectedPortfolioAutomatedSymbols: ['AAPL'],
  })
  assert.equal(erroredWorkspace.automation.state, 'unknown')

  // Saved automated_symbols on selected portfolio is labeled as enabled for selected portfolio, not active tab
  const partialLive = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'ready',
    healthOk: true,
    checkedAtMs: nowMs - 10_000,
    status: {
      snapshot: 'live',
      history: { RTH: 'updated', PRE: 'updated', ATH: 'updated', OVN: 'subscription' },
      saved_minutes: { RTH: 1000, PRE: 200 },
    },
  }, {
    nowMs,
    workspaceFresh: true,
    workspaceCheckedAtMs: nowMs - 5_000,
    selectedPortfolioName: 'Growth',
    selectedPortfolioAutomatedSymbols: ['AAPL', 'MSFT'],
  })
  assert.equal(partialLive.tone, 'healthy')
  assert.equal(partialLive.badge, 'Server · Feed live')
  assert.match(partialLive.feedLabel, /partial sessions/i)
  assert.match(partialLive.detail, /OVN:/)
  assert.equal(partialLive.automation.state, 'enabled')
  assert.equal(partialLive.automation.label, 'Enabled for Growth (2 symbols)')
  assert.match(partialLive.automation.detail, /Does not prove a tab is driving/i)

  const staleLive = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'ready',
    healthOk: true,
    checkedAtMs: nowMs - 120_000,
    status: { snapshot: 'live', history: { RTH: 'updated' }, saved_minutes: {} },
  }, { nowMs })
  assert.equal(staleLive.stale, true)
  assert.equal(staleLive.tone, 'degraded')
  assert.equal(staleLive.badge, 'Server · Stale')
  assert.doesNotMatch(staleLive.announcement, /ago/)

  const offline = summarizeEngineTelemetry({
    ...initialEngineTelemetryState(),
    phase: 'offline',
    healthOk: false,
    checkedAtMs: nowMs - 45_000,
    error: 'Failed to fetch',
    status: { snapshot: 'disabled', history: {}, saved_minutes: { RTH: 5 } },
  }, { nowMs })
  assert.equal(offline.tone, 'offline')
  assert.equal(offline.badge, 'Server offline')
  assert.match(offline.freshness, /45s ago/)
  assert.equal(offline.savedMinutes, 5)
  assert.doesNotMatch(offline.announcement, /ago/)
})

test('the selected portfolio standing state takes precedence over legacy enabled symbols', () => {
  const nowMs = 1_700_000_100_000
  const options = {
    nowMs, workspaceFresh: true, workspaceCheckedAtMs: nowMs, selectedPortfolioName: 'Swing paper',
    selectedPortfolioAutomatedSymbols: ['SPY'],
  }
  for (const [state, label] of [['running', 'Running'], ['waiting_open', 'Waiting for the open'], ['paused', 'Paused']]) {
    const summary = summarizeEngineTelemetry(initialEngineTelemetryState(), {
      ...options, selectedPortfolioAutomation: { state },
    })
    assert.equal(summary.automation.state, state)
    assert.equal(summary.automation.label, label + ' for Swing paper')
  }
})

test('poller probes /api/health on HTTP errors, timeouts, and invalid status payloads, backs off, and cleans up', async () => {
  const clock = createFakeClock()
  let hidden = false
  const calls = []
  let mode = 'ok'
  let healthOk = true
  let abortedSignals = 0

  const fetchJson = (url, { signal } = {}) => {
    calls.push(url)
    return new Promise((resolve, reject) => {
      signal?.addEventListener('abort', () => {
        abortedSignals += 1
        const err = new Error('Aborted')
        err.name = 'AbortError'
        reject(err)
      }, { once: true })

      if (url === '/api/health') {
        if (healthOk) resolve({ status: 'ok' })
        else reject(new Error('Health down'))
        return
      }

      if (mode === 'hang') return

      if (mode === 'ok') {
        resolve({
          snapshot: 'disabled',
          history: { RTH: 'disabled' },
          saved_minutes: { RTH: 42 },
          recordings: {},
          checked_at: '2026-12-14T15:00:00Z',
        })
        return
      }
      if (mode === 'invalid') {
        resolve({})
        return
      }
      if (mode === 'partial-invalid') {
        resolve({ snapshot: 'live', history: { RTH: 'updated' } })
        return
      }
      if (mode === 'http500') {
        const err = new Error('Internal Server Error')
        err.status = 500
        reject(err)
        return
      }
      reject(new Error('Network down'))
    })
  }

  const poller = createEngineTelemetryPoller({
    fetchJson,
    baseIntervalMs: 10_000,
    maxBackoffMs: 40_000,
    timeoutMs: 2_000,
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    isHidden: () => hidden,
  })

  poller.start()
  for (let i = 0; i < 6; i += 1) await Promise.resolve()
  assert.deepEqual(calls, ['/api/status'])
  assert.equal(poller.getState().phase, 'ready')

  // HTTP 500 on /api/status -> /api/health succeeds -> degraded while keeping prior snapshot
  mode = 'http500'
  healthOk = true
  await clock.advance(10_000)
  assert.deepEqual(calls, ['/api/status', '/api/status', '/api/health'])
  assert.equal(poller.getState().phase, 'degraded')
  assert.equal(poller.getState().healthOk, true)
  assert.equal(poller.getState().status.saved_minutes.RTH, 42)

  // Invalid /api/status payload ({} and partial missing recordings/saved_minutes) -> /api/health succeeds -> degraded
  mode = 'invalid'
  healthOk = true
  await clock.advance(10_000)
  assert.deepEqual(calls.slice(-2), ['/api/status', '/api/health'])
  assert.equal(poller.getState().phase, 'degraded')
  assert.match(poller.getState().error, /invalid payload/i)

  mode = 'partial-invalid'
  healthOk = true
  poller.refresh({ manual: true })
  for (let i = 0; i < 10; i += 1) await Promise.resolve()
  assert.deepEqual(calls.slice(-2), ['/api/status', '/api/health'])
  assert.equal(poller.getState().phase, 'degraded')
  assert.equal(poller.getState().status.saved_minutes.RTH, 42)

  // Slow/timed-out /api/status while /api/health is fine -> degraded (NOT falsely offline)
  mode = 'hang'
  healthOk = true
  poller.refresh({ manual: true })
  await clock.advance(2_000)
  assert.deepEqual(calls.slice(-2), ['/api/status', '/api/health'])
  assert.equal(poller.getState().phase, 'degraded')
  assert.equal(poller.getState().healthOk, true)
  assert.match(poller.getState().error, /timed out/i)

  // Timed-out /api/status when /api/health also fails -> offline
  healthOk = false
  poller.refresh({ manual: true })
  await clock.advance(2_000)
  assert.equal(poller.getState().phase, 'offline')
  assert.equal(poller.getState().healthOk, false)

  // Hidden tab pauses polling cleanly
  const countBeforeHide = calls.length
  hidden = true
  poller.handleVisibilityChange()
  assert.equal(clock.pendingCount(), 0)
  await clock.advance(60_000)
  assert.equal(calls.length, countBeforeHide)

  // Visible recovers cleanly
  mode = 'ok'
  healthOk = true
  hidden = false
  poller.handleVisibilityChange()
  for (let i = 0; i < 6; i += 1) await Promise.resolve()
  assert.equal(poller.getState().phase, 'ready')
  assert.equal(poller.getState().consecutiveFailures, 0)

  poller.dispose()
  assert.equal(clock.pendingCount(), 0)
})

test('aborted older request finally does not clear newer controller on manual supersede', async () => {
  const clock = createFakeClock()
  const signals = []

  const fetchJson = (url, { signal } = {}) => {
    signals.push(signal)
    return new Promise((resolve, reject) => {
      signal?.addEventListener('abort', () => {
        const err = new Error('Aborted')
        err.name = 'AbortError'
        reject(err)
      }, { once: true })
    })
  }

  const poller = createEngineTelemetryPoller({
    fetchJson,
    baseIntervalMs: 30_000,
    timeoutMs: 5_000,
    now: clock.now,
    setTimer: clock.setTimer,
    clearTimer: clock.clearTimer,
    isHidden: () => false,
  })

  // Start request #1 (hangs)
  poller.start()
  assert.equal(signals.length, 1)
  assert.equal(signals[0].aborted, false)

  // Immediately supersede with manual refresh #2
  poller.refresh({ manual: true })
  assert.equal(signals.length, 2)
  assert.equal(signals[0].aborted, true)
  assert.equal(signals[1].aborted, false)

  // Flush microtasks so request #1's rejected promise runs its finally block
  for (let i = 0; i < 8; i += 1) await Promise.resolve()

  // Now dispose(): request #2's controller must STILL be tracked and aborted!
  poller.dispose()
  assert.equal(signals[1].aborted, true)
  assert.equal(clock.pendingCount(), 0)
})
