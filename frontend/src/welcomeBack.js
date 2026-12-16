// Pure helpers for the Welcome back window. The server computes the summary; these only format and decide
// when the browser should ask for it.

export const THRESHOLD_KEY = 'bullward-welcome-threshold'
export const THRESHOLD_EVENT = 'bullward-welcome-threshold'
export const DEFAULT_THRESHOLD = 30
export const MIN_THRESHOLD = 5
export const MAX_THRESHOLD = 1440
export const HEARTBEAT_MS = 60_000
export const SEVERITIES = ['good', 'warn', 'bad', 'info']

export function clampThreshold(value) {
  const minutes = Math.round(Number(value))
  if (value === null || value === '' || !Number.isFinite(minutes)) return DEFAULT_THRESHOLD
  return Math.min(MAX_THRESHOLD, Math.max(MIN_THRESHOLD, minutes))
}

export function readThreshold(storage) {
  try { return clampThreshold(storage?.getItem(THRESHOLD_KEY) ?? DEFAULT_THRESHOLD) }
  catch { return DEFAULT_THRESHOLD }
}

export function writeThreshold(storage, value) {
  const minutes = clampThreshold(value)
  try { storage?.setItem(THRESHOLD_KEY, String(minutes)) } catch { /* private mode: keep the in-memory value */ }
  return minutes
}

export function welcomeUrl(profileId, threshold) {
  return `/api/profiles/${encodeURIComponent(profileId)}/welcome-back?threshold_minutes=${clampThreshold(threshold)}`
}

export function presenceUrl(profileId, dismiss = false) {
  return `/api/profiles/${encodeURIComponent(profileId)}/presence${dismiss ? '/dismiss' : ''}`
}

// After the tab was hidden, ask again only when no heartbeat reached the server for a full threshold.
export function dueForCheck(lastBeatMs, nowMs, thresholdMinutes) {
  if (!Number.isFinite(lastBeatMs)) return true
  return nowMs - lastBeatMs >= clampThreshold(thresholdMinutes) * 60_000
}

export function severityClass(severity) {
  return SEVERITIES.includes(severity) ? severity : 'info'
}

export const SEVERITY_LABELS = { good: 'Good', warn: 'Warning', bad: 'Problem', info: 'Note' }

export function pnlTone(value) {
  const number = Number(value)
  if (!Number.isFinite(number) || number === 0) return 'neutral'
  return number > 0 ? 'positive' : 'negative'
}

export function toneClass(value) {
  return { positive: 'positive-change', negative: 'negative-change', neutral: '' }[pnlTone(value)]
}

export function formatMoney(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return '$0.00'
  const text = '$' + Math.abs(number).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return number > 0 ? '+' + text : number < 0 ? '−' + text : text
}

export function formatAway(minutes) {
  const total = Math.max(0, Math.floor(Number(minutes) || 0))
  const days = Math.floor(total / 1440)
  const hours = Math.floor((total % 1440) / 60)
  const mins = total % 60
  if (days) return hours ? `${days} d ${hours} h` : `${days} d`
  if (hours) return mins ? `${hours} h ${mins} min` : `${hours} h`
  return `${mins} min`
}

const EXIT_LABELS = [
  ['stops', 'Stop loss', 'warn'],
  ['take_profits', 'Take profit', 'good'],
  ['trailing', 'Trailing stop', 'info'],
  ['zero_dte_flatten', '0DTE flatten', 'info'],
  ['time_cutoff', 'Time cutoff', 'info'],
  ['manual', 'Closed outside engine', 'info'],
]

export function exitItems(exits = {}) {
  return EXIT_LABELS.map(([key, label, tone]) => ({ key, label, count: Number(exits[key]) || 0, tone }))
    .filter(item => item.count > 0)
}

export function exitTotal(exits = {}) {
  return EXIT_LABELS.reduce((sum, [key]) => sum + (Number(exits[key]) || 0), 0)
}

export function runTone(run) {
  if (run.status === 'running') return run.resumed_after_restart ? 'info' : 'good'
  return 'warn'
}

export function runLabel(run) {
  const status = run.status === 'running'
    ? (run.resumed_after_restart ? 'Running · resumed after restart' : 'Running')
    : 'Stopped'
  return `${(run.symbols || []).join(', ')} · ${run.strategy} · ${status}`
}
