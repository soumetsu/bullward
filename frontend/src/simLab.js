/** Helpers for the Causal Historical Automation Testing Lab UI (Prompt 98). */

export const SIM_ENGINES = Object.freeze([
  { id: 'legacy_intraday', label: 'Legacy High-Risk Intraday (8 playbooks)', intervals: ['5m', '15m', '1h', '1m'] },
  { id: 'multi_sleeve', label: 'Active Multi-Sleeve (Daily)', intervals: ['1d'] },
  { id: 'auto_select', label: 'Auto-Select Diversified Ensemble', intervals: ['15m', '5m', '1h', '1d'] },
  { id: 'single_strategy', label: 'Single / Combined Strategy', intervals: ['15m', '5m', '1h', '1d', '1m'] },
  { id: 'options_sim', label: 'Options Simulation (Modeled Chain)', intervals: ['15m', '5m', '1d'] },
])

export const SIM_GRANULARITIES = Object.freeze([
  { id: 'continuous', label: 'Continuous · One compounded account' },
  { id: 'single_day', label: 'Single-day batch (1 market day / run)' },
  { id: 'multi_day', label: 'Multi-day windows (N days / run)' },
  { id: 'walk_forward', label: 'Walk-forward · Non-overlapping windows' },
])

export const SIM_AI_MODES = Object.freeze([
  { id: 'none', label: 'Non-AI only (fast parallel)' },
  { id: 'paired_ab', label: 'Paired A/B: Non-AI vs AI-reviewed' },
  { id: 'ai', label: 'AI-reviewed only (DeepSeek + OpenAI)' },
])

export const TRIM_PRESET_LABELS = Object.freeze({
  '': 'Engine default',
  balanced_runner: 'Balanced Runner (staged trims + trail)',
  conservative_lock: 'Conservative Lock (early trim + breakeven)',
  aggressive_runner: 'Aggressive Runner (late trim + wider trail)',
  fixed_tp: 'Fixed Take-Profit (legacy no-trim baseline)',
})

export function formatMoney(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  const n = Number(value)
  const sign = n < 0 ? '-' : ''
  return sign + '$' + Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export function formatSignedMoney(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  const n = Number(value)
  return (n > 0 ? '+' : '') + formatMoney(n)
}

export function formatPct(value, digits = 2) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  const n = Number(value)
  return (n > 0 ? '+' : '') + n.toFixed(digits) + '%'
}

export function formatR(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
  const n = Number(value)
  return (n > 0 ? '+' : '') + n.toFixed(3) + ' R'
}

export function toneOf(value) {
  const n = Number(value)
  if (!Number.isFinite(n) || n === 0) return ''
  return n > 0 ? 'gain' : 'loss'
}

export function curveToLines(curve) {
  if (!Array.isArray(curve) || !curve.length) return []
  const eq = []
  const spy = []
  for (const pt of curve) {
    const time = Math.floor(Date.parse(pt.t) / 1000)
    if (!Number.isFinite(time)) continue
    if (Number.isFinite(Number(pt.equity))) eq.push({ time, value: Number(pt.equity) })
    if (pt.spy_equity != null && Number.isFinite(Number(pt.spy_equity))) spy.push({ time, value: Number(pt.spy_equity) })
  }
  const lines = [{ id: 'equity', name: 'Strategy Equity', color: '#2563eb', width: 2, points: eq }]
  if (spy.length >= 2) lines.push({ id: 'spy', name: 'SPY Buy & Hold', color: '#9ca3af', width: 1.5, points: spy })
  return lines
}

export function sortRuns(runs, key = 'start_date', desc = true) {
  const list = [...(runs || [])]
  const factor = desc ? -1 : 1
  return list.sort((a, b) => {
    const av = a?.[key], bv = b?.[key]
    if (av == null && bv == null) return 0
    if (av == null) return 1
    if (bv == null) return -1
    if (typeof av === 'string' && typeof bv === 'string') return av.localeCompare(bv) * factor
    return (Number(av) - Number(bv)) * factor
  })
}

export function defaultDateSpan(coverage, interval) {
  const info = coverage?.intervals?.[interval]
  if (!info?.latest) return { start: '', end: '' }
  const end = info.latest
  const endMs = Date.parse(end + 'T12:00:00Z')
  const lookbackDays = interval === '1d' ? 3653 : 30
  const startCandidate = new Date(endMs - lookbackDays * 86400_000).toISOString().slice(0, 10)
  const start = info.earliest && startCandidate < info.earliest ? info.earliest : startCandidate
  return { start, end }
}

export const ACTIVE_VARIANTS = Object.freeze({
  control: 'Control · Current Active rules',
  A: 'A · Fresh setups and trading cost filter',
  B: 'B · Add up to 20% SPY',
  C: 'C · Reduce risk as equity grows',
  D: 'D · Up to 60% SPY, historical only',
})

export function points(value) {
  return Number.isFinite(value) ? (value > 0 ? '+' : '') + value.toFixed(2) + ' pp' : '—'
}

export function sampleNotes(experiment) {
  if (!experiment?.runs?.length) return []
  const groups = new Map()
  for (const row of experiment.runs) {
    if (!groups.has(row.variant)) groups.set(row.variant, [])
    groups.get(row.variant).push(row)
  }
  const notes = new Set()
  for (const rows of groups.values()) {
    rows.sort((a, b) => a.start_date.localeCompare(b.start_date))
    if (rows.length > 1) notes.add('Each window starts with fresh capital. Returns are averages across windows.')
    if (rows.some((r, i) => i && r.start_date <= rows[i - 1].end_date))
      notes.add('Overlapping windows count some sessions more than once.')
    const end = rows.at(-1).end_date
    if (end < experiment.config?.end_date)
      notes.add('Last observation ' + end + ' · Requested through ' + experiment.config.end_date)
  }
  return [...notes]
}
