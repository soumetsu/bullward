/** Words, checks and request bodies of the option quote history section (Prompt 101). No requests and no state here. */
import { contractParts } from './contractLabel.js'
import { formatMoney, formatPct, formatSignedMoney, toneOf } from './simLab.js'

const API = '/api/option-history'
export const optionHistoryUrl = (path, profileId, query = {}) =>
  `${API}/${path}?${new URLSearchParams({ profile_id: profileId, ...Object.fromEntries(Object.entries(query).filter(([, value]) => value)) })}`
export const IMPORT_URL = API + '/imports'
export const REPLAYS_URL = API + '/replays'

export const SCHWAB_DATASET = 'schwab'
export const MAX_IMPORT_BYTES = 25_000_000
export const MAX_ROWS_SHOWN = 100
export const REPLAY_INTERVALS = Object.freeze(['1d', '1h', '30m', '15m', '5m'])

export const STRUCTURES = Object.freeze([
  { id: 'single_then_vertical', label: 'Single, or a vertical if none fits' },
  { id: 'single', label: 'Single calls and puts' },
  { id: 'vertical', label: 'Debit verticals' },
])
export const RISK_BASES = Object.freeze([
  { id: 'full_premium', label: 'Whole premium at risk' },
  { id: 'stop', label: 'Distance to the stop' },
])

// ---------------------------------------------------------------- words

const number = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value)) ? Number(value) : null
export const count = value => number(value) === null ? '—' : Number(value).toLocaleString('en-US')
const percent = (value, digits = 1) => number(value) === null ? '—' : Number(value).toFixed(digits) + '%'
export const premium = value => number(value) === null ? '—' : '$' + Number(value).toFixed(2)
const plural = (n, one, many = one + 's') => `${count(n)} ${Number(n) === 1 ? one : many}`

const moment = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
const precise = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit' })
const isoDay = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' })
const format = (formatter, value) => {
  const at = Date.parse(value ?? '')
  return Number.isFinite(at) ? formatter.format(at) + ' ET' : '—'
}
export const timeText = value => format(moment, value)
export const secondsText = value => format(precise, value)
/** The New York calendar day of a moment, as a date input needs it. */
export const easternDay = value => {
  const at = value instanceof Date ? value.getTime() : Date.parse(value ?? '')
  return Number.isFinite(at) ? isoDay.format(at) : ''
}

const REASONS = Object.freeze({
  // Recorder: why a five-minute slot was not stored
  unconfigured: 'Schwab is not set up', rate_limited: 'Schwab rate limit reached',
  unauthorized: 'Schwab sign-in needed', source_disabled: 'Schwab data source is off', provider_error: 'Schwab did not answer properly', delayed: 'Quotes were delayed', stale_underlying: 'Stock quote was stale',
  no_quotes: 'No usable option quotes', late: 'Not finished within the five minutes', disk_cap: 'Storage limit reached', database_error: 'Could not be saved',
  // Replay: why a signal did not become a position
  no_contract_passed: 'No contract passed the entry checks', no_vertical_passed: 'No vertical passed the entry checks', debit_exceeds_width: 'Vertical cost as much as it can pay',
  no_quotes_at_decision: 'No recorded quotes at the signal', no_quotes_at_fill: 'No recorded quotes for the fill', leg_quote_missing: 'A leg had no quote at the fill',
  fill_gate_failed: 'Fill quote failed the entry checks', legs_not_synchronized: 'Leg quotes were too far apart in time', not_confirmed: 'Stock moved against the signal before the fill',
  price_moved: 'Price ran more than 5% above the decision', insufficient_size: 'Nothing displayed at the ask', insufficient_cash: 'Not enough cash', risk_budget: 'One contract exceeds the risk limit',
  position_cap: 'One contract exceeds the position limit', not_sizable: 'No whole contract could be sized', max_positions: 'Position limit reached', day_order_expired: 'Session ended before a fill',
  signal_ended: 'Signal ended before a fill', entry_window_missed: 'No recorded quotes in the rest of the entry window',
  superseded: 'Replaced by a newer signal', direction_not_recoverable: 'Lab run does not say call or put', closes_opposite_position: 'Closed the opposite position instead',
  already_holding: 'Already holding this ticker', outside_range: 'Outside the replayed sessions',
  // Exits
  scale_out: 'Trim', take_profit: 'Target', stop_loss: 'Stop', trailing_stop: 'Trailing stop', time_cutoff: 'Time limit', signal_exit: 'Signal ended', opposite_signal: 'Opposite signal',
  no_follow_through: 'No follow-through', expired_worthless: 'Expired worthless', expired_without_quote: 'Expired without a closing quote',
})
/** Rejections caused by missing data, not by the market or the account: these are the ones that block a result. */
const MISSING_DATA = new Set(['no_quotes_at_decision', 'no_quotes_at_fill', 'leg_quote_missing', 'entry_window_missed', 'legs_not_synchronized', 'direction_not_recoverable'])
const humanize = code => { const text = String(code ?? '').replaceAll('_', ' ').trim(); return text ? text[0].toUpperCase() + text.slice(1) : '—' }
export const reasonText = code => (Object.hasOwn(REASONS, code ?? '') ? REASONS[code] : humanize(code))
/** A detail repeats the backend's codes, such as "no_contract_passed (spread_pct_too_wide)": the same words without the underscores. */
export const detailText = detail => String(detail ?? '').replace(/\b[a-z]+(?:_[a-z]+)+\b/g, code => Object.hasOwn(REASONS, code) ? REASONS[code] : code.replaceAll('_', ' '))

const HEALTH = Object.freeze({
  ok: ['Recording', 'good', 'The latest five-minute snapshot is stored for every ticker.'],
  degraded: ['Recording with gaps', 'warn', 'Quotes are arriving, but the last pass missed at least one ticker.'],
  waiting: ['Waiting for the first snapshot', 'info', 'The session has just opened.'],
  stalled: ['Stalled', 'bad', 'The market is open, but nothing was stored in the last ten minutes.'],
  market_closed: ['Market closed', 'info', 'Quotes are recorded in regular sessions only.'],
  login_required: ['Schwab sign-in needed', 'bad', 'Nothing is recorded until Schwab is connected again. Missed quotes cannot be recovered.'],
  unconfigured: ['Schwab is not set up', 'warn', 'Connect Schwab to record quotes, or import a licensed file.'],
  disabled: ['Recorder off', 'warn', 'Recording is switched off in the backend settings.'],
  disk_cap: ['Storage limit reached', 'bad', 'No new snapshots are stored until space is freed or the limit is raised.'],
})
export function healthView(status) {
  const [label, tone, note] = HEALTH[status?.health] ?? [humanize(status?.health), 'info', '']
  return { label, tone, note }
}
export function diskText(disk) {
  if (!disk) return '—'
  return `${count(Math.round(disk.used_mb))} of ${count(disk.cap_mb)} MB${disk.new_contracts ? '' : ' · no new contracts'}`
}

// ---------------------------------------------------------------- datasets and coverage

export const datasetName = item => item.source === 'schwab' ? 'Recorded Schwab quotes' : `${item.name} (${item.vendor})`

/** One row per ticker. `tone` is the reader's cue: nothing stored, some slots missing, or complete. */
export function coverageRows(coverage) {
  return (coverage?.symbols ?? []).map(row => ({
    ...row,
    tone: !row.captured_slots ? 'bad' : row.captured_slots < row.expected_slots ? 'warn' : 'good',
    pct: percent(row.coverage_pct),
    slots: `${count(row.captured_slots)} / ${count(row.expected_slots)}`,
    span: row.first_at ? `${easternDay(row.first_at)} to ${easternDay(row.last_at)}` : 'None yet',
    missing: (row.incomplete ?? []).map(day => `${day.date} (${day.captured}/${day.expected})`).join(', '),
  }))
}
export const recordedSymbols = coverage => (coverage?.symbols ?? []).filter(row => row.captured_slots > 0).map(row => row.symbol)

/** First and last New York day with stored quotes, or null. */
export function recordedRange(coverage) {
  const rows = (coverage?.symbols ?? []).filter(row => row.first_at && row.last_at)
  if (!rows.length) return null
  return { start: rows.map(row => easternDay(row.first_at)).sort()[0], end: rows.map(row => easternDay(row.last_at)).sort().at(-1) }
}

/** What the reader should know before a replay runs into missing quotes. Empty when the range lies inside the recording. */
export function rangeNote(range, start, end) {
  if (!range) return 'This dataset has no quotes yet, so every signal would be rejected.'
  if (!start || !end) return ''
  if (end < range.start || start > range.end) return `Quotes exist from ${range.start} to ${range.end} only. Every signal in the chosen dates would be rejected.`
  if (start < range.start || end > range.end) return `Quotes exist from ${range.start} to ${range.end}. Signals outside those dates will be rejected.`
  return ''
}

// ---------------------------------------------------------------- import

export const emptyImport = () => ({ name: '', vendor: '', license_ref: '', license_confirmed: false, dataset_id: '' })

export function importProblem(form, file) {
  if (!file) return 'Choose a CSV file.'
  if (file.size > MAX_IMPORT_BYTES) return 'Choose a file under 25 MB. Split a larger one and add the parts to one dataset.'
  if (!file.size) return 'The file is empty.'
  if (!form.name.trim()) return 'Name the dataset.'
  if (!form.vendor.trim()) return 'Name the vendor.'
  if (form.license_ref.trim().length < 3) return 'Enter the licence or invoice reference.'
  if (!form.license_confirmed) return 'Confirm that your licence allows this use.'
  return ''
}
export const importBody = (profileId, form, data) => ({
  profile_id: profileId, name: form.name.trim(), vendor: form.vendor.trim(), license_ref: form.license_ref.trim(), license_confirmed: form.license_confirmed === true,
  ...(form.dataset_id ? { dataset_id: form.dataset_id } : {}), data,
})
export function importedText(result) {
  const skipped = [
    result.duplicates && `${plural(result.duplicates, 'repeated quote')} skipped`,
    result.outside_session && `${plural(result.outside_session, 'row')} outside regular sessions skipped`,
    result.thinned_snapshots && `${plural(result.thinned_snapshots, 'extra snapshot')} within five minutes skipped`,
    result.without_delta && `${plural(result.without_delta, 'quote')} without delta, which cannot be selected as a contract`,
  ].filter(Boolean)
  return `Stored ${plural(result.quotes, 'quote')} in ${plural(result.snapshots, 'snapshot')}, ${timeText(result.first_at)} to ${timeText(result.last_at)}.${skipped.length ? ' ' + skipped.join('; ') + '.' : ''}`
}
/** A failed request as { message, rows }. An answer that never came may still have done its work. */
export function failureView(cause, lostText = '') {
  const lost = cause?.code === 'backend_unavailable' || (cause?.status >= 200 && cause?.status < 300)
  return { message: lost && lostText ? lostText : cause?.message ?? 'The request failed.', rows: Array.isArray(cause?.detail?.rows) ? cause.detail.rows : [] }
}

// ---------------------------------------------------------------- replay request

/** Percentages here are what a person types; the request wants fractions. */
export const emptyReplay = () => ({
  name: 'Quote replay', dataset_id: SCHWAB_DATASET, start_date: '', end_date: '', source: 'cached', strategy: 'ema', interval: '1d', symbols: [], run_id: '',
  structure: 'single_then_vertical', starting_equity: 100_000, risk_pct: 2, risk_basis: 'full_premium', max_position_pct: 25, max_positions: 6, max_contracts: 20,
  partial_exits: true, follow_signal_exit: true, confirm_entry: false, entry_window_minutes: 30, follow_through_sessions: 0, commission_per_contract: 0.65, slippage_per_share: 0.01,
})
/** [key, name, lowest, highest, whole]: the backend's own bounds. */
export const REPLAY_BOUNDS = Object.freeze([
  ['starting_equity', 'Starting equity', 1_000, 100_000_000, false], ['risk_pct', 'Risk per trade', 0.1, 5, false], ['max_position_pct', 'Largest position', 1, 50, false],
  ['max_positions', 'Open positions', 1, 20, true], ['max_contracts', 'Contracts per trade', 1, 200, true], ['entry_window_minutes', 'Entry window', 0, 390, true],
  ['follow_through_sessions', 'Follow-through sessions', 0, 20, true], ['commission_per_contract', 'Commission', 0.65, 10, false], ['slippage_per_share', 'Slippage', 0.01, 1, false],
])
export function replayProblem(form, today = easternDay(new Date())) {
  if (!form.name.trim()) return 'Name the replay.'
  if (!form.start_date || !form.end_date) return 'Choose the first and last day.'
  if (form.start_date > form.end_date) return 'The first day must be on or before the last day.'
  if (form.end_date > today) return 'The last day is in the future.'
  if (form.source === 'lab_run' && !form.run_id) return 'Choose a Lab run.'
  if (form.source === 'cached' && !form.strategy) return 'Choose a strategy.'
  if (form.source === 'cached' && !form.symbols.length) return 'Choose at least one ticker.'
  if (form.source === 'cached' && form.symbols.length > 20) return 'Choose at most 20 tickers.'
  for (const [key, name, low, high, whole] of REPLAY_BOUNDS) {
    const value = number(form[key])
    if (value === null || value < low || value > high || (whole && !Number.isInteger(value))) {
      return `${name} must be ${whole ? 'a whole number ' : ''}from ${low.toLocaleString('en-US')} to ${high.toLocaleString('en-US')}.`
    }
  }
  return ''
}
const fraction = value => Number((Number(value) / 100).toFixed(6))
export function replayBody(profileId, form) {
  const { source, strategy, interval, symbols, run_id, risk_pct, max_position_pct, name, ...rest } = form
  return {
    ...rest, ...Object.fromEntries(REPLAY_BOUNDS.map(([key]) => [key, Number(form[key])])),
    profile_id: profileId, name: name.trim(), risk_pct: fraction(risk_pct), max_position_pct: fraction(max_position_pct),
    signals: source === 'lab_run' ? { kind: 'lab_run', run_id } : { kind: 'cached', symbols: [...symbols], strategy, interval },
  }
}
export const labRunText = run => `${run.name} · ${run.variant} · ${run.start_date === run.end_date ? run.start_date : `${run.start_date} to ${run.end_date}`} · ${plural(run.total_trades, 'trade')}`
export const labRunNote = run => !run ? '' : run.direction_basis === 'recomputed'
  ? 'This run used modeled options and did not store call or put. The direction is worked out again from the cached candles, and its modeled exits are left behind.'
  : 'Only the entry times, directions and signal exits are taken over. The Lab’s prices and results are left behind.'

// ---------------------------------------------------------------- replay answer

export const isRunning = replay => replay?.status === 'running'
const STATUS = Object.freeze({ running: 'Running', completed: 'Completed', failed: 'Failed', interrupted: 'Interrupted' })
export const statusText = replay => STATUS[replay?.status] ?? humanize(replay?.status)

export function sourceText(request) {
  const signals = request?.signals
  if (signals?.kind === 'cached') return `${signals.strategy} on ${signals.interval} candles · ${signals.symbols.join(', ')}`
  if (signals?.kind === 'lab_run') return 'Signals of a Lab run'
  return signals?.kind === 'submitted' ? plural(signals.count, 'submitted signal') : ''
}

/** The verdict on the data first, and on the result second. Nothing here can promote a strategy. */
export function evidenceView(result) {
  const evidence = result?.evidence
  if (!evidence) return null
  const origin = evidence.source === 'schwab' ? 'recorded Schwab quotes' : 'an imported licensed file'
  const base = { origin, blockers: evidence.blockers ?? [], hidden: Math.max(0, (evidence.blocker_count ?? 0) - (evidence.blockers?.length ?? 0)) }
  if (!evidence.coverage_complete) {
    return { ...base, tone: 'bad', label: 'Incomplete data', note: `${plural(evidence.blocker_count, 'gap')} in the data. These results cannot count as evidence, whatever the profit.` }
  }
  if (evidence.disqualifiers?.length) return { ...base, tone: 'warn', label: 'Not evidence', note: `The data is complete, but this cannot count: ${evidence.disqualifiers.join(' ')}` }
  if (evidence.qualifies) return { ...base, tone: 'good', label: 'Passes the research screen', note: 'Complete data and all SPY targets met in the past. This is not a promotion and switches nothing on: forward results and your review come first.' }
  if (result.benchmark?.status === 'below_targets') return { ...base, tone: 'warn', label: 'Below the research targets', note: 'The data is complete, but the result does not beat SPY by the required margin.' }
  return { ...base, tone: 'info', label: 'Too short to judge', note: 'The data is complete, but the period is too short for the SPY targets, which need five years.' }
}

export function metricRows(result) {
  const m = result.metrics, spy = result.benchmark?.spy_return_pct, coverage = result.coverage
  return [
    { label: 'Net P&L', value: formatSignedMoney(m.net_pnl), tone: toneOf(m.net_pnl) },
    { label: 'Return', value: formatPct(m.return_pct), tone: toneOf(m.return_pct) },
    { label: 'SPY, same days', value: formatPct(spy), hint: 'Dividends reinvested, from the same starting balance.' },
    { label: 'Max drawdown', value: percent(m.max_drawdown_pct, 2) },
    { label: 'Positions', value: `${count(m.positions)}${m.open_positions ? ` (${count(m.open_positions)} open)` : ''}` },
    { label: 'Win rate', value: percent(m.win_rate) },
    { label: 'Profit factor', value: m.profit_factor ?? '—' },
    { label: 'Expectancy', value: m.expectancy_r === null || m.expectancy_r === undefined ? '—' : `${m.expectancy_r > 0 ? '+' : ''}${m.expectancy_r.toFixed(2)} R`, tone: toneOf(m.expectancy_r) },
    { label: 'Total costs', value: formatMoney(m.total_costs), hint: 'Half the spread, slippage and fees on every leg.' },
    { label: 'Cost drag', value: percent(m.cost_drag_pct), hint: 'Costs as a share of the result before costs.' },
    { label: 'Positions marked', value: percent(coverage?.position_mark_pct), hint: `${count(coverage?.position_slots_marked)} of ${count(coverage?.position_slots_expected)} five-minute marks` },
    { label: 'Blocked exits', value: count(coverage?.blocked_exit_attempts), hint: 'Exit attempts that met no bid or no displayed size.' },
    { label: 'Open without a buyer', value: count(coverage?.residual_contracts), hint: 'Contracts still open at the end beyond the size displayed at the bid.' },
  ]
}

/** Quotes against the Lab's model, on closed contracts only. */
export function comparisonView(result) {
  const c = result.comparison
  const gap = number(c?.model_overstatement)
  return {
    rows: [
      { label: 'At recorded quotes', value: formatSignedMoney(c?.actual_net_pnl), tone: toneOf(c?.actual_net_pnl) },
      { label: 'Modeled', value: formatSignedMoney(c?.theoretical_net_pnl), tone: '' },
      { label: 'Model minus quotes', value: formatSignedMoney(gap), tone: '' },
      { label: 'Median entry price error', value: formatPct(c?.median_entry_model_error_pct), tone: '' },
    ],
    note: !result.trades?.length ? 'No contract was closed, so there is nothing to compare.' : gap > 0 ? `The model made this look ${formatMoney(gap)} better than the recorded quotes did.`
      : gap < 0 ? `The model made this look ${formatMoney(-gap)} worse than the recorded quotes did.` : 'The model and the recorded quotes agree.',
  }
}

const LEGS = Object.freeze({ long_entry: 'Long leg, entry', short_entry: 'Short leg, entry', long_exit: 'Long leg, exit', short_exit: 'Short leg, exit' })
export const costRows = result => Object.entries(LEGS).map(([role, label]) => ({ role, label, ...result.cost_by_leg?.[role] })).filter(row => row.contracts > 0)
  .map(row => ({ ...row, total: row.spread + row.slippage + row.fees }))

export function rejectionRows(result) {
  return Object.entries(result.signals?.rejected_by_reason ?? {}).map(([reason, n]) => ({ reason, count: n, label: reasonText(reason), data: MISSING_DATA.has(reason) }))
}

/** "NVDA 01/29/2027 100C", or "100C / 105C" for a vertical. */
export function contractsText(codes, now = new Date()) {
  const parts = (codes ?? []).map(code => contractParts(code, now))
  if (!parts.length || parts.some(part => !part)) return (codes ?? []).join(' / ')
  return `${parts[0].symbol} ${parts[0].date} ${parts.map(part => part.strike + part.type[0]).join(' / ')}`
}

/** Every filled leg with the quote it was filled on, in the order of the fills. */
export function fillRows(result) {
  const row = (at, leg, action) => ({ at, action, role: LEGS[leg.role] ?? leg.role, contract: contractsText([leg.code]), quantity: leg.contracts,
    bid: `${premium(leg.bid)} × ${count(leg.bid_size)}`, ask: `${premium(leg.ask)} × ${count(leg.ask_size)}`, quote_at: leg.quote_at, cost: leg.spread + leg.slippage + leg.fees })
  return [
    ...(result.positions ?? []).flatMap(position => position.entry_legs.map(leg => row(position.entry_at, leg, 'Entry'))),
    ...(result.trades ?? []).flatMap(trade => trade.exit_legs.map(leg => row(trade.exit_at, leg, reasonText(trade.exit_reason)))),
  ].sort((a, b) => a.at < b.at ? -1 : a.at > b.at ? 1 : 0)
}

/** Positions that were still open after the last session, at their last mark. */
export const openRows = result => (result.positions ?? []).filter(position => position.open_quantity > 0).map(position => ({ ...position, mark: position.marks.at(-1) ?? null }))

/** Daily closes in the shape of curveToLines in simLab.js. */
export const dailyCurve = result => (result?.daily ?? []).map(row => ({ t: row.date + 'T21:00:00Z', equity: row.equity, spy_equity: row.spy_equity }))

/** The first rows of a long table, and the words for the rest. */
export const firstRows = (rows, limit = MAX_ROWS_SHOWN) => ({ rows: rows.slice(0, limit), more: rows.length > limit ? `Showing the first ${count(limit)} of ${count(rows.length)}.` : '' })
