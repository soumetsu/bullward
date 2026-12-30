// Prompt 96: pure helpers for the Performance page (paper automation journal). The backend computes every figure;
// these only shape them for tables, curves and the trade replay chart.

const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
const num = value => {
  if (value === null || value === undefined || value === '') return null
  const number = Number(value)
  return Number.isFinite(number) ? number : null
}
const seconds = value => {
  const time = Date.parse(value ?? '')
  return Number.isFinite(time) ? Math.floor(time / 1000) : null
}

export const money = (value, signed = false) => {
  const number = num(value)
  if (number === null) return '—'
  const text = currency.format(Math.abs(number))
  return number < 0 ? '-' + text : signed && number > 0 ? '+' + text : text
}
export const percent = (value, { rate = false, signed = true, places = 2 } = {}) => {
  const number = num(value)
  if (number === null) return '—'
  const shown = rate ? number * 100 : number
  return (signed && shown > 0 ? '+' : '') + shown.toFixed(places) + '%'
}
export const rMultiple = value => {
  const number = num(value)
  return number === null ? '—' : (number > 0 ? '+' : '') + number.toFixed(2) + 'R'
}
export const fixed = (value, places = 2) => {
  const number = num(value)
  return number === null ? '—' : number.toFixed(places)
}
export const tone = value => {
  const number = num(value)
  return number === null || number === 0 ? '' : number > 0 ? 'positive-change' : 'negative-change'
}
export const minutes = value => {
  const number = num(value)
  if (number === null) return '—'
  if (number < 90) return `${Math.round(number)}m`
  if (number < 60 * 24) return `${(number / 60).toFixed(1)}h`
  return `${(number / 1440).toFixed(1)}d`
}

const STATES = { running: 'Running', waiting_open: 'Waiting for the open', paused: 'Paused', stopped: 'Stopped' }
export const runState = state => STATES[state] ?? state ?? '—'

const EXITS = {
  stop_loss: 'Stop', take_profit: 'Target', trailing_stop: 'Trailing stop', break_even_stop: 'Break-even stop',
  max_hold: 'Max hold', max_hold_bars: 'Max hold', time_cutoff: 'Time cutoff', session_close: 'Session close',
  session_flatten: 'Session flatten', zero_dte_flatten: '0DTE flatten', event_flatten: 'Event flatten', flatten: 'Flatten',
  signal_reversal: 'Signal reversal', owner_reset: 'Reset', position_closed: 'Closed elsewhere', taken_over: 'Taken over',
  scale_out: 'Scale out', regime_exit: 'Regime exit', event_tighten: 'Event tighten', defensive_rebalance: 'Rebalance',
}
export const exitLabel = reason => reason ? EXITS[reason] ?? String(reason).replaceAll('_', ' ') : '—'

/** Cumulative run and SPY returns from finalized days (oldest first), as BullChart line series. */
export function returnCurves(days) {
  const finals = (days ?? []).filter(day => day.final).slice().reverse()
  if (finals.length < 2) return []
  return [['return_pct', '#5587ca', 'Run'], ['spy_return_pct', '#9298a4', 'SPY']].map(([field, color, name]) => {
    let equity = 1
    const points = []
    for (const day of finals) {
      const change = num(day[field])
      if (change === null) continue
      equity *= 1 + change / 100
      const time = seconds(day.session + 'T21:00:00Z')
      if (time !== null) points.push({ time, value: (equity - 1) * 100 })
    }
    return { id: field, name, color, width: 2, points }
  }).filter(line => line.points.length)
}

/** Cumulative realized P&L of finished trades by exit time, for runs that have no finalized day yet. One point per
 * second. */
export function realizedCurve(trades) {
  const closed = (trades ?? []).filter(item => item.finished && num(item.realized) !== null && seconds(item.closed_at) !== null)
    .slice().sort((a, b) => seconds(a.closed_at) - seconds(b.closed_at))
  if (closed.length < 2) return []
  let total = 0
  const points = []
  for (const item of closed) {
    total += num(item.realized)
    const time = seconds(item.closed_at)
    if (points.length && points.at(-1).time === time) points.at(-1).value = total
    else points.push({ time, value: total })
  }
  return points.length < 2 ? [] : [{ id: 'realized', name: 'Realized P&L', color: '#5587ca', width: 2, points }]
}

/** A candle size that shows a trade's whole hold; null for options (no option-premium candles are saved). */
export function replayInterval(trade) {
  const hold = num(trade?.hold_minutes) ?? 0
  if (trade?.instrument === 'option') return null
  return hold <= 90 ? '1m' : hold <= 390 ? '5m' : hold <= 5 * 390 ? '15m' : '1d'
}

/** The candle that contains `time`, by its own timestamp (BullChart selects candles by exact timestamp). */
export function candleAt(rows, value) {
  const time = seconds(value)
  if (time === null) return ''
  let found = ''
  for (const row of rows ?? []) {
    const start = seconds(row.timestamp)
    if (start === null || start > time) break
    found = row.timestamp
  }
  return found
}

const ENTRY = '#1d4ed8', STOP = '#c85b4f', TARGET = '#148574', EXIT = '#7b8794'
/** Entry, stop, target and exit of one closed trade as chart lines, held-period zones and markers. */
export function tradeOverlays(trade) {
  const entry = num(trade?.entry_price), stop = num(trade?.stop), target = num(trade?.target), exit = num(trade?.exit_price)
  const opened = seconds(trade?.opened_at), closed = seconds(trade?.closed_at)
  const lines = [], zones = [], markers = []
  const pct = level => entry ? ` (${level >= entry ? '+' : ''}${(((level - entry) / entry) * 100).toFixed(2)}%)` : ''
  if (entry !== null) lines.push({ id: 'replay-entry', kind: 'plan', price: entry, color: ENTRY, style: 'solid', width: 1.5, title: `ENTRY ${entry.toFixed(2)}` })
  if (stop !== null) lines.push({ id: 'replay-stop', kind: 'plan', price: stop, color: STOP, style: 'dashed', width: 1.5, title: `STOP${pct(stop)}` })
  if (target !== null) lines.push({ id: 'replay-target', kind: 'plan', price: target, color: TARGET, style: 'dashed', width: 1.5, title: `TARGET${pct(target)}` })
  if (exit !== null) lines.push({ id: 'replay-exit', kind: 'plan', price: exit, color: EXIT, style: 'dotted', width: 1.5, title: `EXIT ${exit.toFixed(2)}${pct(exit)}` })
  if (entry !== null && stop !== null && opened !== null) zones.push({ id: 'replay-risk', from: entry, to: stop, fromTime: opened, toTime: closed ?? undefined, color: 'rgba(200, 91, 79, 0.12)' })
  if (entry !== null && target !== null && opened !== null) zones.push({ id: 'replay-reward', from: entry, to: target, fromTime: opened, toTime: closed ?? undefined, color: 'rgba(20, 133, 116, 0.12)' })
  if (opened !== null && entry !== null) markers.push({ time: opened, price: entry, position: 'below', shape: 'arrowUp', color: ENTRY, text: 'Buy' })
  if (closed !== null && exit !== null) markers.push({ time: closed, price: exit, position: 'above', shape: 'arrowDown', color: num(trade.realized) < 0 ? STOP : TARGET, text: exitLabel(trade.exit_reason) })
  return { lines, zones, vlines: [], markers }
}

const SORTS = {
  closed: item => item.closed_at ?? item.opened_at ?? '', symbol: item => item.symbol ?? '', playbook: item => item.playbook ?? '',
  realized: item => num(item.realized) ?? -Infinity, r: item => num(item.r) ?? -Infinity, mae_r: item => num(item.mae_r) ?? -Infinity,
  mfe_r: item => num(item.mfe_r) ?? -Infinity, hold: item => num(item.hold_minutes) ?? -Infinity,
}
// Trades the page has loaded, by id. Each request is numbered when it starts; a copy from a later request replaces
// one from an earlier request, never the other way round, so a slow older-page reply cannot bring back an outdated copy.
// `removed` lists ids that request saw as no longer closed (a position that opened again); they are kept as empty
// entries with that number. `closedTrades` leaves them out.
export function mergeTrades(known, items, seq, removed = []) {
  const next = new Map(known)
  const put = (id, item) => {
    const have = next.get(id)
    if (!have || have.seq <= seq) next.set(id, { item, seq })
  }
  for (const item of items ?? []) put(item.id, item)
  for (const id of removed ?? []) put(id, null)
  return next
}

// Request numbers order when requests start, not when they read, so an older-page reply can still hold a close that a
// detail reply which started earlier saw reopened. The open positions of the detail on screen always win: a trade is
// never shown both open and closed, and it returns to the closed list once a later detail no longer lists it open.
export const closedTrades = (known, active = []) => {
  const open = new Set(active)
  return [...known.values()].filter(entry => entry.item && !open.has(entry.item.id)).map(entry => entry.item)
}

const ACTIVE_ORDER = { running: 0, waiting_open: 1, paused: 2 }

/** The runs the Dashboard shows: every run that is not stopped, running first, then waiting for the open, then paused,
 * newest first within each. */
export function dashboardRuns(runs) {
  return (Array.isArray(runs) ? runs : []).filter(run => run && Object.hasOwn(ACTIVE_ORDER, run.state))
    .sort((a, b) => ACTIVE_ORDER[a.state] - ACTIVE_ORDER[b.state] || String(b.started_at).localeCompare(String(a.started_at)))
}

export function sortTrades(trades, key = 'closed', descending = true) {
  const pick = SORTS[key] ?? SORTS.closed
  const sorted = (trades ?? []).slice().sort((a, b) => {
    const x = pick(a), y = pick(b)
    return x < y ? -1 : x > y ? 1 : 0
  })
  return descending ? sorted.reverse() : sorted
}

/** Two runs' report cards side by side; `better` says which side each metric favours ('' when equal or unknown). */
export function compareCards(left, right) {
  const rows = [
    ['net_pnl', 'Net P&L', money, 1], ['trades', 'Closed trades', value => value ?? '—', 0], ['win_rate', 'Win rate', value => percent(value, { rate: true, signed: false }), 1],
    ['profit_factor', 'Profit factor', value => fixed(value), 1], ['expectancy_r', 'Expectancy', rMultiple, 1],
    ['cost_drag_pct', 'Cost drag', value => percent(value, { signed: false }), -1],
  ]
  return rows.map(([key, label, format, direction]) => {
    const a = num(left?.[key]), b = num(right?.[key])
    const better = !direction || a === null || b === null || a === b ? '' : (a - b) * direction > 0 ? 'left' : 'right'
    return { key, label, left: format(left?.[key]), right: format(right?.[key]), better }
  })
}

/** What the daily record says about a day's AI review when there is no review to open. */
export function reviewNote(day) {
  const review = day?.review
  if (review?.status === 'ok') return ''
  if (review?.status === 'failed') return `Review failed (try ${review.attempts ?? 1} of 3), retrying later`
  if (review?.status === 'unavailable') return 'Review unavailable after 3 tries'
  if (review?.status === 'skipped') return 'No review: ' + String(review.reason ?? '').replace(/\.$/, '').toLowerCase()
  return day?.final ? 'Review pending' : '—'
}

/** Keys of the breakdown tables, in the order the page shows them. */
export const BREAKDOWNS = Object.freeze([
  ['playbook', 'Playbook'], ['symbol', 'Ticker'], ['entry_hour_et', 'Entry hour (ET)'], ['exit_reason', 'Exit'], ['instrument', 'Instrument'],
])
