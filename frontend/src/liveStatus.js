/**
 * What the backend last said about LIVE orders, and the kill switch. There is one copy for the whole page, so no part of it
 * shows other locks than the bar at the top. A failed read keeps the last status, and `error` then says that it is old.
 */
import { shallowReactive } from 'vue'
import { postJson, requestJson } from './api.js'
import { createRequestScope } from './environment.js'
import { LIVE_EXECUTION_URL, killMode, killOn } from './liveAccounts.js'
import { killAnswers, killFailure, orderPath } from './liveOrders.js'

/** A kill without an answer for this long gives its button back, and says so. */
export const KILL_WAIT_MS = 10_000
const scope = createRequestScope()
const EMPTY = { view: null, at: null, asked: 0, error: '', loading: false }
let owner, pulls = 0, answered = 0          // whose page this is, and the numbers of the last pull and of the newest answered one
let haltAnswered = 0                        // the newest halt that was answered: only that makes an older halt's silence moot
let viewSent = 0                            // when the request for the alerts on screen went out
let openHalt = null                         // the newest halt that failed or is late: an older, weaker pull that works must not hide it

/** Whether a halt is on its way. Only that holds back another halt: a pending "stop new risk" never does. */
export const haltPending = () => liveStatus.pulling && liveStatus.pullingMode === 'halt_all'

/**
 * `at` is when `view` arrived. `switched` counts kills and releases: after each one every order on screen is read again.
 * `kill` is what came of the last pull, for the bar: `{ items }`, or `{ cause }` without an answer (null: not yet).
 * `held` counts the requests that nobody may leave the page for.
 */
export const liveStatus = shallowReactive({ ...EMPTY, pulling: false, pullingMode: null, kill: null, switched: 0, held: 0 })

/** Orders by ticket key: `{ review, answer }`, without an answer while the order is being sent. A sent one stays until New order. */
export const keptAnswers = shallowReactive(new Map())

const turns = new Map()
/** Runs `work` after the earlier ones of this account have settled. */
function inTurn(account, work) {
  const next = (turns.get(account) ?? Promise.resolve()).then(work, work)
  turns.set(account, next.catch(() => {}))
  return next
}
/**
 * Prepares an order of one account, one at a time, so a slow review never voids a newer one. `stale` says that nobody wants
 * it any more: then it is not sent, or what came back is discarded and the answer is null. Otherwise `{ result }` or `{ cause }`.
 */
export function queueAccountPrepare(account, { path, body, stale }) {
  return inTurn(account, async () => {
    if (stale()) return null
    let result, cause
    try { result = await postJson(path, body) } catch (error) { cause = error }
    if (!stale()) return cause ? { cause } : { result }
    if (result?.intent) await postJson(orderPath(result.intent, 'discard'), {}).catch(() => {})
    return null
  })
}

/** The status of a page that opens or closes. What came of a kill stays, except for another profile. */
export function resetLiveStatus(profile) {
  scope.next()
  Object.assign(liveStatus, EMPTY)
  if (profile !== owner) Object.assign(liveStatus, { pulling: false, pullingMode: null, kill: null })
  owner = profile
}
/** A status that the backend just gave. It is newer than any read on its way, so that one is dropped. Only a read has `automation`: without it the last one stays. */
export function setLiveStatus(view, sent = Date.now()) {          // sent: when the request for it went out; 0 says no news
  scope.next()
  const fresh = Boolean(view.automation)          // alerts that were carried over say nothing new
  if (!view.automation && liveStatus.view?.automation) view = { ...view, automation: liveStatus.view.automation }
  if (!killOn(view) && (liveStatus.kill?.items || killOn(liveStatus.view))) {          // released since: only orders that may still be open stay
    const items = liveStatus.kill?.items?.filter(item => item.unsure)
    liveStatus.kill = items?.length ? { items } : null
  }
  Object.assign(liveStatus, { view, at: Date.now(), asked: Date.now(), error: '', loading: false })
  if (fresh && sent) {
    viewSent = sent
    notifyDangers(view, sent)
  }
}
export async function readLiveStatus(sessionLost = () => {}) {
  scope.next()
  const sent = Date.now()
  Object.assign(liveStatus, { loading: true, asked: sent })
  await scope.run(signal => requestJson(LIVE_EXECUTION_URL, { signal }), view => setLiveStatus(view, sent), cause => {
    Object.assign(liveStatus, { loading: false, error: cause.message })
    if (cause.status === 401) sessionLost()
  })
}

/**
 * Pulls the kill switch for every account. It waits for no other request, and repeating it is safe. `mode` is `halt_all` or
 * `kill_new_risk`; the backend refuses to weaken a halt that is already on.
 */
export async function pullKill(sessionLost = () => {}, mode = 'halt_all') {
  if (liveStatus.pulling && !(mode === 'halt_all' && liveStatus.pullingMode === 'kill_new_risk')) return
  const halt = mode === 'halt_all', mine = ++pulls, before = halt ? haltAnswered : answered, profile = owner, done = holdPage()
  // A weaker stop that works says nothing about a halt, so it never silences the halt's own report.
  const newest = () => mine === pulls && before === (halt ? haltAnswered : answered) && profile === owner
  /** What this pull has to say, beside what an earlier one did. */
  const report = cause => {
    if (halt) openHalt = { mine, cause, profile }
    const items = halt && liveStatus.kill?.items
    liveStatus.kill = items ? { items: [...items, killFailure(cause, true)] } : { cause }
  }
  const free = () => { done(); if (mine === pulls) Object.assign(liveStatus, { pulling: false, pullingMode: null }) }
  const sent = Date.now()
  let late = false, result, cause
  const timer = setTimeout(() => {
    late = true
    free()
    if (!newest()) return
    report(null)
    if (liveStatus.asked) readLiveStatus(sessionLost)          // the switch comes before the cancelling, so it may be on already
  }, KILL_WAIT_MS)
  Object.assign(liveStatus, { pulling: true, pullingMode: mode })
  try { result = await postJson(LIVE_EXECUTION_URL + '/kill', { mode }) } catch (error) { cause = error }
  clearTimeout(timer)
  free()
  const open = liveStatus.asked > 0          // else nobody is signed in, and there is no status to keep
  if (profile !== owner) return open && readLiveStatus(sessionLost)          // the switch is one for all, the accounts are not
  if (cause) {
    // An older pull that failed says nothing about a newer one, and no failure hides that a pull worked.
    if (newest()) {
      // A halt that was said to be late already is corrected, not said twice.
      if (halt && late && liveStatus.kill?.items) liveStatus.kill = { items: liveStatus.kill.items.filter(item => item.kind !== 'lost') }
      report(cause)
    }
    if (cause.status === 401) sessionLost()
    else if (open) readLiveStatus(sessionLost)
  } else {
    const { status } = result, view = status ?? liveStatus.view, first = mine > answered
    if (halt) {
      haltAnswered = Math.max(haltAnswered, mine)
      if (openHalt?.mine <= mine) openHalt = null
    }
    if (first) {
      answered = mine
      const items = killAnswers(result, view?.accounts ?? [], status?.kill?.mode ?? mode)
      if (openHalt?.profile === profile && openHalt.mine > mine && status?.kill?.mode !== 'halt_all') items.push(killFailure(openHalt.cause, true))
      liveStatus.kill = { items }
      // Without a status the switch is on all the same, so an older "released" must not stay on screen.
      if (open && view && (!status || killOn(status))) {
        const known = status?.kill?.mode ?? (killMode(liveStatus.view) === 'halt_all' ? 'halt_all' : mode)
        setLiveStatus({ ...view, kill: { ...view.kill, on: true, mode: known } }, status ? sent : 0)          // without a status, nothing about alerts is new
      }
    }
    if (open && (late || !first || !killOn(status))) readLiveStatus(sessionLost)          // a newer state may exist
  }
  liveStatus.switched += 1
}
/** Releases the switch only. What is true after it comes from a new read: another tab may have pulled it again. */
export async function releaseKill(typed, sessionLost) {
  await untilAnswered(() => postJson(LIVE_EXECUTION_URL + '/rearm', { typed }))
  liveStatus.switched += 1
  await readLiveStatus(sessionLost)
}

const ask = event => { event.preventDefault(); event.returnValue = true }
/** Until the returned function is called, leaving the page asks first and PAPER/LIVE cannot be switched: an answer would be lost. */
function holdPage() {
  let on = true
  if (!liveStatus.held++) window.addEventListener('beforeunload', ask)
  return () => {
    if (on && !--liveStatus.held) window.removeEventListener('beforeunload', ask)
    on = false
  }
}
/** Holds the page while an order or an emergency request waits for its answer, also when its component is gone. */
export async function untilAnswered(work) {
  const done = holdPage()
  try { return await work() } finally { done() }
}

// ---------------------------------------------------------------- browser notifications of LIVE dangers

const STORE = 'bullward-live-alerts:'
const TAB = Math.random().toString(36).slice(2)
/** Without locks, how long a tab waits to see whether another one claimed the same notification. */
const CLAIM_MS = 60
export const ALERT_TITLE = 'Bullward LIVE alert'

/** `default`, `granted`, `denied`, or `unsupported` where the browser has no notifications. */
export const alertsPermission = () => globalThis.Notification?.permission ?? 'unsupported'

/**
 * A notification can show on a locked screen, so its words are fixed: the alert's text only picks which of them, and nothing
 * of it (a ticker, a quantity, an amount, an account) goes out.
 */
export function alertBody(text) {
  const said = String(text ?? '')
  if (/unknown|resolve|resolution|not known whether/i.test(said)) return 'Live order needs resolution — check Bullward'
  if (/unprotected|no stop|not protected|stop.*(cover|missing|gone)/i.test(said)) return 'Unprotected live position — check Bullward'
  return 'Live automation alert — check Bullward'
}

/** What one alert is known by on this computer: a digest, so no text of it is stored. */
function alertKey(alert) {
  let hash = 0x811c9dc5
  for (const letter of `${alert.account ?? ''}+${alert.text}`) hash = Math.imul(hash ^ letter.codePointAt(0), 0x01000193)
  return (hash >>> 0).toString(36)
}
/** `{ asOf, activeKeys, notifiedAt }` of one profile: the age of the newest snapshot, what is on, and who said it. */
function readAlerts(store) {
  let saved
  try { saved = JSON.parse(globalThis.localStorage?.getItem(store) ?? 'null') } catch { saved = null }
  // An age from the future (a clock that was set back) would silence everything after it.
  const asOf = saved?.asOf <= Date.now() + 60_000 ? saved.asOf : 0
  return { asOf, activeKeys: saved?.activeKeys ?? [], notifiedAt: saved?.notifiedAt ?? {} }
}
function writeAlerts(store, value) {
  try { globalThis.localStorage?.setItem(store, JSON.stringify(value)) } catch { /* storage blocked */ }
}

/**
 * One notification when a danger appears. What is on is shared by all tabs of a profile, so another tab does not say it
 * again, and one that ended and comes back is said again. A snapshot older than the newest one seen changes nothing.
 * One tab at a time does this; where the browser has no locks, each claims a notification and looks again before it speaks.
 */
export function notifyDangers(view, sent = Date.now()) {
  const alerts = view?.automation?.alerts
  if (alertsPermission() !== 'granted' || !alerts) return Promise.resolve()
  const store = STORE + (owner ?? ''), asOf = Date.parse(view.as_of) || sent, locks = globalThis.navigator?.locks
  const tell = async () => {
    let saved = readAlerts(store)
    if (asOf < saved.asOf) return
    const keyed = alerts.map(alert => [alertKey(alert), alert])
    const fresh = keyed.filter(([key]) => !saved.activeKeys.includes(key) && !(saved.notifiedAt[key]?.tab !== TAB && Date.now() - saved.notifiedAt[key]?.at < 5000))
    if (fresh.length) {
      for (const [key] of fresh) saved.notifiedAt[key] = { tab: TAB, at: Date.now() }
      writeAlerts(store, { ...saved, asOf })
      if (!locks) await new Promise(done => setTimeout(done, CLAIM_MS))
      saved = readAlerts(store)
      if (asOf < saved.asOf) return
    }
    const failed = new Set()
    for (const [key, alert] of fresh) {
      if (saved.notifiedAt[key]?.tab !== TAB) continue
      try { new globalThis.Notification(ALERT_TITLE, { body: alertBody(alert.text), tag: 'bullward-live:' + key }) } catch { failed.add(key) }       // some browsers allow none from a page
    }
    const on = new Set(keyed.map(([key]) => key).filter(key => !failed.has(key)))
    // An alert of no account says that the state could not be read: then nothing has ended for certain.
    if (alerts.some(alert => alert.account == null)) for (const key of saved.activeKeys) on.add(key)
    const activeKeys = [...on].slice(-100)
    writeAlerts(store, { asOf, activeKeys, notifiedAt: Object.fromEntries(activeKeys.filter(key => saved.notifiedAt[key]).map(key => [key, saved.notifiedAt[key]])) })
  }
  return Promise.resolve(locks ? locks.request(store, tell) : tell()).catch(() => {})
}

/** Asks the browser, which needs a press. The dangers that are on now are then told at once. */
export async function enableAlerts() {
  if (alertsPermission() !== 'default') return alertsPermission()
  try { await globalThis.Notification.requestPermission() } catch { /* refused */ }
  await notifyDangers(liveStatus.view, viewSent)
  return alertsPermission()
}
