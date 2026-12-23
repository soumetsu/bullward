/** Words, rules and diff rows of a CSV import (backend/imports.py contract). The server computes every figure. */
import { hasAmount, moneyText, quantityText, signedMoneyText } from './liveAccounts.js'

const HOLDINGS_HELP = ['Changes the listed stocks, adds new ones and keeps the rest.',
  'Adds stocks you do not hold yet and changes nothing else.',
  'Makes your stocks match the file and removes the ones it does not list.']
const HELP = {
  holdings: HOLDINGS_HELP,
  portfolio: HOLDINGS_HELP,
  watchlist: ['Changes the listed tickers, adds new ones and keeps the rest.',
    'Adds tickers that are not in the list yet and changes nothing else.',
    'Makes the list match the file and removes the tickers it does not name.'],
}
const MODES = [['update', 'Update'], ['append', 'Add new only'], ['replace', 'Replace']]
export const GROUPS = Object.freeze([['added', 'Add'], ['modified', 'Change'], ['removed', 'Remove'], ['rejected', 'Skipped'], ['unchanged', 'No change']])

export function importModes(kind) {
  if (!Object.hasOwn(HELP, kind)) throw new Error('Unknown import kind.')
  return MODES.map(([id, label], index) => ({ id, label, help: HELP[kind][index] }))
}

export function importCopy(kind, name) {
  if (kind === 'watchlist') return {
    intro: 'Only this list changes. The preview changes nothing.', file: 'Watchlist CSV',
    hint: 'The file needs a Symbol column.', confirm: `Type “${name}” to replace its tickers`,
  }
  const copy = {
    intro: 'Stocks only. Cash and option contracts stay as they are. The preview changes nothing.', file: 'Holdings CSV',
    hint: '', confirm: `Type “${name}” to replace its stocks`,
  }
  return kind === 'portfolio' ? {
    ...copy, intro: copy.intro + ' An import is recorded as money moved in or out, not as a gain or loss.',
    hint: 'The file needs Symbol, Quantity, Price (or Value $), and Cost basis (or Gain/Loss $).',
  } : copy
}

/** Replace needs the exact name, as the server does. */
export const canApply = (preview, mode, typed, name) => !!preview?.can_apply && (mode !== 'replace' || typed === name)

/** A 409 means the server no longer accepts this preview: the file has to be previewed again. */
export const afterFailure = cause => ({ sessionLost: cause.status === 401, dropPreview: cause.status === 409, message: cause.message })

/** No clear answer to Apply: it may have been applied, and its preview can be used once only. */
export function afterApplyFailure(cause) {
  if (cause.status >= 400 && cause.status < 500) return { ...afterFailure(cause), lost: false }
  return { sessionLost: false, dropPreview: true, lost: true, message: `No answer arrived, so the import may have been applied. Look at the list before you import again. (${cause.message})` }
}

export const diffRows = rows => GROUPS.flatMap(([key, label]) => rows[key].map(row => ({ ...row, key, label })))

// ---------------------------------------------------------------- the table

const day = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric' })
function sourceText(row) {
  if (!['added', 'modified', 'removed'].includes(row.key) || !row.price_source) return ''
  if (row.before && row.after && String(row.before.shares) === String(row.after.shares)) return 'Only the cost changes'
  const [, date] = /^stale mark (\d{4}-\d{2}-\d{2})$/.exec(row.price_source) ?? []
  if (date) return 'At the market price of ' + day.format(new Date(date + 'T00:00:00Z'))
  return { 'session mark': 'At the latest market price', 'file price': 'At the price in the file', import: 'At its price when imported', basis: 'At cost' }[row.price_source] ?? ''
}

const note = (row, ...parts) => [row.row ? 'Row ' + row.row : '', row.reason, ...parts].filter(Boolean).join(' · ')
// A skipped or unchanged row keeps what is there now.
const kept = row => row.key === 'rejected' || row.key === 'unchanged'
const change = (before, after) => before === after ? before : `${before} → ${after}`
const sharesChange = none => row => kept(row) ? quantityText(row.before?.shares)
  : change(quantityText(row.before?.shares, none), quantityText(row.after?.shares, none))
const costChange = row => kept(row) ? moneyText(row.before?.basis) : change(moneyText(row.before?.basis), moneyText(row.after?.basis))

const FIGURES = [['shares', 'shares'], ['price', 'price'], ['value', 'value'], ['basis', 'cost'], ['gain', 'gain']]
// Saved figures are decimal text: 10 and 10.0 are the same figure.
const plain = value => value == null ? null : String(value).replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
function figuresText(row) {
  if (row.key !== 'modified') return ''
  const names = FIGURES.filter(([key]) => plain(row.before?.[key]) !== plain(row.after?.[key])).map(([, label]) => label)
  return names.length ? 'Updates the saved ' + names.join(', ').replace(/, ([^,]*)$/, ' and $1') : ''
}

const TABLES = {
  holdings: [
    ['Shares now', row => quantityText(row.before?.shares)],
    ['Shares after', row => row.key === 'removed' ? '0' : quantityText(row.key === 'rejected' ? row.before?.shares : row.after?.shares)],
    ['Cost now', row => moneyText(row.before?.basis)],
    ['Cost after', row => row.key === 'removed' ? '—' : moneyText(row.key === 'rejected' ? row.before?.basis : row.after?.basis)],
    ['Note', row => note(row)],
  ],
  portfolio: [
    ['Shares', sharesChange('0')],
    ['Cost', costChange],
    ['Money in or out', row => kept(row) ? '—' : hasAmount(row.flow) ? signedMoneyText(row.flow) : 'None'],
  ],
  watchlist: [
    ['Shares', sharesChange('—')],
    ['Note', row => note(row, figuresText(row))],
  ],
}

/** Column names, and per row its group and the printed cells. The portfolio panel is narrow, so its rows carry the
 *  action (`label`, under the ticker) and the note (a line of its own) outside the columns. */
export function diffTable(kind, groups) {
  const rows = diffRows(groups)
  const narrow = kind === 'portfolio'
  const shares = kind !== 'watchlist' || rows.some(row => row.before?.shares != null || row.after?.shares != null)
  const columns = [[kind === 'watchlist' ? 'Ticker' : 'Stock', row => row.symbol || '—'], ...(narrow ? [] : [['Action', row => row.label]]),
    ...TABLES[kind].filter(([name]) => shares || name !== 'Shares')]
  return { columns: columns.map(([name]) => name), rows: rows.map(row => ({ key: row.key, cells: columns.map(([, cell]) => cell(row)),
    label: narrow ? row.label : '', note: narrow ? note(row, sourceText(row)) : '' })) }
}

// ---------------------------------------------------------------- totals

export function movedText(value, done = false) {
  if (!hasAmount(value)) return done ? 'No money moved' : 'No money moves'
  const out = String(value).trim().startsWith('-')
  return `${moneyText(String(value).trim().replace(/^-/, ''))} ${done ? 'moved' : 'moves'} ${out ? 'out' : 'in'}`
}

export function totalsText(kind, totals) {
  if (kind === 'portfolio') return `Stock value ${moneyText(totals.value_before)} → ${moneyText(totals.value_after)} · ${movedText(totals.net_flow)}`
  return kind === 'watchlist' ? `Tickers ${totals.symbols_before} → ${totals.symbols_after}` : ''
}

export function appliedText(kind, totals) {
  const counts = [['added', 'added'], ['modified', 'changed'], ['removed', 'removed'], ['rejected', 'skipped']]
    .filter(([key]) => totals[key]).map(([key, label]) => `${totals[key]} ${label}`)
  return `Import applied: ${counts.join(', ')}.` + (kind === 'portfolio' ? ` ${movedText(totals.net_flow, true)}.` : '')
}
