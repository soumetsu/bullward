/** Paths, labels and formatting of the LIVE pages. The server computes every figure; this only prints it. */
import { LIVE_ACCOUNT_ID } from './environment.js'

export const PROVIDER_NAMES = Object.freeze({ schwab: 'Schwab', webull: 'Webull', manual: 'Manual' })
export const ACCOUNT_TYPES = Object.freeze({ cash: 'Cash', margin: 'Margin', ira: 'Retirement (IRA)', unknown: 'Type not stated' })

export const ACCOUNT_CLASSES = Object.freeze({ retirement: 'Retirement · stays read-only', taxable: 'Taxable' })

export const LIVE_ACCOUNTS_URL = '/api/live/accounts'
export const LIVE_BROKERS_URL = '/api/live/brokers'
export const LIVE_EXECUTION_URL = '/api/live/execution'

/** A path of one LIVE account. Anything but a LIVE id (a paper portfolio, for example) is refused here. */
export function liveAccountPath(id, ...parts) {
  if (!LIVE_ACCOUNT_ID.test(id ?? '')) throw new Error('This is not a LIVE account.')
  return [LIVE_ACCOUNTS_URL, id, ...parts.map(encodeURIComponent)].join('/')
}

export function brokerAccountPath(fingerprint, section) {
  if (!/^[0-9a-f]{64}$/.test(fingerprint ?? '')) throw new Error('This is not a linked brokerage account.')
  return `${LIVE_BROKERS_URL}/accounts/${fingerprint}/${encodeURIComponent(section)}`
}

// ---------------------------------------------------------------- figures: missing is never zero

const DECIMAL = /^-?\d+(\.\d+)?$/
const clean = value => String(value ?? '').trim()
const stated = value => DECIMAL.test(clean(value))
// The formatters get the decimal text itself: through a JavaScript number a large amount loses its cents.
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'negative' })
const signedUsd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' })
const usdPrice = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 4, signDisplay: 'negative' })

export const moneyText = (value, missing = '—') => stated(value) ? usd.format(clean(value)) : missing
export const signedMoneyText = (value, missing = '—') => stated(value) ? signedUsd.format(clean(value)) : missing
export const priceText = (value, missing = '—') => stated(value) ? usdPrice.format(clean(value)) : missing
/** Whether the text states an amount other than zero. */
export const hasAmount = value => stated(value) && /[1-9]/.test(clean(value))
export const tone = value => hasAmount(value) ? (clean(value).startsWith('-') ? 'down' : 'up') : ''

/** Works on the text: a quantity can have more digits than a JavaScript number. */
export function quantityText(value, missing = '—') {
  if (!stated(value)) return missing
  const [whole, fraction = ''] = String(value).trim().split('.')
  const rest = fraction.replace(/0+$/, '')
  return whole.replace(/\B(?=(\d{3})+$)/g, ',') + (rest ? '.' + rest : '')
}

export function totalText(total) {
  return { text: moneyText(total?.equity, 'Unavailable'), partial: total?.source === 'partial' }
}

const SOURCES = { mark: 'Stored price', cost: 'At cost', unpriced: 'No price', expired: 'Expired' }
export const sourceLabel = source => SOURCES[source] ?? 'Unknown'

const eastern = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
})
export function asOfText(value, now = new Date()) {
  const time = value ? new Date(value) : null
  if (!time || Number.isNaN(time.getTime())) return 'Time unknown'
  const part = Object.fromEntries(eastern.formatToParts(time).map(item => [item.type, item.value]))
  const year = eastern.formatToParts(now).find(item => item.type === 'year').value
  return `${part.month} ${part.day}${part.year === year ? '' : ', ' + part.year}, ${part.hour}:${part.minute} ${part.dayPeriod} ET`
}

// ---------------------------------------------------------------- connections

const WEBULL_SETUP = 'Webull needs three lines in .env: WEBULL_LIVE_READ_ENABLED=1, WEBULL_LIVE_APP_KEY=… and WEBULL_LIVE_APP_SECRET=…, with the production key of an app that has the Trading permission. Then reload this page.'
const STATES = {
  connected: ['Connected', 'good'],
  connected_empty: ['Connected · empty', 'good'],
  permission_unavailable: ['Permission unavailable', 'warn'],
  auth_expired: ['Sign-in expired', 'bad'],
  rate_limited: ['Rate limited', 'warn'],
  provider_error: ['Provider error', 'bad'],
  not_configured: ['Not configured', 'neutral'],
  unavailable: ['Unavailable', 'bad'],       // this page's own state: the workstation did not answer
}

export function connectionState(state, { message = '' } = {}) {
  if (!state) return { label: 'Checking…', tone: 'neutral', message: '' }
  const [label, tone] = STATES[state] ?? ['Unknown', 'neutral']
  return { label, tone, message }
}

export const isConnected = state => state === 'connected' || state === 'connected_empty'

/** The account's own state. The provider's state is the worst of all its accounts, so it only stands in without a row. */
export function accountState(account, providers) {
  if (account.kind !== 'broker' || account.status !== 'active') return null
  const provider = providers?.find(item => item.provider === account.provider)
  if (!provider) return { state: undefined, message: '', as_of: null }
  const row = provider.accounts?.find(item => item.fingerprint === account.fingerprint)
  if (!row) return { state: provider.state, message: provider.message ?? '', as_of: provider.as_of ?? null }
  const problems = [...new Set(Object.values(row.problems ?? {}).map(item => item.message).filter(Boolean))]
  return { state: row.state, message: problems.join(' '), as_of: row.sections?.balances?.as_of ?? provider.as_of ?? null }
}

/** One line for a login whose accounts disagree, or null when one state speaks for all of them. */
export function loginSummary(provider) {
  const rows = provider?.accounts ?? []
  const good = rows.filter(row => isConnected(row.state)).length
  const others = new Map()
  for (const row of rows) if (!isConnected(row.state)) others.set(row.state, (others.get(row.state) ?? 0) + 1)
  if (rows.length < 2 || good === rows.length || (!good && others.size === 1)) return null
  const rest = [...others].map(([state, count]) => `${count} ${connectionState(state).label.toLowerCase()}`)
  return { label: [`${good} of ${rows.length} connected`, ...rest].join(' · '), tone: 'warn' }
}

export const SCHWAB_ONCE = 'After this upgrade that is needed once, even if Schwab is signed in already.'
const SCHWAB_OWNER = 'Schwab connects only for the profile that signed in to it. Sign in to Schwab with this profile. ' + SCHWAB_ONCE

/** Why Connect cannot be pressed yet, or ''. `login` is the status of that provider's sign-in, null while it is being read. */
export function connectBlock({ provider, configured, owned }, login) {
  if (provider === 'webull') {
    if (!configured) return WEBULL_SETUP
    return !login ? 'Checking the Webull sign-in…' : login.signed_in ? '' : 'Sign in to Webull first.'
  }
  if (!configured) return 'Schwab is not configured in the backend.'
  if (!login) return 'Checking the Schwab sign-in…'
  if (!login.available) return 'The Schwab sign-in could not be checked.'
  if (!login.authorized || !['ok', 'expiring'].includes(login.state)) return 'Sign in to Schwab first.'
  return owned ? '' : SCHWAB_OWNER
}

/**
 * What a failed connect, discover, claim or refresh says, and whether the page is out of date. A 409 means that the login
 * or its owner is not what this page shows, so the accounts are read again. The request itself is never repeated.
 */
export function loginProblem(cause, { provider, step, owned } = {}) {
  const stale = cause.status === 409
  const signIn = stale && provider === 'schwab' && step === 'connect' && !owned && /sign in/i.test(cause.message)
  return { message: signIn ? `${cause.message} ${SCHWAB_ONCE}` : cause.message, reload: stale }
}

/** The accounts the owner ticked, each with its class. Anything but a clear "taxable" stays read-only. */
export function claimBody(found, picked, classes) {
  return { accounts: found.filter(item => picked[item.fingerprint] && !item.linked).map(item => ({
    fingerprint: item.fingerprint,
    account_class: item.account_type !== 'ira' && classes[item.fingerprint] === 'taxable' ? 'taxable' : 'retirement',
  })) }
}

export function accountTypeText(account) {
  if (account.kind !== 'broker') return ACCOUNT_TYPES[account.account_type] ?? ACCOUNT_TYPES.unknown
  if (account.account_class !== 'taxable') return 'Retirement'
  return ['cash', 'margin'].includes(account.account_type) ? 'Taxable · ' + ACCOUNT_TYPES[account.account_type] : 'Taxable'
}

/** Archiving cannot be undone, so an account that holds something (or may) needs its name typed. */
export const archiveNeedsName = (account, holdings) => !holdings || holdings.length > 0 || hasAmount(account.cash)

// ---------------------------------------------------------------- order locks, shown and never changed here

/** The one rule for the switch: when it is on, that comes before every other state. */
export const killOn = view => Boolean(view?.kill) && view.kill.on !== false

/**
 * Which kill switch is on, or null. `halt_all` also stops automation's own sales; `kill_new_risk` leaves its exits running.
 * A switch that is on without a mode it names is read as the stricter one.
 */
export const killMode = view => !killOn(view) ? null : view.kill.mode === 'kill_new_risk' ? 'kill_new_risk' : 'halt_all'
export const KILL_MODE_NAMES = Object.freeze({ halt_all: 'halt all', kill_new_risk: 'stop new risk' })

/** What the bar of a LIVE page says about orders. Nothing until the backend has said it. */
export function barStatus(view) {
  if (typeof view?.locked !== 'boolean') return { kill: false, text: '' }
  const stopped = killMode(view) === 'kill_new_risk' ? 'No new buys. Automated exits still run' : 'No new buys, and automation has stopped'
  return { kill: killOn(view), text: killOn(view) ? stopped : view.locked ? 'Bullward reads balances and positions only' : 'Confirmed orders use real money' }
}

/** What live automation needs the owner for, in one line, or ''. The number comes first: the end can be cut off. */
export function automationNeeds(view) {
  const alerts = view?.automation?.alerts ?? [], [first] = alerts
  return !first ? '' : [`Live automation: ${alerts.length} ${alerts.length === 1 ? 'alert' : 'alerts'}`, (first.account ? first.name + ': ' : '') + first.text].join(' · ')
}

export function executionSummary(view) {
  if (typeof view?.locked !== 'boolean') return { label: 'Lock state unavailable', tone: 'warn', rows: [] }
  const rows = (view.locks ?? []).map(lock => ({ name: lock.name, open: lock.open === true, detail: lock.detail ?? '' }))
  if (killOn(view)) return { label: 'Kill switch on', tone: 'bad', rows: [...rows, { name: 'Kill switch on', open: false, detail: view.kill.reason ?? '' }] }
  if (view.kill) rows.push({ name: 'Kill switch released', open: true, detail: '' })
  return { label: view.locked ? 'Orders locked' : 'Order locks open', tone: view.locked ? '' : 'warn', rows }
}

export function splitOrders(rows) {
  const all = Array.isArray(rows) ? rows : []
  return { open: all.filter(row => row.outcome === 'working'), recent: all.filter(row => row.outcome !== 'working') }
}

export function pickAccount(accounts, saved) {
  return (accounts.find(item => item.id === saved) ?? accounts.find(item => item.status === 'active'))?.id ?? null
}

// ---------------------------------------------------------------- typed input, sent to the server as text

export function amountError(text, { decimals, positive = false, optional = false } = {}) {
  const value = String(text ?? '').trim()
  if (!value) return optional ? '' : 'Enter an amount.'
  if (!/^\d+(\.\d+)?$/.test(value)) return 'Enter a plain number, for example 1250.50.'
  if ((value.split('.')[1] ?? '').length > decimals) return `Use at most ${decimals} decimals.`
  if (positive && !/[1-9]/.test(value)) return 'Enter an amount above zero.'
  return ''
}

/** The OCC symbol of a contract, or null while the entry is incomplete. Strikes have at most three decimals. */
export function occSymbol({ underlying = '', expiry = '', type = '', strike = '' }) {
  const root = underlying.trim().toUpperCase()
  const date = /^20(\d\d)-(\d\d)-(\d\d)$/.exec(expiry)
  const price = /^(\d{1,5})(?:\.(\d{1,3}))?$/.exec(String(strike).trim())
  if (!/^[A-Z][A-Z.]{0,5}$/.test(root) || !date || !price || !['C', 'P'].includes(type)) return null
  const thousandths = price[1].padStart(5, '0') + (price[2] ?? '').padEnd(3, '0')
  return /[1-9]/.test(thousandths) ? root + date[1] + date[2] + date[3] + type + thousandths : null
}
