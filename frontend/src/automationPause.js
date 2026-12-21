// Pause and resume of a live automation run (Prompt 79 E2). Pure helpers for the automation desk: the backend owns
// pausing, the feasibility check and resuming; the page only shows the result and sends the owner's choice.

export const OUTCOMES = ['feasible', 'feasible_with_changes', 'not_feasible']
const OUTCOME_LABELS = { feasible: 'Feasible', feasible_with_changes: 'Feasible with changes', not_feasible: 'Not feasible' }
const CHECK_STATUSES = ['ok', 'change', 'block']
const EVENT_TEXT = {
  pause: 'Paused',
  auto_pause: 'Paused by the system after backend downtime',
  resume: 'Resumed',
  continue: 'Continued after backend downtime',
  daily_loss: 'Daily loss limit reached',
}

// 'running' | 'paused' | 'stopped' | 'none' for an automation_state run.
export function runPhase(run) {
  if (!run || typeof run !== 'object') return 'none'
  if (!run.enabled) return 'stopped'
  return run.paused || run.paused_at ? 'paused' : 'running'
}

export function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0))
  if (total < 60) return `${total} s`
  const minutes = Math.floor(total / 60)
  if (minutes < 60) return `${minutes} min`
  const hours = Math.floor(minutes / 60), restMinutes = minutes % 60
  if (hours < 24) return restMinutes ? `${hours} h ${restMinutes} min` : `${hours} h`
  const days = Math.floor(hours / 24), restHours = hours % 24
  return restHours ? `${days} d ${restHours} h` : `${days} d`
}

// Seconds from an ISO time to ``nowMs`` (never negative), or null for a missing/invalid time.
export function secondsSince(iso, nowMs = Date.now()) {
  const at = Date.parse(iso ?? '')
  return Number.isFinite(at) ? Math.max(0, Math.round((nowMs - at) / 1000)) : null
}

export function formatWhen(iso) {
  const at = Date.parse(iso ?? '')
  if (!Number.isFinite(at)) return '—'
  return new Date(at).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

// Desk status label: this view's run first, then runs seen through the portfolio summary.
export function statusLabel({ phase, otherRunning = false, otherPaused = false, popout = false }) {
  if (phase === 'running') return 'Running'
  if (phase === 'paused') return 'Paused'
  if (otherRunning) return popout ? 'Running' : 'Running in another view'
  if (otherPaused) return 'Paused'
  return 'Stopped'
}

// Who paused and why, for the resume card heading.
export function pauseSummary(run, nowMs = Date.now()) {
  const pause = run?.pause
  if (!pause) return null
  const system = pause.paused_by === 'system'
  const elapsed = secondsSince(pause.paused_at, nowMs)
  return {
    by: system ? 'the system' : 'you',
    system,
    at: pause.paused_at,
    when: formatWhen(pause.paused_at),
    elapsed: elapsed == null ? '—' : formatDuration(elapsed),
    reason: typeof pause.reason === 'string' && pause.reason ? pause.reason : null,
  }
}

// The strategy set per ticker that a resume would pick up (auto runs: the active selection; fixed runs: the
// run's strategy for every ticker).
export function pausedStrategies(state) {
  const run = state?.run
  if (!run) return []
  const items = Array.isArray(state.symbols) ? state.symbols : []
  if (run.selection === 'auto') {
    return items.map(item => {
      const selection = item?.selection ?? null
      const active = Array.isArray(selection?.active) ? selection.active : []
      const watchOnly = selection?.status === 'awaiting_confirmation' || !active.length
      return {
        symbol: item.symbol,
        strategies: active.map(member => member?.label || member?.strategy).filter(Boolean),
        watchOnly,
        source: selection?.source ?? null,
      }
    })
  }
  const name = String(run.strategy_name || run.strategy || '').trim() || 'Fixed strategy'
  const symbols = items.length ? items.map(item => item.symbol) : Array.isArray(run.symbols) ? run.symbols : [run.symbol]
  return symbols.filter(Boolean).map(symbol => ({ symbol, strategies: [name], watchOnly: false, source: 'fixed' }))
}

// Normalized feasibility result; unknown shapes become a safe "unavailable" result that cannot resume.
export function normalizeFeasibility(payload) {
  const outcome = OUTCOMES.includes(payload?.outcome) ? payload.outcome : null
  const list = value => Array.isArray(value) ? value.filter(item => typeof item === 'string' && item) : []
  const checks = Array.isArray(payload?.checks) ? payload.checks
    .filter(check => check && typeof check === 'object' && typeof check.label === 'string')
    .map(check => ({
      key: String(check.key ?? check.label),
      label: check.label,
      status: CHECK_STATUSES.includes(check.status) ? check.status : 'change',
      detail: typeof check.detail === 'string' ? check.detail : '',
    })) : []
  return {
    outcome,
    label: outcome ? OUTCOME_LABELS[outcome] : 'Check unavailable',
    tone: outcome === 'feasible' ? 'ok' : outcome === 'feasible_with_changes' ? 'warn' : 'block',
    checks,
    changes: list(payload?.changes),
    reasons: list(payload?.reasons),
    checkedAt: typeof payload?.checked_at === 'string' ? payload.checked_at : null,
    elapsed: typeof payload?.elapsed === 'string' ? payload.elapsed : null,
    market: typeof payload?.market?.label === 'string' ? payload.market.label : null,
    nextOpen: typeof payload?.market?.next_open === 'string' ? payload.market.next_open : null,
    canResume: outcome === 'feasible' || outcome === 'feasible_with_changes',
    resumeLabel: outcome === 'feasible_with_changes' ? 'Resume with these changes' : 'Resume automation',
  }
}

// Pause/resume history lines for the run's decisions panel, newest first.
export function runEventLines(events) {
  if (!Array.isArray(events)) return []
  return events.filter(event => event && EVENT_TEXT[event.kind]).map((event, index) => {
    const parts = [EVENT_TEXT[event.kind]]
    if (event.kind === 'pause' || event.kind === 'resume') parts[0] += event.actor === 'system' ? ' by the system' : ' by you'
    if (event.elapsed && (event.kind === 'resume' || event.kind === 'continue')) parts.push(`after ${event.elapsed}`)
    if (event.elapsed && event.kind === 'auto_pause') parts.push(`(down ${event.elapsed})`)
    if (event.label) parts.push(`· check: ${event.label}`)
    if (Number(event.cancelled_entries) > 0) {
      parts.push(`· ${event.cancelled_entries} pending entr${event.cancelled_entries === 1 ? 'y' : 'ies'} cancelled`)
    }
    const detail = [...(event.reasons ?? []), ...(event.changes ?? [])].filter(Boolean)
    return {
      key: `${event.kind}-${event.at}-${index}`,
      when: formatWhen(event.at),
      text: parts.join(' '),
      detail: event.kind === 'auto_pause' && event.reason ? event.reason : detail.join(' '),
    }
  })
}
