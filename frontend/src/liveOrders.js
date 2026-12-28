/**
 * LIVE orders: what a ticket may ask for, how long a consent lasts and what the backend's answers mean (Prompt 87 E-ui).
 * The server decides everything that counts: prices, fees, checks, what is free to sell, locks and times. This only stops
 * a ticket that could never pass, and words the answers. With execution locked, "locked" is the normal answer.
 */
import { contractParts } from './contractLabel.js'
import { amountError, moneyText, quantityText } from './liveAccounts.js'

const CONTRACT = /^[A-Z]{1,6}\d{6}[CP]\d{8}$/
const words = text => String(text ?? '').toUpperCase().trim().split(/\s+/).join(' ')

export function orderPath(intent, action) {
  if (!/^[0-9a-f]{32}$/.test(intent ?? '')) throw new Error('This is not a LIVE order.')
  return `/api/live/orders/${intent}/${encodeURIComponent(action)}`
}

// ---------------------------------------------------------------- the ticket

/** A ticket lives on screen only, under this key. Another environment, account or ticker starts an empty one. */
export const ticketKey = (env, account, symbol) => `${env}:${account}:${words(symbol)}`

export const newTicket = (symbol = '') => ({ symbol: words(symbol), side: 'buy', kind: 'stock', contract: '', quantity: '', type: 'limit', limit: '', stop: '', tif: 'day' })

/** Why market orders are closed, or ''. `session` is the backend's market session. */
export function sessionReason(session) {
  if (session === 'RTH') return ''
  return 'Market orders are available during regular hours only. ' + (session ? 'It is outside regular hours now.' : 'The market hours are not known right now.')
}

const TYPES = [['limit', 'Limit'], ['market', 'Market'], ['stop', 'Stop'], ['stop_limit', 'Stop limit']]
export function orderTypes(side, session) {
  return TYPES.filter(([id]) => side === 'sell' || !id.startsWith('stop'))
    .map(([id, label]) => ({ id, label, disabled: id === 'market' && session !== 'RTH' }))
}

/** Only a sale that rests can be good till cancelled: a buy and a market order are for the day. */
export const gtcAllowed = (side, type) => side === 'sell' && ['limit', 'stop', 'stop_limit'].includes(type)
export const TIF_NAMES = Object.freeze({ day: 'Day', gtc: 'GTC' })

/** The price fields of an order, checked, for `body`. Returns why it cannot be sent, or ''. */
function addPrices(body, type, values, option) {
  for (const [name, wanted] of [['limit', type === 'limit' || type === 'stop_limit'], ['stop', type.startsWith('stop')]]) {
    if (!wanted) continue
    const price = String(values[name] ?? '').trim()
    if (!price) return `Enter a ${name} price.`
    const problem = amountError(price, { decimals: option || Number(price) >= 1 ? 2 : 4, positive: true })
    if (problem) return `${name === 'limit' ? 'Limit' : 'Stop'} price: ${problem}`
    body[name + '_price'] = price
  }
  return type === 'stop_limit' && Number(body.limit_price) > Number(body.stop_price) ? 'The limit price of a protective stop must not be above its stop price.' : ''
}

const wholeUnits = text => text == null ? null : Number(String(text).split('.')[0]) || 0

/**
 * What the last read says about selling a holding, in whole units: `held` and `free`, each null when Schwab does not state
 * enough to know it. Null for the whole answer while the positions are not known. `free` is as old as that read.
 */
export function holdingOf(positions, instrument) {
  if (!Array.isArray(positions)) return null
  const row = positions.find(item => item.instrument === instrument)
  return row ? { held: wholeUnits(row.quantity), free: wholeUnits(row.free_to_sell) } : { held: 0, free: 0 }
}
/** "100 held, 40 free to sell". An unknown part is named, never shown as zero or as the full holding. */
export function holdingText(row) {
  const { held, free } = holdingOf([row], row.instrument)
  return `${held === null ? 'quantity not stated' : quantityText(row.quantity) + ' held'}, ${free === null ? 'free to sell not known' : quantityText(String(free)) + ' free to sell'}`
}

/** The positions of an orders view, or null when the broker did not state them all: that is not an empty account. */
export const statedPositions = view => view?.positions_read === true ? view.positions : null

/**
 * The orders view after another read. `next` is its answer, or null when none came. A read that failed keeps the last known
 * orders and positions on screen: `old` and `positions_old` say since when they are not current.
 */
export function keepOrders(last, next) {
  if (!last) return next
  const view = { ...(next ?? { ...last, read: false, positions_read: false, message: '' }) }
  if (!view.read && (last.read || last.old)) Object.assign(view, { open: last.open, recent: last.recent, complete: last.complete, old: last.old ?? last.as_of })
  if (!view.positions_read && last.positions_read) Object.assign(view, { positions: last.positions, positions_read: true, positions_old: last.positions_old ?? last.as_of })
  return view
}

const tickerOf = instrument => contractParts(instrument)?.symbol ?? instrument
export const holdingsFor = (positions, symbol) => (positions ?? []).filter(row => tickerOf(row.instrument) === words(symbol))

/** For a sale whose free quantity is not known: it may be reviewed, and the backend decides. */
export function saleNote(draft, positions) {
  if (draft.side !== 'sell') return ''
  const holding = holdingOf(positions, draft.kind === 'option' ? draft.contract : draft.symbol)
  return holding && holding.free === null ? 'It is not known how much of this holding is free to sell. The review asks the broker again and decides.' : ''
}

/** The chain route's one strike of a held contract: the ticket shows its quote before the review. */
export function heldQuotePath(contract) {
  const { symbol, expiry, strike } = contractParts(contract)
  return '/api/options?' + new URLSearchParams({ symbol, expiry: new Date(expiry).toISOString().slice(0, 10), count: '1', center: String(strike) })
}

export function ticketBody(draft, { session, positions }) {
  const refuse = error => ({ error, body: null })
  const option = draft.kind === 'option', selling = draft.side === 'sell'
  if (!selling && draft.side !== 'buy') return refuse('Choose buy or sell.')
  if (/[.-]/.test(draft.symbol)) return refuse('Tickers with a dot or a dash are not available for live orders yet.')
  if (!/^[A-Z][A-Z0-9]{0,9}$/.test(draft.symbol)) return refuse('Enter a stock ticker.')
  if (option && (!CONTRACT.test(draft.contract) || tickerOf(draft.contract) !== draft.symbol)) return refuse(`Choose an ${draft.symbol} contract.`)
  const instrument = option ? draft.contract : draft.symbol, unit = option ? 'contracts' : 'shares'
  const holding = holdingOf(positions, instrument), units = count => `${count.toLocaleString('en-US')} ${count === 1 ? unit.slice(0, -1) : unit}`
  if (selling && !holding) return refuse('The positions of this account are not known, so nothing can be sold here. Refresh the orders, or sell at the broker.')
  if (selling && holding.held === 0) return refuse(`This account holds no ${option ? 'such contract' : instrument} to sell.`)
  const quantity = String(draft.quantity ?? '').trim()
  if (!/^\d{1,7}$/.test(quantity) || Number(quantity) < 1 || Number(quantity) > 1_000_000) return refuse(`Enter a whole number of ${unit}.`)
  if (selling && holding.held !== null && Number(quantity) > holding.held) return refuse(`This account holds ${units(holding.held)}. Selling more is not available.`)
  if (selling && holding.free !== null && Number(quantity) > holding.free) {
    return refuse(`${holding.free ? `Only ${units(holding.free)}` : 'None'} of this holding ${holding.free === 1 || !holding.free ? 'is' : 'are'} free to sell. Open sell orders, an unsettled order or a sale just now claim the rest. Refresh the orders if that has changed.`)
  }
  const type = orderTypes(draft.side, session).find(item => item.id === draft.type)
  if (!type) return refuse('Choose an order type.')
  if (type.disabled) return refuse(sessionReason(session))
  const body = { side: draft.side, instrument, quantity: Number(quantity), order_type: draft.type,
    time_in_force: draft.tif === 'gtc' && gtcAllowed(draft.side, draft.type) ? 'gtc' : 'day' }
  const problem = addPrices(body, draft.type, draft, option)
  return problem ? refuse(problem) : { error: '', body }
}

/** What to do when the backend cannot prove that enough of a holding is free to sell. Its check names the reason. */
export const exitAdvice = (side, gates) => side === 'sell' && gates?.some(gate => gate.code === 'held' && !gate.ok)
  ? 'Bullward sells only what is certain to be free. If you need to get out now, sell at the broker.' : ''

// ---------------------------------------------------------------- review and consent

export const typedMatches = (typed, wanted) => !wanted || words(typed) === words(wanted)
export function typedRule(execution) {
  const { value, equity_pct: pct } = execution?.typed_above ?? {}
  return value && pct ? `Orders above ${moneyText(value)} or ${pct}% of the account’s equity need typed words.` : ''
}

/** Whole seconds left. Counted from the arrival of the review, because this clock and the server's may differ. */
export function consentLeft(receivedAt, seconds, now) {
  return Number.isFinite(seconds) ? Math.max(0, Math.ceil(seconds - (now - receivedAt) / 1000)) : 0
}
export const countdownText = seconds => Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0')

const LOCKS = {
  code: 'Live trading is switched off in Bullward’s code. Only a code change that the owner approves turns it on.',
  setting: 'Live trading is not enabled in the backend settings (BULLWARD_LIVE_EXECUTION in the .env file).',
}
/** The locks that are closed until live trading is released. While one is, a refusal is no fault. */
const SWITCHES = ['code', 'setting', 'automation_code', 'automation_setting']
/** The closed locks in plain words. */
export const closedLocks = locks => (locks ?? []).filter(lock => lock.open !== true).map(lock => LOCKS[lock.id] ?? lock.detail ?? lock.name)

/**
 * What a failed request to an order route means: `locked` (the normal answer while execution is locked), `refused` with
 * the backend's reason, or `lost` when no answer came. After a lost one nobody knows yet whether the order was sent.
 */
export function orderAnswer(cause) {
  const detail = typeof cause.detail === 'object' && cause.detail && !Array.isArray(cause.detail) ? cause.detail : {}
  if (cause.status === 423) return { kind: 'locked', message: detail.message ?? cause.message, locks: closedLocks(detail.locks), normal: (detail.locks ?? []).some(lock => lock.open !== true && SWITCHES.includes(lock.id)) }
  // The message names the failed checks already. A check that it leaves out is listed.
  if (cause.status >= 400 && cause.status < 500) {
    return { kind: 'refused', message: cause.message, gates: detail.gates ?? [],
      reasons: (detail.gates ?? []).filter(gate => !gate.ok && !cause.message.includes(gate.message)).map(gate => gate.message) }
  }
  return { kind: 'lost', message: cause.message }
}

/** The question of a request that needs live automation's position taken over first, or null. Repeat it with the typed words as `hand_over`. */
export const handOverAsked = cause => cause.status === 409 && cause.detail?.hand_over && cause.detail.confirm_text ? cause.detail : null

export const takenOver = symbol => `${symbol} ${symbol.includes(' and ') ? 'are' : 'is'} yours now. Nothing was sold.`
/** What became of automation's position after a request that carried the typed words, whatever came of the rest of it, or ''. */
export function handOverNote(words, result, cause) {
  const symbol = (result ?? cause.detail)?.handed_over?.symbol
  if (symbol) return takenOver(symbol)
  return words && cause && orderAnswer(cause).kind === 'lost' ? 'The position may be yours now. Look at Live Automation before you repeat this.' : ''
}

/** An order that was sent, or that may have been: its answer stays on the ticket until the owner starts a new order. */
export const keepsAnswer = answer => answer?.kind === 'lost' || (answer?.kind === 'order' && !['void', 'rejected'].includes(answer.order.state))

const STATES = {
  prepared: ['Not confirmed', ''],
  void: ['Not sent', ''],
  dispatching: ['Being sent', 'warn', 'What became of it is not recorded yet. Do not send it again: refresh the orders to see its outcome.'],
  accepted: ['Accepted by the broker', 'good'],
  rejected: ['Rejected', 'bad'],
  unknown: ['Unknown', 'warn', 'It is not known whether the broker has this order. Do not send it again: resolve it first.'],
  working: ['Working', 'good'],
  partial: ['Partly filled', 'warn'],
  filled: ['Filled', 'good'],
  cancelled: ['Cancelled', ''],
  expired: ['Expired', ''],
}
export function orderState(state) {
  const [label, tone, note = ''] = STATES[state] ?? [`Other (${state})`, 'warn']
  return { label, tone, note }
}

// ---------------------------------------------------------------- open orders

export const roleText = row => row.protective ? 'Protects' : { entry: 'Opens', exit: 'Closes' }[row.role] ?? 'Unclear'

/** Which open orders a cancel request takes and which it leaves, by the role the backend gave them. */
export function cancelPlan(open, scope) {
  const taken = row => scope === 'all' || row.role === 'entry'
  const goes = open.filter(taken)
  return { goes, stays: open.filter(row => !taken(row)), protective: goes.filter(row => row.protective) }
}

/** Why this account cannot cancel from here, or ''. The backend says whether it can; without its word nothing is ruled out. */
export function cancelBlock(account, execution) {
  if (account?.can_cancel !== false) return ''
  return execution?.locked ? 'Cancelling is refused while live execution is locked. Cancel at the broker.'
    : 'This account cannot cancel from here. Cancel at the broker.'
}

/** What became of one order that a cancel, a kill or a liquidation wanted gone. Only the broker's own list ends an order. */
export function cancelOutcome(row) {
  if (row.ended) return 'ended at the broker'
  if (['not_sent', 'unsent', 'refused'].includes(row.request)) return 'not cancelled'
  return row.broker_status ? 'still open' : 'not confirmed'
}
const KILL_TITLES = {
  halt_all: 'The kill switch is on. No new buy order can be sent, and automation has stopped.',
  kill_new_risk: 'The kill switch is on: stop new risk. No new buy order can be sent. Broker stops stay, and automated exits still run.',
}
/** What a pulled kill switch did, for all accounts first and then for each one. `unsure`: some of its orders may still be open. */
export function killAnswers(result, accounts, mode = result.status?.kill?.mode) {
  const lines = result.accounts.length ? result.notes : [...result.notes, 'No activated account had orders to cancel.']
  return [{ kind: 'done', title: KILL_TITLES[mode] ?? KILL_TITLES.halt_all, lines }, ...result.accounts.map(item => {
    const name = accounts.find(row => row.account === item.account)?.name ?? 'Account'
    if (!item.problem) return { kind: 'done', title: name, unsure: !item.read || !item.complete || item.cancelled.some(row => !row.ended) || item.open.some(row => row.role !== 'exit'), ...item }
    return { kind: 'done', unsure: true, title: `${name}: ${item.problem.message ?? item.problem}`, lines: closedLocks(item.problem.locks) }
  })]
}
/** A kill that was refused, or that has no answer (`cause` null: not yet). Unlike an order it should be repeated. `on`: what the status says. */
export function killFailure(cause, on = false) {
  if (cause?.status >= 400 && cause.status < 500) {
    const why = cause.status === 401 ? ' because your sign-in ended. Sign in, then pull it.' : '. ' + cause.message
    return { kind: 'refused', message: `The kill switch was not pulled${on ? ' again' : ''}${why}`, reasons: [] }
  }
  const known = on ? 'The kill switch is on, but whether the open buy orders were cancelled is not known.' : 'The kill switch may or may not be on.'
  return { kind: 'lost', title: cause ? 'No answer arrived.' : 'No answer yet.', advice: known + ' Pull it again: repeating it is safe.', message: cause?.message }
}
/** Those that may still be open come first. */
export const cancelRows = rows => [...(rows ?? [])].sort((a, b) => Number(a.ended) - Number(b.ended))

/**
 * An account that waits for its own re-arm, or null. Releasing the kill switch does not re-arm it, and it cannot be
 * re-armed before the switch is released and the account is active: `wait` then says what comes first.
 */
export function accountRearm(account, kill) {
  if (!account?.orders_available || !account.rearm_needed || !(account.active || kill.on)) return null
  const first = [kill.on && 'release the kill switch', !account.active && 'activate the account'].filter(Boolean).join(' and ')
  return { wait: first ? first[0].toUpperCase() + first.slice(1) + ' first.' : '' }
}

/** The broker's orders that an unknown one can be: the backend's candidates, else the same order without its time. */
export function matchable(unknown, view) {
  if (unknown.candidates?.length) return unknown.candidates
  return [...view.open, ...view.recent].filter(row => !row.intent && row.symbol === unknown.instrument
    && Number(row.quantity) === unknown.quantity && String(row.side).toUpperCase().startsWith(unknown.side.toUpperCase()))
}

export const describeOrder = row => [row.side, row.quantity == null ? '' : quantityText(String(row.quantity))].filter(Boolean).join(' ').toUpperCase().replaceAll('_', ' ')

// ---------------------------------------------------------------- limits

/** The saved limits, or the backend's suggestions. Suggestions apply to nothing until the owner saves them. */
export function emptyLimits(account, suggested) {
  return { saved: Boolean(account.limits), values: { ...(account.limits ?? suggested) } }
}

const LIMIT_FIELDS = [['max_order_notional', 'Largest order', 10_000_000], ['max_market_notional', 'Largest market order', 10_000_000],
  ['max_position_pct', 'Largest position', 100], ['daily_loss_pct', 'Daily loss limit', 100]]
export function limitsBody(values) {
  const body = {}
  for (const [name, label, most] of LIMIT_FIELDS) {
    const value = String(values[name] ?? '').trim()
    const problem = amountError(value, { decimals: 2, positive: true }) || (Number(value) > most ? `Use at most ${most.toLocaleString('en-US')}.` : '')
    if (problem) return { error: `${label}: ${problem}`, body: null }
    body[name] = value
  }
  const orders = String(values.max_open_orders ?? '').trim()
  if (!/^\d{1,3}$/.test(orders) || Number(orders) < 1 || Number(orders) > 100) return { error: 'Open orders: Use a whole number from 1 to 100.', body: null }
  if (Number(body.max_market_notional) > Number(body.max_order_notional)) {
    return { error: 'The limit for market orders must not be above the limit per order.', body: null }
  }
  return { error: '', body: { ...body, max_open_orders: Number(orders), options_allowed: values.options_allowed === true } }
}

// ---------------------------------------------------------------- contracts that expire today

export const EXPIRY_READ_MS = 5 * 60_000
const eastern = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' })
export const easternTime = value => Number.isNaN(Date.parse(value)) ? '—' : eastern.format(new Date(value)) + ' ET'

/** The reminders that are due. The backend states both times, so early closes need no calendar here. */
export function expiryAlerts(rows, now, dismissed = []) {
  return rows.filter(row => now >= Date.parse(row.alert_at)).map(row => {
    const late = now >= Date.parse(row.close_before)
    return { ...row, late, time: easternTime(row.close_before), key: [row.account, row.instrument, row.close_before, late].join('|') }
  }).filter(row => !dismissed.includes(row.key))
}

// ---------------------------------------------------------------- changing an open order

/** A broker's open order that this page can change: a single order at Schwab that it names. */
export const canModify = (row, account) => Boolean(row.ref) && account?.provider === 'schwab' && !row.legs?.length

const buys = row => String(row.side ?? '').toUpperCase().startsWith('BUY')
const lower = value => String(value ?? '').toLowerCase()

/** The fields a change starts from. The quantity is what has not filled: the filled part cannot be changed. */
export function modifyDraft(row) {
  const type = lower(row.order_type)
  return { quantity: String(row.remaining ?? row.quantity ?? '').replace(/\.0+$/, ''), type: TYPES.some(([id]) => id === type) ? type : 'limit',
    limit: row.limit_price ?? '', stop: row.stop_price ?? '', tif: ['GOOD_TILL_CANCEL', 'GTC'].includes(String(row.duration ?? '').toUpperCase()) ? 'gtc' : 'day' }
}

/** Without a session this page does not know the market hours, so the backend's check alone decides a market order. */
export const modifyTypes = (row, session) => orderTypes(buys(row) ? 'buy' : 'sell', session ?? 'RTH')
export const modifyGtc = (row, type) => gtcAllowed(buys(row) ? 'buy' : 'sell', type)

export function modifyBody(row, draft, { session } = {}) {
  const refuse = error => ({ error, body: null })
  const quantity = String(draft.quantity ?? '').trim()
  if (!/^\d{1,7}$/.test(quantity) || Number(quantity) < 1 || Number(quantity) > 1_000_000) return refuse('Enter a whole number above zero.')
  const type = modifyTypes(row, session).find(item => item.id === draft.type)
  if (!type) return refuse('Choose an order type.')
  if (type.disabled) return refuse(sessionReason(session))
  const body = { quantity: Number(quantity), order_type: draft.type, time_in_force: draft.tif === 'gtc' && modifyGtc(row, draft.type) ? 'gtc' : 'day' }
  const problem = addPrices(body, draft.type, draft, CONTRACT.test(String(row.symbol ?? '').replaceAll(' ', '')))
  return problem ? refuse(problem) : { error: '', body }
}

/** A manual market buy is not sent as a market order. */
export const MARKET_BUY_NOTE = 'A market buy is sent as a capped marketable limit order: it pays at most the cap, and may fill partly or not at all if the price moves above it.'
