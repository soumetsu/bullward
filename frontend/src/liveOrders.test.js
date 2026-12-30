import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import test from 'node:test'
import { responseErrorMessage } from './api.js'
import {
  EXPIRY_READ_MS, accountRearm, cancelBlock, cancelOutcome, cancelPlan, cancelRows, closedLocks, consentLeft, countdownText, easternTime, emptyLimits, exitAdvice, expiryAlerts, heldQuotePath, holdingOf, holdingText, holdingsFor, keepOrders, keepsAnswer, killAnswers, killFailure, limitsBody,
  matchable, newTicket, canModify, modifyBody, modifyDraft, orderAnswer, orderPath, orderState, orderTypes, roleText, saleNote, sessionReason, ticketBody, statedPositions, ticketKey, typedMatches, typedRule,
} from './liveOrders.js'
import { alertBody } from './liveStatus.js'

// Answers of the real routes with Schwab mocked, recorded with every lock closed. `status` is the HTTP status.
const recorded = JSON.parse(readFileSync(new URL('./liveOrders.fixture.json', import.meta.url), 'utf8'))
const body = name => recorded[name].body
const cause = name => Object.assign(new Error(responseErrorMessage(body(name), recorded[name].status)),
  { status: recorded[name].status, detail: body(name).detail })
const ID = 'lv_' + '1'.repeat(32)
const draft = changes => ({ ...newTicket('AAPL'), quantity: '5', limit: '190.00', ...changes })
const positions = body('orders').positions
const build = (changes, context = {}) => ticketBody(draft(changes), { session: 'RTH', positions, ...context })

// ---------------------------------------------------------------- the ticket

test('a ticket starts as a limit buy of shares and sends only whole day orders', () => {
  assert.deepEqual(build({}), { error: '', body: { side: 'buy', instrument: 'AAPL', quantity: 5, order_type: 'limit', limit_price: '190.00', time_in_force: 'day' } })
  assert.equal(newTicket('AAPL').type, 'limit')
  for (const quantity of ['', '0', '1.5', '-1', '1e3', 'abc', '1000001', ' ']) assert.match(build({ quantity }).error, /whole number/, quantity)
  assert.equal(build({ quantity: ' 7 ' }).body.quantity, 7)
  assert.match(build({ side: 'sell', quantity: '1.5' }).error, /whole number/)
})

test('prices are checked as text and only those of the order type are sent', () => {
  assert.match(build({ limit: '' }).error, /limit price/i)
  for (const limit of ['0', '-1', '190.005', '1,000', 'x']) assert.ok(build({ limit }).error, limit)
  assert.equal(build({ limit: '0.1234' }).body.limit_price, '0.1234')          // below a dollar a stock has four decimals
  assert.ok(build({ kind: 'option', contract: 'AAPL270115C00200000', limit: '0.1234' }).error)
  assert.deepEqual(Object.keys(build({ type: 'market', limit: '190', stop: '5' }).body).sort(), ['instrument', 'order_type', 'quantity', 'side', 'time_in_force'])
  const stop = build({ side: 'sell', type: 'stop', limit: '190', stop: '180' }).body
  assert.deepEqual([stop.stop_price, 'limit_price' in stop], ['180', false])
  assert.match(build({ side: 'sell', type: 'stop_limit', limit: '181', stop: '180' }).error, /above/)
  assert.equal(build({ side: 'sell', type: 'stop_limit', limit: '179', stop: '180' }).error, '')
})

test('only the owner’s scope is offered: no short, writing, spread or stop entry', () => {
  assert.deepEqual(orderTypes('buy', 'RTH').map(item => item.id), ['limit', 'market'])
  assert.deepEqual(orderTypes('sell', 'RTH').map(item => item.id), ['limit', 'market', 'stop', 'stop_limit'])
  assert.ok(build({ type: 'stop', stop: '180' }).error)
  for (const side of ['sell_short', 'sell_to_open', 'buy_to_cover', '']) assert.ok(build({ side }).error, side)
  assert.match(ticketBody({ ...draft({}), symbol: 'BRK.B' }, { session: 'RTH', positions }).error, /dot or a dash/)
  assert.match(build({ kind: 'option', contract: '' }).error, /contract/)
  assert.equal(build({ kind: 'option', contract: 'AAPL270115C00200000', limit: '5.10' }).body.instrument, 'AAPL270115C00200000')
  // A contract of another ticker cannot slip into this ticket.
  assert.match(build({ kind: 'option', contract: 'SPY270115C00600000', limit: '5.10' }).error, /contract/)
})

test('market orders are open in regular hours only and say why otherwise', () => {
  const market = session => orderTypes('buy', session).find(item => item.id === 'market')
  assert.equal(market('RTH').disabled, false)
  for (const session of ['PRE', 'ATH', 'OVN', 'closed', undefined, null]) {
    assert.equal(market(session).disabled, true)
    assert.match(sessionReason(session), /regular hours/)
    assert.match(build({ type: 'market' }, { session }).error, /regular hours/)
    assert.equal(orderTypes('buy', session).find(item => item.id === 'limit').disabled, false)
  }
  assert.match(sessionReason(undefined), /not known/)
  assert.equal(sessionReason('RTH'), '')
})

test('a sale is capped at what the backend says is free to sell', () => {
  // 100 held, and an open stop claims 60 of them.
  assert.deepEqual(holdingOf(positions, 'AAPL'), { held: 100, free: 40 })
  assert.equal(holdingText(positions[0]), '100 held, 40 free to sell')
  assert.equal(build({ side: 'sell', quantity: '40' }).error, '')
  assert.match(build({ side: 'sell', quantity: '41' }).error, /^Only 40 shares of this holding are free to sell\..*Refresh the orders/)
  assert.match(build({ side: 'sell', quantity: '101' }).error, /holds 100 shares/)
  const row = changes => [{ instrument: 'AAPL', quantity: '10.75', protected: '0', free_to_sell: '10', ...changes }]
  assert.deepEqual(holdingOf(row(), 'AAPL'), { held: 10, free: 10 })
  assert.match(build({ side: 'sell', quantity: '1' }, { positions: row({ free_to_sell: '0' }) }).error, /^None of this holding is free to sell/)
  assert.match(build({ side: 'sell', quantity: '2' }, { positions: row({ free_to_sell: '1' }) }).error, /^Only 1 share of this holding is free/)
  assert.deepEqual(holdingOf(positions, 'MSFT'), { held: 0, free: 0 })
  assert.match(ticketBody({ ...draft({ side: 'sell' }), symbol: 'MSFT' }, { session: 'RTH', positions }).error, /holds no MSFT/)
  assert.equal(holdingOf(null, 'AAPL'), null)
  assert.match(build({ side: 'sell' }, { positions: null }).error, /are not known/)       // never guessed
  assert.equal(saleNote(draft({ side: 'sell' }), positions), '')
})

test('an unknown free quantity is said, and the backend decides', () => {
  const sell = draft({ side: 'sell' })
  // Schwab names the holding without a quantity, or lists only a part of the orders: unknown, neither zero nor all.
  for (const [name, holding, text] of [['orders_unstated', { held: null, free: null }, 'quantity not stated, free to sell not known'],
    ['orders_partial', { held: 100, free: null }, '100 held, free to sell not known']]) {
    const { positions: rows } = body(name)
    assert.deepEqual(holdingOf(rows, 'AAPL'), holding, name)
    assert.equal(holdingText(rows[0]), text)
    assert.equal(ticketBody(sell, { session: 'RTH', positions: rows }).error, '', name)
    assert.match(saleNote(sell, rows), /not known how much.*asks the broker again and decides/)
    assert.equal(saleNote(draft(), rows), '')
  }
  assert.match(build({ side: 'sell', quantity: '101' }, { positions: body('orders_partial').positions }).error, /holds 100/)
  // The backend's refusal keeps its reason, and the page adds the way out.
  for (const [name, reason] of [['review_unstated', /does not say how much/], ['review_partial_list', /only a part of the orders/], ['review_oversell', /are free to sell/]]) {
    const { gates, can_confirm: can } = body(name)
    assert.equal(can, false, name)
    assert.match(gates.find(gate => !gate.ok).message, reason)
    assert.match(exitAdvice('sell', gates), /sell at the broker/)
  }
  assert.equal(exitAdvice('sell', body('review_stop').gates), '')
  assert.equal(exitAdvice('buy', body('review_failed').gates), '')
  assert.equal(exitAdvice('sell', undefined), '')
})

test('a ticket offers the holdings of its own ticker, contracts included', () => {
  assert.deepEqual(holdingsFor(positions, 'AAPL').map(row => row.instrument), ['AAPL'])
  assert.deepEqual(holdingsFor(positions, 'SPY').map(row => row.instrument), ['SPY261223C00600000'])
  assert.deepEqual(holdingsFor(null, 'SPY'), [])
})

test('positions the broker did not state are not taken for an empty account', () => {
  assert.deepEqual([body('orders_no_positions').read, body('orders_no_positions').positions], [true, []])
  assert.equal(statedPositions(body('orders_no_positions')), null)
  assert.deepEqual(statedPositions(body('orders_empty')), [])
  assert.equal(statedPositions(body('orders')).length, 2)
  // The field decides, whatever the message says.
  assert.equal(statedPositions({ positions: [], message: 'Connected.' }), null)
  assert.deepEqual(statedPositions({ positions: [], message: 'Odd.', positions_read: true }), [])
  assert.equal(statedPositions(null), null)
})

test('drafts belong to one environment, account and ticker', () => {
  const keys = [ticketKey('live', ID, 'AAPL'), ticketKey('live', ID, 'MSFT'), ticketKey('live', 'lv_' + '2'.repeat(32), 'AAPL'), ticketKey('paper', ID, 'AAPL')]
  assert.equal(new Set(keys).size, 4)
  assert.equal(ticketKey('live', ID, ' aapl '), keys[0])
  const source = readFileSync(new URL('./components/LiveTrade.vue', import.meta.url), 'utf8')
  assert.match(source, /:key="ticketKey\(PAGE_ENVIRONMENT, account\.account, ticker\)/)      // another key is another, empty ticket
  for (const name of liveFiles()) assert.doesNotMatch(read(name), /(local|session)Storage\.setItem\([^)]*(draft|ticket)/i, name)
})

// ---------------------------------------------------------------- review, consent and answers

test('typing is asked for exactly when the backend says so', () => {
  assert.equal(body('review_buy').confirm_text, null)                          // $950
  assert.equal(body('review_large').confirm_text, 'BUY 20 AAPL')               // $3,800
  assert.equal(typedMatches('', null), true)
  assert.equal(typedMatches('', 'BUY 20 AAPL'), false)
  assert.equal(typedMatches('buy 20', 'BUY 20 AAPL'), false)
  assert.equal(typedMatches('  buy  20 aapl ', 'BUY 20 AAPL'), true)
  assert.equal(typedRule(body('status_new')), 'Orders above $1,000.00 or 5% of the account’s equity need typed words.')
})

test('the consent runs out by the time since the answer, not by this computer’s clock', () => {
  assert.equal(consentLeft(1000, 60, 1000), 60)
  assert.equal(consentLeft(1000, 60, 1400), 60)
  assert.equal(consentLeft(1000, 60, 60_001), 1)
  assert.equal(consentLeft(1000, 60, 61_000), 0)
  assert.equal(consentLeft(1000, 60, 999_999), 0)
  assert.equal(consentLeft(1000, undefined, 1000), 0)        // no stated time is no consent
  assert.equal(countdownText(60), '1:00')
  assert.equal(countdownText(9), '0:09')
})

test('a locked confirmation is an answer with the closed locks in plain words', () => {
  const answer = orderAnswer(cause('confirm_locked'))
  assert.equal(answer.kind, 'locked')
  assert.equal(answer.message, 'Live execution is locked. No order was sent.')
  assert.equal(answer.locks.length, 3)
  assert.match(answer.locks[0], /switched off in Bullward’s code/)
  assert.match(answer.locks[1], /BULLWARD_LIVE_EXECUTION/)
  assert.match(answer.locks[2], /re-arm this account/)              // an activation alone does not let an account buy
  assert.doesNotMatch(answer.locks.join(' '), /object|undefined|null/)
  for (const name of ['cancel_locked', 'cancel_all_locked', 'liquidate_locked']) assert.equal(orderAnswer(cause(name)).kind, 'locked', name)
  // The review shows the same locks before anything is confirmed, and an unknown lock keeps the backend's words.
  assert.deepEqual(closedLocks(body('review_buy').locks), answer.locks)
  assert.deepEqual(closedLocks([{ id: 'new', name: 'New lock', open: false, detail: 'Something else.' }, { id: 'kill', open: true }]), ['Something else.'])
})

test('a refusal is told apart from an answer that never came', () => {
  assert.deepEqual(orderAnswer(cause('refused_short')), { kind: 'refused', message: 'Short selling is not available.', gates: [], reasons: [] })
  const stale = Object.assign(new Error('x'), { status: 409, detail: { message: 'The order no longer passes every check.', gates: [{ code: 'quote', ok: false, message: 'Old.' }] } })
  assert.deepEqual(orderAnswer(stale).reasons, ['Old.'])
  // Confirm reads Schwab again and can refuse a quantity that the page offered. This is the text of `_claim`, said once.
  const held = { code: 'held', ok: false, message: 'Only 0 of 100 are free to sell. Other sell orders or an unsettled order claim the rest.' }
  const refused = orderAnswer(Object.assign(new Error('The order no longer passes every check. ' + held.message), { status: 409, detail: { message: 'x', gates: [held, { code: 'price', ok: true, message: 'Fits.' }] } }))
  assert.deepEqual([refused.kind, refused.reasons], ['refused', []])
  assert.match(refused.message, /Only 0 of 100 are free to sell/)
  assert.match(exitAdvice('sell', refused.gates), /sell at the broker/)
  const ticket = read('LiveTicket.vue')
  assert.match(ticket, /\{ \.\.\.failure, unsent: true \}/)                                       // "No order was sent."
  assert.match(ticket, /\['order', 'lost', 'refused'\]\.includes\(sent\.answer\?\.kind\)\) emit\('answered'\)/)      // and the figures are read again
  assert.equal(orderAnswer(Object.assign(new Error('Backend unavailable'), { code: 'backend_unavailable' })).kind, 'lost')
  assert.equal(orderAnswer(Object.assign(new Error('x'), { status: 500 })).kind, 'lost')
  assert.equal(orderAnswer(Object.assign(new Error('x'), { status: 504 })).kind, 'lost')
  assert.equal(orderAnswer(cause('liquidate_closed')).kind, 'refused')
})

test('an order that was sent, or may have been, keeps its answer', () => {
  const order = state => ({ kind: 'order', order: { state } })
  for (const state of ['dispatching', 'accepted', 'unknown', 'working', 'partial', 'filled', 'cancelled', 'expired', 'anything new']) assert.equal(keepsAnswer(order(state)), true, state)
  assert.equal(keepsAnswer({ kind: 'lost' }), true)
  for (const answer of [null, order('void'), order('rejected'), { kind: 'locked' }, { kind: 'refused' }]) assert.equal(keepsAnswer(answer), false)
})

test('a failed read keeps the last orders and positions and says how old they are', () => {
  const last = body('orders'), failed = { ...body('orders_no_positions'), read: false, open: [], recent: [], as_of: 'later' }
  assert.equal(keepOrders(null, null), null)
  assert.equal(keepOrders(null, last), last)
  for (const next of [null, failed]) {
    const view = keepOrders(last, next)
    assert.deepEqual([view.read, view.old, view.positions_old, view.open, view.recent], [false, last.as_of, last.as_of, last.open, last.recent])
    assert.deepEqual(statedPositions(view), last.positions)
    assert.equal(keepOrders(view, next).old, last.as_of)          // a second failure does not make them newer
    assert.deepEqual(keepOrders(view, last), last)                // and a good read ends it
  }
  // Only the positions are missing: the orders are current. Without an earlier read nothing is made up.
  const partly = keepOrders(last, body('orders_no_positions'))
  assert.deepEqual([partly.read, partly.old, partly.positions_old], [true, undefined, last.as_of])
  assert.equal(statedPositions(keepOrders(failed, failed)), null)
  assert.equal(keepOrders(failed, null).old, undefined)
})

test('a kill names every account, and one without an answer should be repeated', () => {
  const accounts = body('status_new').accounts, [{ account, name }] = accounts
  const answers = killAnswers({ notes: ['Protective orders were left in place.'], accounts: [{ account, cancelled: [], open: [] }, { account, problem: { message: 'Locked.', locks: [] } }] }, accounts)
  assert.deepEqual(answers.map(item => item.title), ['The kill switch is on. No new buy order can be sent, and automation has stopped.', name, name + ': Locked.'])
  assert.match(killAnswers({ notes: [], accounts: [] }, []).at(0).lines[0], /No activated account/)
  assert.match(killFailure(new Error('gone')).advice, /Pull it again/)
  // What is not known is said, and a switch that is known to be on is never called uncertain.
  assert.deepEqual([killFailure(null).title, killFailure(new Error('gone')).title], ['No answer yet.', 'No answer arrived.'])
  assert.match(killFailure(null).advice, /may or may not be on\. Pull it again: repeating it is safe/)
  assert.match(killFailure(null, true).advice, /^The kill switch is on, but whether the open buy orders were cancelled is not known/)
  const refused = status => killFailure(Object.assign(new Error('Try later.'), { status }))
  assert.deepEqual([refused(401).message, refused(429).message, refused(503).kind],
    ['The kill switch was not pulled because your sign-in ended. Sign in, then pull it.', 'The kill switch was not pulled. Try later.', 'lost'])
})

test('the quote of a held contract is read at its own strike', () => {
  assert.equal(heldQuotePath('AAPL270115C00192500'), '/api/options?symbol=AAPL&expiry=2027-01-15&count=1&center=192.5')
})

test('messages inside an error object are readable', () => {
  assert.equal(responseErrorMessage(body('confirm_locked'), 423), 'Live execution is locked. No order was sent.')
  assert.equal(responseErrorMessage({ detail: {} }, 409), 'Request failed (HTTP 409).')
})

test('every ledger state has its own words, and unknown warns against sending again', () => {
  const states = ['prepared', 'void', 'dispatching', 'accepted', 'rejected', 'unknown', 'working', 'partial', 'filled', 'cancelled', 'expired']
  const labels = states.map(state => orderState(state).label)
  assert.equal(new Set(labels).size, states.length)
  assert.match(orderState('unknown').note, /do not send it again/i)
  assert.equal(orderState('unknown').tone, 'warn')
  assert.match(orderState('dispatching').note, /do not send it again/i)       // Confirm can end with it when the answer was not saved
  assert.equal(orderState(body('discarded').state).label, 'Not sent')
  assert.match(orderState('something').label, /something/)
  assert.ok(body('orders').ledger.every(row => states.includes(row.state)))
})

test('order paths take intents only', () => {
  assert.equal(orderPath('a'.repeat(32), 'confirm'), `/api/live/orders/${'a'.repeat(32)}/confirm`)
  for (const bad of ['', null, '../x', 'A'.repeat(32), ID]) assert.throws(() => orderPath(bad, 'confirm'), /order/)
})

// ---------------------------------------------------------------- orders and controls

test('cancelling entries keeps every exit, and cancelling all names the protection that goes', () => {
  const open = body('orders').open
  const entries = cancelPlan(open, 'entries'), all = cancelPlan(open, 'all')
  assert.deepEqual(entries.goes.map(row => row.role), open.filter(row => row.role === 'entry').map(row => row.role))
  assert.ok(entries.goes.length && entries.stays.length)
  assert.ok(entries.stays.some(row => row.protective))
  assert.deepEqual(entries.protective, [])
  assert.equal(all.goes.length, open.length)
  assert.deepEqual([all.stays.length, all.protective.length], [0, 1])
  assert.deepEqual(all.protective.map(row => row.ref), body('cancel_all_ask').detail.protective.map(row => row.ref))
  // An order whose purpose the backend cannot tell is left alone by "entries" and says so.
  const unclear = { ref: 'x', role: 'unclear', protective: false }
  assert.deepEqual(cancelPlan([unclear], 'entries'), { goes: [], stays: [unclear], protective: [] })
  assert.deepEqual([{ role: 'entry' }, { role: 'exit' }, { role: 'exit', protective: true }, unclear].map(roleText),
    ['Opens', 'Closes', 'Protects', 'Unclear'])
})

test('releasing the kill switch and re-arming an account are two steps', () => {
  const killed = body('killed').status, released = body('released'), [waiting] = released.accounts
  assert.deepEqual([killed.kill.on, killed.accounts[0].rearm_needed], [true, true])
  assert.deepEqual(accountRearm(killed.accounts[0], killed.kill), { wait: 'Release the kill switch first.' })
  assert.equal(orderAnswer(cause('rearm_while_killed')).message, 'The kill switch is on. Release it first.')
  // The release leaves the account blocked, and its own re-arm ends that.
  assert.deepEqual([released.kill.on, waiting.active, waiting.rearm_needed, waiting.rearm_text], [false, true, true, 'RE-ARM'])
  assert.deepEqual(accountRearm(waiting, released.kill), { wait: '' })
  assert.equal(body('account_rearmed').account, waiting.account)
  assert.equal(accountRearm(body('account_rearmed'), released.kill), null)
  // An account that is not active has nothing to re-arm yet; a read-only one never has.
  assert.equal(accountRearm(body('status_new').accounts[0], released.kill), null)
  assert.match(accountRearm({ ...waiting, active: false }, killed.kill).wait, /^Release the kill switch and activate the account first\.$/)
  assert.equal(accountRearm(body('status_retirement').accounts[0], killed.kill), null)
  const source = read('LiveEmergency.vue')
  assert.doesNotMatch(source, /releaseKill|typed\.release/)          // the release is in one place, on the Accounts page (LiveExecution)
  assert.match(source, /postJson\(path\('execution', 'rearm'\), \{ typed: typed\.rearm \}\)/)
})

test('an order that a cancel or a kill could not end is never called cancelled', () => {
  // The rows of `cancelled[]` as backend/live_execution.py builds them. With every lock closed none can be recorded.
  const row = changes => ({ ref: 'a', intent: null, side: 'BUY', symbol: 'AAPL', quantity: '5', request: 'accepted', message: '', ended: false, broker_status: 'WORKING', filled: '0', ...changes })
  const unlisted = row({ ref: null, intent: 'b', request: 'not_sent', broker_status: null, filled: null, message: 'It is not known whether Schwab has this order. Look for it at Schwab.' })
  assert.equal(cancelOutcome(row({ ended: true, broker_status: 'CANCELED' })), 'ended at the broker')
  assert.equal(cancelOutcome(unlisted), 'not cancelled')
  for (const request of ['unsent', 'refused']) assert.equal(cancelOutcome(row({ request })), 'not cancelled')
  assert.equal(cancelOutcome(row({ request: 'refused', ended: true })), 'ended at the broker')          // the broker's list decides
  assert.equal(cancelOutcome(row({})), 'still open')
  assert.equal(cancelOutcome(row({ request: 'unknown', broker_status: null })), 'not confirmed')
  assert.deepEqual(cancelRows([row({ ended: true }), unlisted]).map(item => item.ended), [false, true])
  assert.deepEqual(cancelRows(undefined), [])
  assert.match(read('LiveAnswer.vue'), /v-if="!answer\.read">The orders could not be read again/)       // never "no open orders" without a read
})

test('an account that cannot cancel says so before anything is pressed', () => {
  const [locked] = body('status_new').accounts, view = body('status_new')
  assert.equal(locked.can_cancel, false)
  assert.match(cancelBlock(locked, view), /while live execution is locked\. Cancel at the broker/)
  assert.match(cancelBlock(locked, { ...view, locked: false }), /^This account cannot cancel from here/)       // read-only, never activated
  assert.equal(cancelBlock({ ...locked, can_cancel: true }, { ...view, locked: false }), '')
  assert.equal(cancelBlock({}, view), '')
  const source = read('LiveEmergency.vue')
  for (const action of ['cancelEntries', 'askAll']) assert.match(source, new RegExp(`:disabled="!!busy \\|\\| !!blocked" @click="${action}"`))
  assert.match(source, /:disabled="haltPending\(\)" @click="pullKill\(lost\)"/)          // only another halt holds the halt back
  assert.match(source, /:disabled="liveStatus\.pulling \|\| mode === 'halt_all'" @click="pullKill\(lost, 'kill_new_risk'\)"/)
})

test('an unknown order offers only orders that can be it', () => {
  const view = body('reconcile'), [lost] = view.unknown
  assert.deepEqual(lost.resolutions, ['matched', 'not_placed'])
  assert.equal(lost.confirm_text, 'RESOLVE BUY 5 AAPL')
  assert.deepEqual(matchable(lost, view).map(row => row.ref), lost.candidates.map(row => row.ref))
  const others = matchable({ ...lost, candidates: [] }, view)
  assert.ok(others.length && others.every(row => row.symbol === 'AAPL' && row.side === 'BUY' && Number(row.quantity) === 5 && !row.intent))
  assert.deepEqual(matchable({ ...lost, candidates: [], instrument: 'MSFT' }, view), [])
  assert.equal(body('matched').state, 'working')
})

test('limits start as suggestions and are sent as text', () => {
  const [account] = body('status_new').accounts
  const form = emptyLimits(account, body('status_new').suggested_limits)
  assert.equal(form.saved, false)
  assert.deepEqual(limitsBody(form.values), { error: '', body: { max_order_notional: '1000', max_market_notional: '500', max_position_pct: '10',
    max_open_orders: 5, daily_loss_pct: '2', options_allowed: false } })
  const saved = emptyLimits(body('status_active').accounts[0], body('status_active').suggested_limits)
  assert.deepEqual([saved.saved, saved.values.max_order_notional, saved.values.options_allowed], [true, '5000', true])
  const bad = changes => limitsBody({ ...form.values, ...changes }).error
  assert.match(bad({ max_market_notional: '1001' }), /market orders/)
  assert.equal(recorded.limits_bad.status, 422)
  for (const changes of [{ max_order_notional: '' }, { max_order_notional: '0' }, { max_position_pct: '101' }, { daily_loss_pct: '0' },
    { max_open_orders: '0' }, { max_open_orders: '2.5' }, { max_open_orders: '101' }, { max_order_notional: '10000001' }]) assert.ok(bad(changes), JSON.stringify(changes))
})

test('a retirement account says why it cannot be activated', () => {
  const [account] = body('status_retirement').accounts
  assert.equal(account.orders_available, false)
  assert.match(account.reason, /Retirement accounts are read-only/)
})

// ---------------------------------------------------------------- contracts that expire today

test('the reminder starts at the backend’s time on a normal and on an early-close day', () => {
  for (const [name, alert, close, text] of [
    ['orders', '2026-12-23T15:20:00-05:00', '2026-12-23T15:30:00-05:00', '3:30 PM ET'],
    ['orders_early', '2026-12-24T12:20:00-05:00', '2026-12-24T12:30:00-05:00', '12:30 PM ET']]) {
    const rows = body(name).expiring_today.map(row => ({ ...row, account: ID, name: 'Schwab' }))
    assert.equal(rows.length, 1)
    assert.deepEqual([Date.parse(rows[0].alert_at), Date.parse(rows[0].close_before)], [Date.parse(alert), Date.parse(close)])
    assert.deepEqual(expiryAlerts(rows, Date.parse(alert) - 1), [])
    const [due] = expiryAlerts(rows, Date.parse(alert))
    assert.deepEqual([due.late, due.time], [false, text])
    assert.equal(expiryAlerts(rows, Date.parse(close))[0].late, true)
    // Dismissed before the cutoff, it comes back once when the time has passed.
    assert.deepEqual(expiryAlerts(rows, Date.parse(alert), [due.key]), [])
    const [late] = expiryAlerts(rows, Date.parse(close), [due.key])
    assert.deepEqual(expiryAlerts(rows, Date.parse(close), [due.key, late.key]), [])
  }
  assert.ok(EXPIRY_READ_MS <= 5 * 60_000)         // a position opened today is read before its 10 minutes are over
  assert.equal(easternTime('nonsense'), '—')
})

test('the 0DTE warning names the close-before time', () => {
  assert.ok(body('review_0dte').warnings.some(text => /expires today.*before 15:30 ET/.test(text)))
})

// ---------------------------------------------------------------- how the pages use it

const components = new URL('./components/', import.meta.url)
const read = name => readFileSync(new URL(name, components), 'utf8')
function liveFiles() { return readdirSync(components).filter(name => /^Live(Trade|Ticket|Orders|Reconcile|Emergency|Activation|ChartTrade|Contracts|Answer|ExpiryAlerts)\.vue$/.test(name)) }

test('an order is confirmed by one button on the ticket, one on a change, and by nothing else', () => {
  assert.equal(liveFiles().length, 10)
  const source = read('LiveTicket.vue')
  assert.equal(source.match(/orderPath\([^)]*'confirm'\)/g).length, 1)
  assert.deepEqual(source.match(/@\w+[.\w]*="confirm\b[^"]*"/g), ['@click="confirm"'])
  assert.match(source, /@keydown\.enter\.prevent/)
  assert.doesNotMatch(source, /<form|@submit|\.focus\(|addEventListener/)
  for (const name of liveFiles()) assert.doesNotMatch(read(name), /<form|@submit|addEventListener\('key/, name)
  // Changing an open order has its own review and Confirm change, under the same guards.
  const change = read('LiveOrders.vue')
  assert.equal(change.match(/orderPath\([^)]*'confirm'\)/g).length, 1)
  assert.deepEqual(change.match(/@\w+[.\w]*="confirm\w*\b[^"]*"/g), ['@click="confirmChange"'])
  assert.equal(change.match(/\bconfirmChange\b/g).length, 2)          // defined, and pressed
  assert.match(change, /data-testid="live-modify-confirm" @keydown\.enter\.prevent @click="confirmChange"/)
  assert.match(change, /<input v-model="typedWords"[^>]*@keydown\.enter\.prevent>/)
  assert.doesNotMatch(change, /<form|@submit|\.focus\(|addEventListener/)
  // Nothing else in the app confirms, liquidates or activates.
  const everywhere = readdirSync(components, { recursive: true })
    .filter(name => String(name).endsWith('.vue'))
    .map(name => [String(name), read(String(name))])
    .concat([['App.vue', readFileSync(new URL('./App.vue', import.meta.url), 'utf8')]])
  const users = pattern => everywhere.filter(([, text]) => pattern.test(text)).map(([name]) => name)
  assert.deepEqual(users(/orderPath\([^)]*'confirm'/), ['LiveOrders.vue', 'LiveTicket.vue'])
  assert.deepEqual(users(/'liquidate', 'confirm'/), ['LiveEmergency.vue'])
  assert.deepEqual(users(/'execution', 'activate'/), ['LiveActivation.vue'])
})

test('the live ticket shares no paper order path or component', () => {
  for (const name of liveFiles()) assert.doesNotMatch(read(name), /\/api\/paper|OrderTicket|PaperAccount|openPopoutWindow|sendTicket/, name)
})

// ---------------------------------------------------------------- Prompt 94: two kill modes, GTC and changing an open order

test('a kill that only stops new risk says that automated exits still run', () => {
  const title = (result, mode) => killAnswers({ notes: [], accounts: [], ...result }, [], mode)[0].title
  assert.match(title({}, 'kill_new_risk'), /stop new risk\. No new buy order can be sent\. Broker stops stay, and automated exits still run/)
  assert.match(title({ status: { kill: { on: true, mode: 'halt_all' } } }, undefined), /automation has stopped/)
  assert.match(title({ status: { kill: { on: true, mode: 'kill_new_risk' } } }, undefined), /automated exits still run/)
  assert.match(title({}, undefined), /automation has stopped/)          // no mode named: the stricter words
})

test('only a sale that rests can be good till cancelled', () => {
  const sell = changes => build({ side: 'sell', quantity: '1', stop: '180.00', tif: 'gtc', ...changes }, { positions: [{ instrument: 'AAPL', quantity: '5', free_to_sell: '5' }] }).body.time_in_force
  assert.deepEqual([sell({ type: 'limit' }), sell({ type: 'stop' }), sell({ type: 'stop_limit', limit: '179.00' }), sell({ type: 'market' })], ['gtc', 'gtc', 'gtc', 'day'])
  assert.equal(build({ tif: 'gtc' }).body.time_in_force, 'day')          // a buy
  assert.equal(newTicket('AAPL').tif, 'day')
})

test('a change starts from the unfilled part of the order and is checked like a ticket', () => {
  const account = { provider: 'schwab' }, row = { ref: '1'.repeat(64), side: 'SELL', symbol: 'AAPL', quantity: '10', remaining: '6', order_type: 'STOP', stop_price: '180', duration: 'GOOD_TILL_CANCEL' }
  assert.equal(canModify(row, account), true)
  for (const [other, who] of [[{ ...row, ref: null }, account], [{ ...row, legs: [{}, {}] }, account], [row, { provider: 'webull' }]]) assert.equal(canModify(other, who), false)
  assert.deepEqual(modifyDraft(row), { quantity: '6', type: 'stop', limit: '', stop: '180', tif: 'gtc' })
  assert.deepEqual(modifyBody(row, modifyDraft(row)), { error: '', body: { quantity: 6, order_type: 'stop', time_in_force: 'gtc', stop_price: '180' } })
  const change = changes => modifyBody(row, { ...modifyDraft(row), ...changes })
  assert.deepEqual(change({ type: 'market' }).body, { quantity: 6, order_type: 'market', time_in_force: 'day' })
  assert.match(change({ quantity: '1.5' }).error, /whole number/)
  assert.match(change({ stop: '' }).error, /stop price/)
  assert.match(change({ type: 'stop_limit', limit: '181' }).error, /must not be above/)
  const buy = { ...row, side: 'BUY', order_type: 'LIMIT', limit_price: '190', duration: 'DAY' }
  assert.equal(modifyBody(buy, { ...modifyDraft(buy), tif: 'gtc' }).body.time_in_force, 'day')
  assert.match(modifyBody(buy, { ...modifyDraft(buy), type: 'stop', stop: '1' }).error, /order type/)          // a buy has no stop
  assert.match(modifyBody(buy, { ...modifyDraft(buy), type: 'market' }, { session: 'ATH' }).error, /regular hours/)
})

test('a LIVE notification says one of three fixed sentences, and nothing of the alert', () => {
  assert.equal(alertBody('5 SPY have no stop. 125.50 USD at risk, Schwab ••1111.'), 'Unprotected live position — check Bullward')
  assert.equal(alertBody('BUY 3 AAPL has an unknown outcome.'), 'Live order needs resolution — check Bullward')
  assert.equal(alertBody('TSLA: $1,234.50 lost, the daily limit is reached.'), 'Live automation alert — check Bullward')
})
