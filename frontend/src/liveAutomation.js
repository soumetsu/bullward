/**
 * LIVE automation: paths, what a setup may ask for, and what the backend's answers mean (Prompt 87 F-ui). The backend decides
 * everything that counts: evidence, locks, sizes and orders. It shares nothing with the paper automation pages.
 */
import { asOfText, moneyText, priceText, quantityText, signedMoneyText } from './liveAccounts.js'
import { easternTime, orderAnswer, takenOver, typedMatches } from './liveOrders.js'

export const LIVE_AUTOMATION_URL = '/api/live/automation'
/** A request without an answer for this long gives its button back, and says so. */
export const ANSWER_MS = 10_000
export const NOT_KNOWN = 'Not known'
const START_INTERVAL = '15m'

function path(kind, prefix, id, action) {
  if (!new RegExp(`^${prefix}_[0-9a-f]{32}$`).test(id ?? '')) throw new Error('This is not a live automation ' + kind + '.')
  return `${LIVE_AUTOMATION_URL}/${kind}s/${id}${action ? '/' + encodeURIComponent(action) : ''}`
}
export const runPath = (id, action) => path('run', 'la', id, action)
export const lotPath = (id, action) => path('lot', 'll', id, action)

// ---------------------------------------------------------------- the page

/** The accounts of the page. A run whose account is no longer connected keeps its place, or nobody could stop it. */
export function pageAccounts(view) {
  const lost = view.runs.filter((run, index, all) => !view.accounts.some(row => row.id === run.account) && all.findIndex(other => other.account === run.account) === index)
  return [...view.accounts, ...lost.map(run => ({ id: run.account, name: run.name, mask: run.mask, supported: false, reason: run.problem, run: run.state === 'stopped' ? null : run.id, limits: run.limits }))]
}
export function pickAutomationAccount(accounts, saved) {
  return (accounts.find(row => row.id === saved) ?? accounts.find(row => row.run) ?? accounts.find(row => row.supported) ?? accounts[0])?.id ?? null
}
const inDanger = run => pageAlerts(run).some(alert => alert.level === 'danger')
/** A stopped run stays while its position is not finished, so an account can have it beside a new one. A run in danger comes first. */
export const runsOf = (view, account) => view.runs.filter(run => run.account === account)
  .sort((a, b) => Number(inDanger(b)) - Number(inDanger(a)) || Number(a.state === 'stopped') - Number(b.state === 'stopped'))

/** The page after the answer of one run. A stopped one stays while a position of it needs the owner. */
export function withRun(view, run) {
  const gone = run.state === 'stopped' && !run.lot && !run.left_behind?.length, known = view.runs.some(row => row.id === run.id)
  return { ...view, runs: gone ? view.runs.filter(row => row.id !== run.id) : known ? view.runs.map(row => row.id === run.id ? run : row) : [...view.runs, run],
    accounts: view.accounts.map(row => row.id !== run.account ? row : run.state !== 'stopped' ? { ...row, run: run.id } : row.run === run.id ? { ...row, run: null } : row) }
}

const LEVELS = ['danger', 'warning', 'info']
const rank = alert => { const at = LEVELS.indexOf(alert.level); return at < 0 ? 0 : at }          // an unknown level is never hidden below
/**
 * The worst first. An engine that does not run is worth a warning as soon as a run needs it; with a position the backend says so itself.
 * `left`: the position that automation gave up on, whose typed words end this alert. One without its own alert gets one.
 */
export function pageAlerts(run, engine) {
  const left = [...run.left_behind ?? []]
  const own = run.alerts.map(alert => { const at = left.findIndex(row => row.text === alert.text); return at < 0 ? alert : { ...alert, left: left.splice(at, 1)[0] } })
  own.push(...left.map(row => ({ level: 'danger', text: row.text, action: null, left: row })))
  if (run.problem) own.unshift({ level: 'danger', text: run.problem, action: 'Look at the connection on the Accounts page.' })
  if (engine?.running === false && !run.lot && run.state === 'running') own.push({ level: 'warning', text: 'Nothing is decided right now. ' + (engine.text ?? ''), action: null })
  return own.sort((a, b) => rank(a) - rank(b))
}

/**
 * What automation can still do, for the runs on screen. While it can still sell a position, no word on the page may say off, nothing
 * or observing, so every such word comes from here, and only `can_sell` of the backend lets one say that it sells. `managed`: the
 * tickers of those positions.
 */
export function standing(runs) {
  const holding = runs.filter(run => run.lot && !['lost_track', 'closed', 'handed_over'].includes(run.lot.state))
  const names = rows => [...new Set(rows.map(run => run.lot.symbol))].join(' and '), managed = names(holding)
  const sells = names(holding.filter(run => run.can_sell === true)), stuck = names(holding.filter(run => run.can_sell !== true))
  const still = [sells && `still manages ${sells} and can still sell ${itOf(sells)}`, stuck && `still manages ${stuck} but cannot sell ${itOf(stuck)} now`].filter(Boolean).join('. It ') + '.'
  const buys = `Stops new buys only. Automation ${still}`, out = stuck ? 'To sell it yourself, take the position over.' : 'To stop that, take the position over.'
  return managed ? { managed, buys,
    intro: `Real accounts. A run sends no buy orders until you arm it. ${stuck ? `Automation ${still}` : `A position it bought is still sold by its rules: automation manages ${managed}.`}`,
    off: 'Stop all new buys', offDone: `No new buys. Automation ${still} ${out}`,
    stopDone: `The run is stopped: no new buys. Automation ${still}`, idle: `No new run is set up. The stopped run ${still}`, observes: `It sends no buy orders until you arm it. Automation ${still}` }
    : { managed, buys: null,
      intro: 'Real accounts. A run observes and sends no orders until you arm it.',
      off: 'All live automation off', offDone: 'All live automation is off: every run is paused. Switching off sold and cancelled nothing.',
      stopDone: 'The run is stopped. Stopping sold nothing.', idle: (runs.length ? 'No new run is set up.' : 'Not set up.') + ' Decides nothing and sends no orders.', observes: 'The run goes on observing.' }
}
const itOf = names => names.includes(' and ') ? 'them' : 'it'
/** The sentence of a run. The backend names the ordered shares, which is wrong once every bought one is sold. */
export function runSentence(run) {
  const { lot } = run
  return !lot || !soldOut(lot) ? run.sentence : `${run.armed ? '' : 'No new buys. '}Holds no ${lot.symbol} now.${lot.can_still_fill ? ' ' + canStillFill(lot) : ''}`
}
export function modeChip(run) {
  if (run.armed) return { label: 'Armed until ' + easternTime(run.armed_until), tone: 'warn' }
  const { managed } = standing([run])
  if (managed) return { label: `No new buys · still manages ${managed}`, tone: 'warn' }
  return { running: { label: 'Observing', tone: '' }, paused: { label: 'Paused', tone: '' }, stopped: { label: 'Stopped', tone: '' } }[run.state] ?? { label: run.state, tone: 'warn' }
}

/** What a request that failed means here. Nobody knows yet whether one without an answer was done. */
export function automationAnswer(cause) {
  const answer = orderAnswer(cause)
  if (answer.kind === 'locked') return { ...answer, locks: (cause.detail?.locks ?? []).map(lockText).map(({ name, why }) => name + (why ? ': ' + why : '')) }
  return answer.kind === 'lost' ? { ...answer, title: 'No answer arrived. It is not known whether this was done.', advice: 'The page reads the state again. Look at it before you repeat this.' } : answer
}
/** Fails when no answer comes in time. The request itself is not cut off. */
export function answerWithin(work, ms = ANSWER_MS) {
  let timer
  const late = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`Nothing came within ${ms / 1000} seconds.`)), ms) })
  return Promise.race([work, late]).finally(() => clearTimeout(timer))
}

// ---------------------------------------------------------------- setup

export const RISK = 'risk_pct'
/** The names, in the order of the form. All but the first are advanced. */
export const LIMITS = [[RISK, 'Risk per trade', '% of equity'], ['position_pct', 'Largest position', '% of equity'], ['loss_pct', 'Loss limit per session', '% of equity'],
  ['max_entries', 'Buys per session', ''], ['max_losing', 'Losing trades in a row', '']]

/** An empty setup, or that of a run. The limits come from the backend: it lowers them to those of the account. */
export function setupForm(limits, settings) {
  return { tickers: (settings?.tickers ?? [{ symbol: '', interval: START_INTERVAL }]).map(row => ({ ...row })),
    ...Object.fromEntries(LIMITS.map(([name]) => [name, String(settings?.[name] ?? limits[name]?.default ?? '')])) }
}
export function setupBody(form, limits, most) {
  const refuse = error => ({ error, body: null })
  const tickers = form.tickers.map(row => ({ symbol: row.symbol.trim().toUpperCase(), interval: row.interval })).filter(row => row.symbol)
  if (!tickers.length) return refuse('Enter at least one ticker.')
  if (tickers.length > most) return refuse(`Use at most ${most} tickers.`)
  const wrong = tickers.find(row => !/^[A-Z]{1,5}$/.test(row.symbol))
  if (wrong) return refuse(`“${wrong.symbol}” is not a ticker that live automation can use.`)
  if (new Set(tickers.map(row => row.symbol)).size < tickers.length) return refuse('Name each ticker once.')
  const body = { tickers }
  for (const [name, label] of LIMITS) {
    const value = String(form[name] ?? '').trim(), percent = name.endsWith('_pct'), limit = limits[name]?.most
    if (!(percent ? /^\d{1,3}(\.\d{1,2})?$/ : /^\d{1,2}$/).test(value) || !Number(value)) return refuse(`${label}: enter ${percent ? 'a percentage above zero, with at most two decimals' : 'a whole number above zero'}.`)
    if (limit != null && Number(value) > Number(limit)) return refuse(`${label}: at most ${limit}${percent ? '%' : ''} for this account.`)
    body[name] = percent ? value : Number(value)
  }
  return { error: '', body }
}

// ---------------------------------------------------------------- arming

const day = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric' })
/** The backend's clock: its last answer plus the time since it arrived. This computer's own clock may be wrong. */
export const serverNow = (view, at, now = Date.now()) => Date.parse(view.as_of) + Math.max(0, now - at)
export function sessionText(session, now) {
  if (now >= Date.parse(session.open) && now < Date.parse(session.close)) return `The market is open until ${easternTime(session.close)}.`
  return `The market is closed. The next session starts ${asOfText(session.open)}.`
}
const LOCK_NAMES = { code: 'Live trading in Bullward’s code', automation_code: 'Live automation in Bullward’s code', setting: 'Live trading on this computer', automation_setting: 'Live automation on this computer' }
/** A lock in plain words. `exact` is the name of the setting behind it, for the advanced part. */
export function lockText(lock) {
  const exact = ['setting', 'automation_setting'].includes(lock.id) ? [lock.name, lock.opens].filter(Boolean).join('. ') : null
  return { name: LOCK_NAMES[lock.id] ?? lock.name, why: exact ? 'Switched off on this computer.' : lock.opens ?? lock.detail, exact }
}
/** What is still in the way of arming, in the order in which to solve it. Empty: the backend is asked. */
export function armBlocks({ run, session, now, old, typed }) {
  if (old) return ['The page could not be read again, so its state is old. Wait until it is current.']
  if (run.state === 'stopped') return ['This run was stopped. Set up a new one.']
  const closed = run.locks.filter(lock => lock.id !== 'arming' && lock.open !== true)
  if (closed.length) return closed.map(lockText).map(({ name, why }) => `${name}: ${why ?? 'closed.'}`)
  if (day.format(now) !== day.format(new Date(session.open))) return [`No buys are left in today’s session. Arm the run on ${day.format(new Date(session.open))}.`]
  if (now >= Date.parse(session.buys_until)) return ['No buys are left in today’s session. Arm the run on the next trading day.']
  if (!run.can_arm || !run.arm_text) return ['Bullward does not allow arming right now.']
  return typedMatches(typed, run.arm_text) ? [] : [`Type “${run.arm_text}” first.`]
}

// ---------------------------------------------------------------- figures and words: what the backend does not state is not known

const stated = value => value === null || value === undefined || value === '' ? NOT_KNOWN : String(value)
export const ofLimit = (value, most) => `${stated(value)} of ${stated(most)}`
export const resultText = value => signedMoneyText(value, NOT_KNOWN)
export const riskText = value => moneyText(value, NOT_KNOWN)
export const sharesText = value => quantityText(value, NOT_KNOWN)
export const levelText = value => priceText(value, NOT_KNOWN)

const OUTCOMES = { ordered: ['Order sent', 'warn'], would_order: ['Would have bought', 'good'], refused: ['No buy: refused', ''], none: ['No buy', ''] }
export function outcomeOf(job) {
  const [label, tone] = OUTCOMES[job.outcome] ?? [`Other (${job.outcome})`, 'warn']
  return { label, tone }
}
const LOT = { opening: 'Buying', open: 'Holding', closing: 'Selling', lost_track: 'Lost track', closed: 'Finished', handed_over: 'Yours now' }
export const lotState = state => LOT[state] ?? `Other (${state})`

/** The shares it is about. Before the first fill those are the ordered ones. */
export const lotShares = lot => lot.state === 'opening' && !Number(lot.remaining) ? lot.ordered : lot.remaining

/** Every bought share is sold, but the position is not finished. */
export const soldOut = lot => ['open', 'closing'].includes(lot.state) && lot.remaining != null && Number(lot.remaining) === 0
const shares = count => `${sharesText(count)} ${Number(count) === 1 ? 'share' : 'shares'}`
export const canStillFill = lot => `${shares(lot.can_still_fill)} can still be bought.`

/** A position that automation made: shares and ticker, or the ticker alone while its buy has not filled. */
export const madeText = row => Number(row.quantity) ? `${row.quantity} ${row.symbol}` : `${row.symbol}, buy not filled yet`
/** What automation made in one row of an account's positions, or null. `made` is the status's list: null when it cannot be read. */
export const madeIn = (made, account, symbol) => made?.find(row => row.account === account && row.symbol === symbol && Number(row.quantity) > 0) ?? null

/** What stands behind an open position, in one sentence. Only `protected` of an answer that is not old counts as protection. */
export function protection(lot, old = false) {
  const acts = lot.halted ? 'does not act while the kill switch is on' : 'acts only while Bullward runs'
  if (lot.state === 'lost_track') return { tone: 'bad', text: 'Automation no longer follows this position. The stop it placed may be gone or may not fit the shares you hold. Check at Schwab.' }
  const stops = lot.orders.filter(order => order.purpose === 'Stop at Schwab' && ['working', 'partial'].includes(order.state) && order.cancelling !== true)
  const stop = stops.at(-1), prices = [...new Set(stops.map(order => levelText(order.price)))].join(' and ')
  /** Shares that the working stops still sell, together. NaN when one of them does not state its quantity. */
  const covers = stops.reduce((sum, order) => sum + (order.quantity == null ? NaN : Number(order.quantity) - Number(order.filled ?? 0)), 0)
  if (lot.protected === true && !old) return { tone: 'good', text: `${stops.length > 1 ? `Stops rest at Schwab at ${prices}. They also work` : `A stop rests at Schwab at ${levelText(stop?.price)}. It also works`} while Bullward is off.` }
  if (soldOut(lot)) return { tone: '', text: 'No shares are held, so there is nothing to protect now.' + (lot.can_still_fill ? ' ' + canStillFill(lot) : '') }
  if (lot.state === 'opening') {
    const bought = lot.orders.filter(order => order.purpose === 'Buy').reduce((sum, order) => sum + Number(order.filled ?? 0), 0)
    if (bought && covers > 0) {
      const open = Math.max(0, bought - covers), known = old || stop.last_known ? 'When Schwab was last read, ' : ''
      return { tone: open || !(old || stop.last_known) ? 'bad' : '', text: open ? `${known}${covers} of ${shares(bought)} protected by stop; ${open} unprotected. The stop for the rest is planned at ${levelText(lot.stop_price)}.`
        : `${known}${known ? 'a' : 'A'} stop is listed for ${bought} of ${shares(bought)}, but the protection is not confirmed. Check at Schwab.` }
    }
    return bought ? { tone: 'bad', text: `${shares(bought)} ${Number(bought) === 1 ? 'is' : 'are'} bought, and no stop protects them yet. It is planned at ${levelText(lot.stop_price)}.` }
      : { tone: '', text: `Nothing to protect until shares are bought. The stop is planned at ${levelText(lot.stop_price)}.` }
  }
  if (stop && covers < Number(lot.remaining)) return { tone: 'bad', text: `The ${stops.length > 1 ? 'stops at Schwab cover' : 'stop at Schwab covers'} only ${covers} of ${shares(lot.remaining)}; ${Number(lot.remaining) - covers} unprotected. The software stop at ${levelText(lot.software_stop)} ${acts}.` }
  if (stop) return { tone: old || stop.last_known ? '' : 'bad', text: `${lot.checked_at ? `When Schwab was last read, ${asOfText(lot.checked_at)}, a` : 'A'} stop rested there at ${levelText(stop.price)}. Check at Schwab whether it is still there.` }
  return { tone: 'bad', text: `No stop is working at Schwab. The software stop at ${levelText(lot.software_stop)} ${acts}.` }
}
/** What holds after a take-over, in the backend's words. */
export const handOverText = (lot, old = false) => (old ? 'Last known: ' : '') + (lot.hand_over_note ?? 'It is not known what protects the shares after that.')
/** What came of a request that ended automation's management of `lot`: the owner's now, or already sold before it arrived. */
export function takenOverNote(lot, result) {
  const after = result?.lots?.find(row => row.id === lot.id)?.hand_over_note ?? lot.hand_over_note
  return [takenOver(lot.symbol), after].filter(Boolean).join(' ')
}
