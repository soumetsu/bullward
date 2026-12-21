/**
 * Read-only backend server & market-feed telemetry model and bounded poller.
 *
 * Uses existing read-only FastAPI endpoints:
 * - GET /api/status (primary status, snapshot/history feed states, saved coverage)
 * - GET /api/health (lightweight fallback probe when /api/status fails with HTTP error,
 *   timeout, or invalid payload)
 *
 * Strictly separates backend/feed reachability from paper automation state.
 */

import { requestJson } from './api.js'

export const DEFAULT_POLL_MS = 30_000
export const TECHNICAL_POLL_MS = 15_000
export const REQUEST_TIMEOUT_MS = 5_000
export const STALE_AFTER_MS = 90_000
export const MAX_BACKOFF_MS = 60_000

export const FEED_STATUS_LABELS = Object.freeze({
  connecting: 'Connecting to Webull',
  waiting: 'Waiting for a price',
  live: 'Polling Webull snapshots',
  updated: 'Last request succeeded',
  unconfigured: 'Webull credentials not configured',
  unauthorized: 'Webull authentication failed',
  token: 'Verify Webull OpenAPI token',
  forbidden: 'Webull OpenAPI permission denied',
  subscription: 'Webull subscription unavailable',
  limited: 'Webull rate limit reached · retrying',
  empty: 'No Webull data returned',
  invalid: 'Webull response invalid',
  unavailable: 'Webull unavailable · retrying',
  disconnected: 'Upstream disconnected · retrying',
  disabled: 'Feed disabled',
})

const HEALTHY_HISTORY_CODES = new Set(['updated', 'connecting'])

export function initialEngineTelemetryState() {
  return {
    phase: 'loading',
    status: null,
    healthOk: null,
    checkedAtMs: null,
    lastAttemptAtMs: null,
    consecutiveFailures: 0,
    error: '',
    checking: false,
  }
}

export function nextPollDelayMs({
  baseMs = DEFAULT_POLL_MS,
  consecutiveFailures = 0,
  maxBackoffMs = MAX_BACKOFF_MS,
} = {}) {
  const safeBase = Math.max(1000, Number(baseMs) || DEFAULT_POLL_MS)
  const safeMax = Math.max(safeBase, Number(maxBackoffMs) || MAX_BACKOFF_MS)
  if (!consecutiveFailures || consecutiveFailures <= 1) return safeBase
  const scaled = safeBase * (2 ** Math.min(consecutiveFailures - 1, 6))
  return Math.min(safeMax, scaled)
}

export function formatFreshness(checkedAtMs, nowMs = Date.now()) {
  if (checkedAtMs == null || !Number.isFinite(checkedAtMs)) return 'Not checked yet'
  const ageMs = Math.max(0, nowMs - checkedAtMs)
  if (ageMs < 5_000) return 'Just now'
  const seconds = Math.floor(ageMs / 1000)
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m ago`
}

export function isTelemetryStale(checkedAtMs, nowMs = Date.now(), staleAfterMs = STALE_AFTER_MS) {
  if (checkedAtMs == null || !Number.isFinite(checkedAtMs)) return false
  return nowMs - checkedAtMs > staleAfterMs
}

function summarizePaperAutomation({
  nowMs = Date.now(),
  staleAfterMs = STALE_AFTER_MS,
  automationRunningLocally = false,
  workspaceFresh = false,
  workspaceCheckedAtMs = null,
  workspaceError = '',
  selectedPortfolioName = '',
  selectedPortfolioAutomation,
  selectedPortfolioAutomatedSymbols = null,
} = {}) {
  if (automationRunningLocally && !selectedPortfolioAutomation) {
    return {
      state: 'running_local',
      label: 'Running in this view (paper only)',
      detail: 'Simulated orders driven by this open tab. Not live trading or a background server trader.',
    }
  }

  const workspaceStale = workspaceCheckedAtMs != null
    ? isTelemetryStale(workspaceCheckedAtMs, nowMs, staleAfterMs)
    : true

  if (!workspaceFresh || workspaceError || workspaceStale || !Array.isArray(selectedPortfolioAutomatedSymbols)) {
    return {
      state: 'unknown',
      label: 'Unknown',
      detail: 'Workspace automation state is unavailable or not refreshed on this view. Paper simulation only.',
    }
  }

  const uniqueSymbols = [...new Set(selectedPortfolioAutomatedSymbols.filter(Boolean))]
  const scope = selectedPortfolioName ? ` for ${selectedPortfolioName}` : ' for selected portfolio'
  if (selectedPortfolioAutomation && ['running', 'waiting_open', 'paused'].includes(selectedPortfolioAutomation.state)) {
    const state = selectedPortfolioAutomation.state
    const label = { running: 'Running', waiting_open: 'Waiting for the open', paused: 'Paused' }[state]
    return { state, label: label + scope,
      detail: state === 'waiting_open' ? 'Standing paper automation continues at the next regular session.'
        : state === 'paused' ? 'New paper entries are paused. Protective exits continue.'
          : 'Standing paper automation is running on the backend.' }
  }

  if (uniqueSymbols.length > 0) {
    const countLabel = `${uniqueSymbols.length} ${uniqueSymbols.length === 1 ? 'symbol' : 'symbols'}`
    return {
      state: 'enabled',
      label: `Enabled${scope} (${countLabel})`,
      detail: 'Saved paper automation setting. Does not prove a tab is driving the run, and never trades live.',
    }
  }

  return {
    state: 'off',
    label: `Not enabled${scope}`,
    detail: 'No saved paper automation setting for this portfolio. Paper simulation only, never live trading.',
  }
}

function savedMinutesCount(status) {
  if (!status || !status.saved_minutes || typeof status.saved_minutes !== 'object') return null
  return Object.values(status.saved_minutes).reduce((sum, value) => {
    const n = Number(value)
    return sum + (Number.isFinite(n) && n > 0 ? n : 0)
  }, 0)
}

function isPlainObject(value) {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value))
}

function isValidStatusPayload(data) {
  return Boolean(
    isPlainObject(data) &&
    typeof data.snapshot === 'string' &&
    isPlainObject(data.history) &&
    isPlainObject(data.recordings) &&
    isPlainObject(data.saved_minutes),
  )
}

function summarizeFeed(status) {
  const snapshot = status?.snapshot
  const history = status?.history && typeof status.history === 'object' ? status.history : {}
  const historyEntries = Object.entries(history)
  const historyValues = historyEntries.map(([, code]) => code)
  const updatedSessions = historyEntries.filter(([, code]) => code === 'updated').map(([key]) => key)
  const failedSessions = historyEntries.filter(([, code]) => !HEALTHY_HISTORY_CODES.has(code) && code !== 'disabled')

  if (snapshot === 'disabled' && (!historyValues.length || historyValues.every((code) => code === 'disabled'))) {
    return {
      tone: 'disabled',
      badge: 'Server · Feed off',
      feedLabel: 'Live feed disabled',
      detail: 'Local API is online. Market feed polling is disabled. Saved history and simulation stay available.',
    }
  }

  if (snapshot === 'live') {
    const rthStatus = history.RTH
    const rthFailed = rthStatus !== undefined && !HEALTHY_HISTORY_CODES.has(rthStatus)
    if (rthFailed) {
      return {
        tone: 'degraded',
        badge: 'Server · Degraded',
        feedLabel: 'Snapshots live · RTH history issue',
        detail: `Snapshots are polling, while RTH history reports ${FEED_STATUS_LABELS[rthStatus] ?? rthStatus}.`,
      }
    }
    if (failedSessions.length) {
      const notes = failedSessions.map(([key, code]) => `${key}: ${FEED_STATUS_LABELS[code] ?? code}`).join(', ')
      return {
        tone: 'healthy',
        badge: 'Server · Feed live',
        feedLabel: 'Webull feed live (partial sessions)',
        detail: `Snapshots live. Limited sessions: ${notes}.`,
      }
    }
    return {
      tone: 'healthy',
      badge: 'Server · Feed live',
      feedLabel: 'Webull feed live',
      detail: 'Read-only Webull snapshots and bar history are active.',
    }
  }

  if ((snapshot === 'connecting' || snapshot === 'waiting') && !failedSessions.length) {
    return {
      tone: 'connecting',
      badge: 'Server · Connecting',
      feedLabel: snapshot === 'waiting' ? 'Waiting for quotes' : 'Connecting feed',
      detail: 'Local API is online and initializing read-only Webull polling.',
    }
  }

  const snapshotText = FEED_STATUS_LABELS[snapshot] ?? (snapshot ? String(snapshot) : 'Status unknown')
  if (updatedSessions.length) {
    return {
      tone: 'degraded',
      badge: 'Server · Degraded',
      feedLabel: `Snapshots degraded · ${updatedSessions.join('/')} bars ok`,
      detail: `Snapshots: ${snapshotText}. Bar history updated for ${updatedSessions.join(', ')}.`,
    }
  }

  return {
    tone: 'degraded',
    badge: 'Server · Feed issue',
    feedLabel: snapshotText,
    detail: 'Local API is online, but market polling is degraded. Saved candles remain readable.',
  }
}

export function summarizeEngineTelemetry(state, options = {}) {
  const current = state ?? initialEngineTelemetryState()
  const nowMs = options.nowMs ?? Date.now()
  const staleAfterMs = options.staleAfterMs ?? STALE_AFTER_MS
  const freshness = formatFreshness(current.checkedAtMs, nowMs)
  const stale = isTelemetryStale(current.checkedAtMs, nowMs, staleAfterMs)
  const automation = summarizePaperAutomation({ ...options, nowMs, staleAfterMs })
  const savedMinutes = savedMinutesCount(current.status)

  if (current.phase === 'loading' && !current.status) {
    return {
      tone: 'neutral',
      badge: 'Server · Checking',
      serverLabel: 'Checking backend',
      feedLabel: 'Reading feed status',
      freshness,
      stale: false,
      detail: 'Checking read-only backend status…',
      announcement: 'Checking backend status.',
      savedMinutes: null,
      checking: Boolean(current.checking),
      error: '',
      automation,
    }
  }

  if (current.phase === 'offline' || current.healthOk === false) {
    const suffix = current.error ? ` ${current.error}` : ''
    const detail = current.checkedAtMs != null
      ? `Backend unreachable.${suffix}`
      : `Cannot reach local FastAPI server.${suffix}`
    return {
      tone: 'offline',
      badge: 'Server offline',
      serverLabel: 'Backend unreachable',
      feedLabel: 'Unavailable while offline',
      freshness: current.checkedAtMs != null ? `Last seen ${freshness}` : 'Never reached',
      stale: true,
      detail,
      announcement: 'Backend unreachable.',
      savedMinutes,
      checking: Boolean(current.checking),
      error: current.error || 'Backend unreachable.',
      automation,
    }
  }

  if (current.phase === 'degraded' && current.healthOk === true && current.error) {
    return {
      tone: 'degraded',
      badge: 'Server · Degraded',
      serverLabel: 'API reachable (status degraded)',
      feedLabel: 'Status check degraded',
      freshness: current.checkedAtMs != null ? `Last status ${freshness}` : 'No status snapshot yet',
      stale: true,
      detail: `Health check passed, but /api/status failed: ${current.error}`,
      announcement: 'API reachable, status check degraded.',
      savedMinutes,
      checking: Boolean(current.checking),
      error: current.error,
      automation,
    }
  }

  const feedSummary = summarizeFeed(current.status)
  if (stale) {
    return {
      tone: feedSummary.tone === 'disabled' ? 'disabled' : 'degraded',
      badge: 'Server · Stale',
      serverLabel: 'Backend status stale',
      feedLabel: feedSummary.feedLabel,
      freshness: `Stale · ${freshness}`,
      stale: true,
      detail: feedSummary.detail,
      announcement: `Backend status stale. ${feedSummary.feedLabel}.`,
      savedMinutes,
      checking: Boolean(current.checking),
      error: current.error || '',
      automation,
    }
  }

  return {
    tone: feedSummary.tone,
    badge: feedSummary.badge,
    serverLabel: 'Backend reachable',
    feedLabel: feedSummary.feedLabel,
    freshness: `Checked ${freshness}`,
    stale: false,
    detail: feedSummary.detail,
    announcement: `Backend reachable. ${feedSummary.feedLabel}.`,
    savedMinutes,
    checking: Boolean(current.checking),
    error: '',
    automation,
  }
}

export function createEngineTelemetryPoller({
  fetchJson = requestJson,
  onUpdate = () => {},
  baseIntervalMs = DEFAULT_POLL_MS,
  maxBackoffMs = MAX_BACKOFF_MS,
  timeoutMs = REQUEST_TIMEOUT_MS,
  now = () => Date.now(),
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  isHidden = () => (typeof document !== 'undefined' ? Boolean(document.hidden) : false),
} = {}) {
  let state = initialEngineTelemetryState()
  let currentBaseMs = baseIntervalMs
  let started = false
  let disposed = false
  let activeRequestId = 0
  let inFlightController = null
  let inFlightHealthController = null
  let activeTimeoutTimer = null
  let pollTimer = null

  function emit() {
    onUpdate({ ...state })
  }

  function clearScheduledPoll() {
    if (pollTimer != null) {
      clearTimer(pollTimer)
      pollTimer = null
    }
  }

  function scheduleNext() {
    clearScheduledPoll()
    if (disposed || !started || isHidden()) return
    const delay = nextPollDelayMs({
      baseMs: currentBaseMs,
      consecutiveFailures: state.consecutiveFailures,
      maxBackoffMs,
    })
    pollTimer = setTimer(() => {
      pollTimer = null
      if (!disposed && !isHidden()) refresh({ manual: false })
    }, delay)
  }

  async function fetchWithTimeout(url, setSlot, clearSlot) {
    const controller = new AbortController()
    setSlot(controller)
    let timedOut = false
    const timer = setTimer(() => {
      if (activeTimeoutTimer === timer) activeTimeoutTimer = null
      timedOut = true
      controller.abort()
    }, timeoutMs)
    activeTimeoutTimer = timer
    try {
      return await fetchJson(url, { signal: controller.signal })
    } catch (cause) {
      if (timedOut) {
        const timeoutError = new Error('Status check timed out.')
        timeoutError.name = 'TimeoutError'
        throw timeoutError
      }
      throw cause
    } finally {
      clearTimer(timer)
      if (activeTimeoutTimer === timer) activeTimeoutTimer = null
      clearSlot(controller)
    }
  }

  async function probeHealth(requestId) {
    try {
      const result = await fetchWithTimeout(
        '/api/health',
        (controller) => { inFlightHealthController = controller },
        (controller) => { if (inFlightHealthController === controller) inFlightHealthController = null },
      )
      if (disposed || requestId !== activeRequestId) return null
      return Boolean(result && result.status === 'ok')
    } catch {
      if (disposed || requestId !== activeRequestId) return null
      return false
    }
  }

  async function refresh({ manual = false } = {}) {
    if (disposed) return state
    if (inFlightController || inFlightHealthController) {
      if (!manual) return state
      inFlightController?.abort()
      inFlightHealthController?.abort()
    }
    clearScheduledPoll()

    const requestId = ++activeRequestId
    state = { ...state, checking: true, lastAttemptAtMs: now() }
    emit()

    try {
      const data = await fetchWithTimeout(
        '/api/status',
        (controller) => { inFlightController = controller },
        (controller) => { if (inFlightController === controller) inFlightController = null },
      )
      if (disposed || requestId !== activeRequestId) return state
      if (!isValidStatusPayload(data)) {
        const invalidError = new Error('Status endpoint returned an invalid payload.')
        invalidError.name = 'InvalidStatusError'
        throw invalidError
      }
      state = {
        ...state,
        phase: 'ready',
        status: data,
        healthOk: true,
        checkedAtMs: now(),
        consecutiveFailures: 0,
        error: '',
        checking: false,
      }
    } catch (cause) {
      if (disposed || requestId !== activeRequestId) return state
      if (cause?.name === 'AbortError') return state

      const consecutiveFailures = state.consecutiveFailures + 1
      const message = typeof cause?.message === 'string' && cause.message
        ? cause.message
        : 'Backend unreachable.'

      let healthOk = false
      let phase = 'offline'
      const shouldProbeHealth =
        typeof cause?.status === 'number' ||
        cause?.name === 'TimeoutError' ||
        cause?.name === 'InvalidStatusError'

      if (shouldProbeHealth) {
        const probe = await probeHealth(requestId)
        if (disposed || requestId !== activeRequestId) return state
        if (probe === true) {
          healthOk = true
          phase = 'degraded'
        }
      }

      state = {
        ...state,
        phase,
        healthOk,
        consecutiveFailures,
        error: message,
        checking: false,
      }
    }

    if (!disposed && requestId === activeRequestId) {
      emit()
      scheduleNext()
    }
    return state
  }

  function start() {
    if (disposed || started) return
    started = true
    refresh({ manual: false })
  }

  function handleVisibilityChange() {
    if (disposed || !started) return
    if (isHidden()) {
      clearScheduledPoll()
      return
    }
    if (inFlightController || inFlightHealthController) return
    const elapsed = state.lastAttemptAtMs == null ? Infinity : now() - state.lastAttemptAtMs
    if (elapsed >= currentBaseMs) {
      refresh({ manual: false })
    } else {
      scheduleNext()
    }
  }

  function handleOnline() {
    if (disposed || !started || isHidden()) return
    refresh({ manual: false })
  }

  function setBaseInterval(nextMs) {
    if (!Number.isFinite(nextMs) || nextMs < 1000) return
    currentBaseMs = nextMs
    if (started && !disposed && !inFlightController && !inFlightHealthController && !isHidden()) {
      scheduleNext()
    }
  }

  function dispose() {
    if (disposed) return
    disposed = true
    activeRequestId += 1
    clearScheduledPoll()
    if (activeTimeoutTimer != null) {
      clearTimer(activeTimeoutTimer)
      activeTimeoutTimer = null
    }
    inFlightController?.abort()
    inFlightHealthController?.abort()
    inFlightController = null
    inFlightHealthController = null
  }

  return {
    start,
    refresh,
    handleVisibilityChange,
    handleOnline,
    setBaseInterval,
    dispose,
    getState: () => ({ ...state }),
  }
}
