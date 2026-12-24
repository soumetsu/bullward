/**
 * What the backend last said about LIVE orders, and the kill switch. There is one copy for the whole page, so no part of it
 * shows other locks than the bar at the top. A failed read keeps the last status, and `error` then says that it is old.
 */
import { shallowReactive } from 'vue'
import { postJson, requestJson } from './api.js'
import { createRequestScope } from './environment.js'
import { LIVE_EXECUTION_URL, killOn } from './liveAccounts.js'
import { killAnswers } from './liveOrders.js'

/** A kill without an answer for this long gives its button back, and says so. */
export const KILL_WAIT_MS = 10_000
const scope = createRequestScope()
const EMPTY = { view: null, at: null, asked: 0, error: '', loading: false }
let owner, pulls = 0, answered = 0          // whose page this is, and the numbers of the last pull and of the newest answered one

/**
 * `at` is when `view` arrived. `switched` counts kills and releases: after each one every order on screen is read again.
 * `kill` is what came of the last pull, for the bar: `{ items }`, or `{ cause }` without an answer (null: not yet).
 * `held` counts the requests that nobody may leave the page for.
 */
export const liveStatus = shallowReactive({ ...EMPTY, pulling: false, kill: null, switched: 0, held: 0 })

/** Orders by ticket key: `{ review, answer }`, without an answer while the order is being sent. A sent one stays until New order. */
export const keptAnswers = shallowReactive(new Map())

/** The status of a page that opens or closes. What came of a kill stays, except for another profile. */
export function resetLiveStatus(profile) {
  scope.next()
  Object.assign(liveStatus, EMPTY)
  if (profile !== owner) Object.assign(liveStatus, { pulling: false, kill: null })
  owner = profile
}
/** A status that the backend just gave. It is newer than any read on its way, so that one is dropped. Only a read has `automation`: without it the last one stays. */
export function setLiveStatus(view) {
  scope.next()
  if (!view.automation && liveStatus.view?.automation) view = { ...view, automation: liveStatus.view.automation }
  if (!killOn(view) && (liveStatus.kill?.items || killOn(liveStatus.view))) {          // released since: only orders that may still be open stay
    const items = liveStatus.kill?.items?.filter(item => item.unsure)
    liveStatus.kill = items?.length ? { items } : null
  }
  Object.assign(liveStatus, { view, at: Date.now(), asked: Date.now(), error: '', loading: false })
}
export async function readLiveStatus(sessionLost = () => {}) {
  scope.next()
  Object.assign(liveStatus, { loading: true, asked: Date.now() })
  await scope.run(signal => requestJson(LIVE_EXECUTION_URL, { signal }), setLiveStatus, cause => {
    Object.assign(liveStatus, { loading: false, error: cause.message })
    if (cause.status === 401) sessionLost()
  })
}

/** Pulls the kill switch for every account. It waits for no other request, and repeating it is safe. */
export async function pullKill(sessionLost = () => {}) {
  if (liveStatus.pulling) return
  const mine = ++pulls, before = answered, profile = owner, done = holdPage()
  const newest = () => mine === pulls && before === answered && profile === owner
  const free = () => { done(); if (mine === pulls) liveStatus.pulling = false }
  let late = false, result, cause
  const timer = setTimeout(() => {
    late = true
    free()
    if (!newest()) return
    liveStatus.kill = { cause: null }
    if (liveStatus.asked) readLiveStatus(sessionLost)          // the switch comes before the cancelling, so it may be on already
  }, KILL_WAIT_MS)
  liveStatus.pulling = true
  try { result = await postJson(LIVE_EXECUTION_URL + '/kill', {}) } catch (error) { cause = error }
  clearTimeout(timer)
  free()
  const open = liveStatus.asked > 0          // else nobody is signed in, and there is no status to keep
  if (profile !== owner) return open && readLiveStatus(sessionLost)          // the switch is one for all, the accounts are not
  if (cause) {
    // An older pull that failed says nothing about a newer one, and no failure hides that a pull worked.
    if (newest()) liveStatus.kill = { cause }
    if (cause.status === 401) sessionLost()
    else if (open) readLiveStatus(sessionLost)
  } else {
    const { status } = result, view = status ?? liveStatus.view, first = mine > answered
    if (first) {
      answered = mine
      liveStatus.kill = { items: killAnswers(result, view?.accounts ?? []) }
      // Without a status the switch is on all the same, so an older "released" must not stay on screen.
      if (open && view && (!status || killOn(status))) setLiveStatus({ ...view, kill: { ...view.kill, on: true } })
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
