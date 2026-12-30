/** Words and rows of the corporate actions section (backend/corporate_action_routes.py). The server decides what is covered. */

const BASE = '/api/corporate-actions'
export const MAX_FILE_BYTES = 1_000_000
export const EVENT_LIMIT = 500
const MAX_SYMBOLS = 50                       // per request
const SOURCES = { issuer: 'State Street file', csv: 'CSV import', webull: 'Webull', massive: 'Massive' }
const KINDS = { distribution: 'Distributions', split: 'Splits' }

export const sourceName = source => SOURCES[source] ?? String(source ?? '—')
export const kindName = kind => KINDS[kind] ?? String(kind ?? '—')
export const cleanSymbols = symbols => [...new Set((Array.isArray(symbols) ? symbols : [])
  .map(symbol => String(symbol ?? '').trim().toUpperCase()).filter(symbol => symbol && !symbol.includes(',')))]
export const listedSymbols = text => cleanSymbols(String(text ?? '').split(/[\s,;]+/))

// ---------------------------------------------------------------- dates

const newYork = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' })
const clock = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' })

export const marketToday = (now = Date.now()) => newYork.format(now)
export function dayBefore(day) {
  return new Date(Date.parse(day + 'T12:00:00Z') - 86_400_000).toISOString().slice(0, 10)
}
export function timeText(value) {
  const at = Date.parse(value ?? '')
  return Number.isFinite(at) ? clock.format(at) + ' ET' : '—'
}
export const rangeText = (from, to) => from === to ? from : `${from} to ${to}`

// ---------------------------------------------------------------- addresses

/** One address per 50 symbols, which is what the server takes at once. Empty dates are left to the server. */
export function coverageUrls(profileId, symbols, start, end, interval) {
  const names = cleanSymbols(symbols), urls = []
  for (let at = 0; at < names.length; at += MAX_SYMBOLS) {
    const query = new URLSearchParams({ profile_id: profileId, symbols: names.slice(at, at + MAX_SYMBOLS).join(',') })
    if (start) query.set('start', start)
    if (end) query.set('end', end)
    if (interval) query.set('interval', interval)
    urls.push(`${BASE}/coverage?${query}`)
  }
  return urls
}
export const eventsUrl = (profileId, symbol, history) =>
  `${BASE}/events?${new URLSearchParams({ profile_id: profileId, symbol, history: String(Boolean(history)), limit: String(EVENT_LIMIT) })}`
export const importUrl = BASE + '/import'
export const withdrawUrl = (profileId, batchId) =>
  `${BASE}/import/${encodeURIComponent(batchId)}?${new URLSearchParams({ profile_id: profileId })}`

/** The answers of several addresses as one. Only the symbols' own parts add up; the rest is the same in each. */
export function mergeCoverage(reports) {
  const all = name => reports.flatMap(report => report[name] ?? [])
  return { ...reports[0], ready: reports.every(report => report.ready === true), errors: [...new Set(all('errors'))],
    warnings: [...new Set(all('warnings'))], coverage: all('coverage'), events: reports.reduce((sum, report) => sum + (report.events ?? 0), 0) }
}

// ---------------------------------------------------------------- gaps

const GAP = /^(\S+): no verified (distribution|split) record for (\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})\.$/

/** The server's problems: missing dates as rows (both kinds in one row where the dates agree), the rest as sentences. */
export function splitProblems(errors) {
  const gaps = new Map(), other = []
  for (const text of errors ?? []) {
    const [, symbol, kind, from, to] = GAP.exec(text) ?? []
    if (!symbol) { other.push(text); continue }
    const key = [symbol, from, to].join(' ')
    if (!gaps.has(key)) gaps.set(key, { key, symbol, from, to, kinds: [] })
    gaps.get(key).kinds.push(kindName(kind))
  }
  return { gaps: [...gaps.values()].map(gap => ({ ...gap, missing: gap.kinds.join(' and ').replace(' and S', ' and s') })), other }
}

/** Why some gaps are there although nothing is wrong. */
export function gapNotes(gaps, end, today = marketToday()) {
  const notes = [], recent = dayBefore(today)
  if (gaps.some(gap => gap.to >= recent)) notes.push('The newest days may still be open. A source confirms a day in the evening or the next morning, after it has published.')
  if (gaps.some(gap => end && gap.to > end && gap.kinds.includes(KINDS.split))) notes.push('Splits are checked past your last date, because a later split changes the older prices.')
  return notes
}

const count = (number, one, many = one + 's') => `${number} ${number === 1 ? one : many}`

/** The line that shows while the section is closed. Only the server's own `ready` makes it green. */
export function statusOf(report, symbols, error = '') {
  if (!symbols.length) return { tone: 'idle', text: 'No stocks chosen' }
  if (error) return { tone: 'bad', text: 'Coverage could not be read' }
  if (!report) return { tone: 'idle', text: 'Checking…' }
  if (report.ready === true) return { tone: 'ok', text: `Complete · ${count(report.events, 'distribution')}` }
  const { gaps, other } = splitProblems(report.errors)
  const parts = [gaps.length && count(gaps.length, 'gap'), other.length && `${other.length} to check`].filter(Boolean)
  return { tone: 'bad', text: parts.join(' · ') || 'Not complete' }
}

// ---------------------------------------------------------------- sources

const STATUS = { ok: 'OK', partial: 'Partly read', error: 'Failed', throttled: 'Limit reached', not_entitled: 'Not in the plan', withdrawn: 'Withdrawn' }
const DETAIL = {
  interrupted: 'stopped half way', file_not_current: 'the file is older than the last trading day, asked again later', nav_not_current: 'the file does not reach the last trading day yet', page_cut_off: 'the answer was cut off, older dates only',
  timeout: 'no answer in time', network: 'no connection', http_429: 'too many requests', too_large: 'the file was too large', too_many_pages: 'too many pages',
  bad_workbook: 'the file could not be opened', format_changed: 'the file has a new layout', incomplete_file: 'the file was incomplete', wrong_fund: 'the file was for another fund',
  malformed: 'the answer could not be read', bad_date: 'a date could not be read', bad_number: 'a number could not be read', bad_currency: 'a currency was missing',
  subscription: 'the subscription does not include it', forbidden: 'access was refused', limited: 'too many requests',
}
const LISTS = { rows_no_longer_listed: 'records the source no longer lists were retired', too_many_withdrawals: 'too many records vanished at once, old ones kept', unreadable_rows: 'some rows could not be read' }

function detailText(detail) {
  if (!detail) return ''
  const [code, names] = String(detail).split(': ')
  if (names && LISTS[code]) return `${LISTS[code]} (${names.replaceAll(',', ', ')})`
  return DETAIL[detail] ?? String(detail).replaceAll('_', ' ')
}
function datasetText(dataset) {
  const text = String(dataset ?? '')
  if (text.startsWith('nav:')) return `${text.slice(4)} fund values (splits)`
  return { distributions: 'Distributions', distribution: 'Distributions', split: 'Splits', access: 'Access' }[text] ?? text
}

/** The last answers, newest first per source. A source that was never asked still gets its row. */
export function answerRows(latest) {
  return ['issuer', 'webull', 'massive'].flatMap(source => {
    const rows = (latest ?? []).filter(row => row.source === source)
    if (!rows.length) return [{ key: source, source: sourceName(source), dataset: '—', status: 'No answer yet', tone: 'idle', at: '—', published: '—' }]
    return rows.map((row, index) => ({ key: source + index, source: sourceName(source), dataset: datasetText(row.dataset),
      status: [STATUS[row.status] ?? String(row.status), detailText(row.detail)].filter(Boolean).join(': '),
      tone: row.status === 'ok' ? 'ok' : row.status === 'partial' ? 'warn' : 'bad', at: timeText(row.started_at), published: timeText(row.published_at) }))
  })
}

export function massiveText(budget) {
  if (!budget) return 'Massive is asked at night only (8 PM to 6 AM ET), at most twice, and after the news.'
  return `Massive tonight: ${budget.used} of ${budget.allowed} requests used${budget.closed ? ', stopped until tomorrow night because its limit was reached' : ''}.`
}

const ENTITLEMENTS = { public_issuer_file: 'Public issuer file', user_attested: 'Declared complete in an import', webull_market_data: 'Webull market data', massive_free_two_years: 'Free plan, two years' }
/** Which source answers for which dates. Neighbouring ranges of one source are shown as they are stored. */
export const coverageRows = coverage => (coverage ?? []).map(row => ({
  key: [row.symbol, row.kind, row.source, row.start_date, row.end_date, row.verified_at].join(' '), symbol: row.symbol, kind: kindName(row.kind),
  source: sourceName(row.source), dates: rangeText(row.start_date, row.end_date), basis: ENTITLEMENTS[row.entitlement] ?? String(row.entitlement ?? '—'), at: timeText(row.verified_at) }))

// ---------------------------------------------------------------- records

const dollars = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 6 })
const ratio = new Intl.NumberFormat('en-US', { maximumFractionDigits: 6 })

export function eventRows(events) {
  return (events ?? []).map((row, index) => {
    const split = row.kind === 'split'
    return { key: index, date: row.ex_date, kind: split ? 'Split' : 'Distribution',
      amount: split ? `${ratio.format(row.split_to)}-for-${ratio.format(row.split_from)}`
        : row.currency === 'USD' ? '$' + dollars.format(row.cash) : `${dollars.format(row.cash)} ${row.currency}`,
      paid: row.pay_date ?? '—', source: sourceName(row.source), origin: String(row.origin ?? ''), seen: timeText(row.first_seen_at),
      replaced: Boolean(row.superseded_at),
      notes: [row.superseded_at && 'No longer used since ' + timeText(row.superseded_at),
        row.basis === 'unverified' && 'The source does not say whether a later split is included', row.note].filter(Boolean).join(' · ') }
  })
}

// ---------------------------------------------------------------- the import

export const emptyDraft = () => ({ csv: '', origin: '', complete: false, distribution: true, split: false, start: '', end: '', symbols: '' })

/** The dates to begin with: those on the page, as far as a file can answer for them. */
export function claimDates(start, end, today = marketToday()) {
  const yesterday = dayBefore(today)
  return { start: start || '', end: end && end < yesterday ? end : yesterday }
}

/** What still keeps the draft from being checked, or ''. The server checks everything again. */
export function draftProblem(draft, today = marketToday()) {
  if (!draft.csv) return 'Choose a CSV file.'
  if (draft.origin.trim().length < 3) return 'Say where the figures come from.'
  if (!draft.complete) return ''
  if (!draft.distribution && !draft.split) return 'Choose distributions, splits or both for the complete dates.'
  if (!draft.start || !draft.end) return 'Enter the first and the last complete date.'
  if (draft.start > draft.end) return 'The first complete date must not be after the last one.'
  return draft.end >= today ? 'The last complete date must be before today.' : ''
}

export function importBody(profileId, draft, dryRun = true) {
  return { profile_id: profileId, csv: draft.csv, origin: draft.origin.trim(), dry_run: dryRun,
    ...(draft.complete ? { coverage_start: draft.start, coverage_end: draft.end, coverage_symbols: listedSymbols(draft.symbols),
      coverage_kinds: ['distribution', 'split'].filter(kind => draft[kind]) } : {}) }
}

const COUNTS = [['added', 'new'], ['corrected', 'corrected'], ['unchanged', 'already stored']]
export const importCounts = result => COUNTS.map(([key, label]) => ({ key, label, value: result[key] ?? 0 }))
export const conflictText = row => `${row.symbol} ${row.ex_date}: ${sourceName(row.source)} has a different figure.`

/** What the checked file claims, from the body that was checked, not from the form. */
export function claimText(body, result) {
  if (!body.coverage_kinds?.length) return ''
  const kinds = body.coverage_kinds.map(kind => kindName(kind).toLowerCase()).join(' and ')
  return `Marks ${kinds} complete for ${result.symbols.join(', ')} from ${rangeText(body.coverage_start, body.coverage_end)}. Anything missing from the file counts as not paid.`
}
export const importedText = result => `Imported: ${importCounts(result).map(({ value, label }) => `${value} ${label}`).join(', ')}.`

/** The server's list of bad lines, or the one message. */
export const problemList = cause => Array.isArray(cause?.detail?.problems) && cause.detail.problems.length
  ? cause.detail.problems.map(String) : [cause?.message || 'The file could not be checked.']

/** No clear answer to a write: it may have been done all the same. */
export const unclear = cause => !(cause?.status >= 400 && cause.status < 500)

export const importRows = imports => (imports ?? []).map(row => ({ id: row.batch_id, origin: String(row.origin ?? ''), at: timeText(row.imported_at),
  active: row.status === 'ok', corrected: row.corrected ?? 0,
  text: row.status === 'withdrawn' ? `Withdrawn · ${count(row.withdrawn ?? 0, 'record')} taken back` : `${row.added ?? 0} new · ${row.corrected ?? 0} corrected` }))

/** The first lines of the file as it is, so a wrong file is noticed before anything is sent. */
export function firstLines(csv, most = 6) {
  const lines = String(csv).replace(/^\uFEFF/, '').split(/\r\n|\n|\r/)
  while (lines.length && !lines.at(-1).trim()) lines.pop()
  return { lines: lines.slice(0, most).map(line => line.slice(0, 300)), more: Math.max(0, lines.length - most) }
}
