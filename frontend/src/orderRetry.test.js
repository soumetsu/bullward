import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import {
  dropRetry, forgetTicket, keepRetry, orderRefused, RETRY_MS, retryKey, savedRetry, sendTicket, TICKET_RETRY_MS,
  ticketStorage, unansweredTickets,
} from './orderRetry.js'

function memory() {
  const values = new Map()
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key),
    key: index => [...values.keys()][index] ?? null, get length() { return values.size } }
}
const payload = { request_id: 'one', book: 'b1', symbol: 'SPY', action: 'buy', quantity: 1 }

test('an unanswered order keeps its request ID across a reload, for its own book and symbol only', () => {
  const storage = memory()
  keepRetry(storage, payload, 1000)
  assert.deepEqual(savedRetry(storage, 'b1', 'SPY', 2000), payload)
  assert.equal(savedRetry(storage, 'b2', 'SPY', 2000), null)
  assert.equal(savedRetry(storage, 'b1', 'QQQ', 2000), null)
  dropRetry(storage, 'b1', 'SPY')
  assert.equal(savedRetry(storage, 'b1', 'SPY', 2000), null)
})

test('an old, damaged or unavailable record is ignored', () => {
  const storage = memory()
  keepRetry(storage, payload, 1000)
  assert.equal(savedRetry(storage, 'b1', 'SPY', 1000 + RETRY_MS), null)
  assert.equal(storage.getItem(retryKey('b1', 'SPY')), null)
  storage.setItem(retryKey('b1', 'SPY'), '{')
  assert.equal(savedRetry(storage, 'b1', 'SPY'), null)
  keepRetry({ setItem() { throw new Error('full') } }, payload)
  assert.equal(savedRetry(undefined, 'b1', 'SPY'), null)
})

test('only an answer that took no order releases the request ID', () => {
  assert.deepEqual([400, 401, 409, 422].map(status => orderRefused(status)), [true, true, true, true])
  assert.deepEqual([undefined, 408, 425, 429, 500, 503].map(status => orderRefused(status)), Array(6).fill(false))
  assert.deepEqual([400, 401, 403].map(status => orderRefused(status, true)), [true, false, false])
})

const order = { book: 'b1', code: 'SPY261222C00600000', option: true, side: 'BUY', quantity: 1, limit: '2.10' }

/** A server that fills each new request ID once. `lose` drops the reply after the fill. */
function broker() {
  const fills = new Map()
  const post = async request => {
    const known = fills.has(request.request_id)
    if (!known) fills.set(request.request_id, request)
    if (post.lose) throw new Error('Backend unavailable')
    return { status: post.status ?? 'filled', known }
  }
  return Object.assign(post, { fills })
}
const ids = () => { let n = 0; return () => 'id' + ++n }

test('a filled ticket with a lost reply is not bought again after a reload', async () => {
  const storage = memory(), post = broker(), newId = ids()
  post.lose = true
  await assert.rejects(sendTicket(storage, order, post, { now: 1000, newId }))
  post.lose = false
  // A reload keeps only the storage. The price field may come back as a number.
  assert.deepEqual(unansweredTickets(storage, 'b1', 2000).map(row => row.request_id), ['id1'])
  const answer = await sendTicket(storage, { ...order, limit: 2.1 }, post, { now: 2000, newId })
  assert.deepEqual([answer.known, post.fills.size], [true, 1])
  assert.deepEqual(unansweredTickets(storage, 'b1', 2000), [])
  await sendTicket(storage, order, post, { now: 3000, newId })
  assert.equal(post.fills.size, 2)      // a settled order may be placed again on purpose
})

test('another order in between keeps the first unanswered request ID', async () => {
  const storage = memory(), post = broker(), newId = ids()
  post.lose = true
  await assert.rejects(sendTicket(storage, order, post, { now: 1000, newId }))
  post.lose = false
  for (const other of [{ limit: '2.20' }, { quantity: 2 }, { side: 'SELL' }, { book: 'b2' }]) {
    await sendTicket(storage, { ...order, ...other }, post, { now: 2000, newId })
  }
  const answer = await sendTicket(storage, order, post, { now: 3000, newId })
  assert.deepEqual([answer.known, post.fills.size], [true, 5])
  assert.deepEqual(unansweredTickets(storage, 'b2', 3000), [])
})

test('the trading hours belong to the order, and a record from before them keeps its ID', async () => {
  const storage = memory(), post = broker(), newId = ids()
  post.lose = true
  await assert.rejects(sendTicket(storage, order, post, { now: 1000, newId }))
  await assert.rejects(sendTicket(storage, { ...order, hours: 'extended' }, post, { now: 1000, newId }))
  post.lose = false
  assert.deepEqual(unansweredTickets(storage, 'b1', 2000).map(row => [row.request_id, row.hours]), [['id1', undefined], ['id2', 'extended']])
  await sendTicket(storage, { ...order, hours: 'regular' }, post, { now: 2000, newId })
  assert.deepEqual(unansweredTickets(storage, 'b1', 2000).map(row => row.request_id), ['id2'])
  await sendTicket(storage, { ...order, hours: 'extended' }, post, { now: 2000, newId })
  assert.equal(post.fills.size, 2)
})

test('an unconfirmed answer or a refused sign-in keeps the ID and a clear refusal drops it', async () => {
  const storage = memory(), post = broker(), newId = ids()
  const refuse = status => async () => { throw Object.assign(new Error('no'), { status }) }
  for (const status of ['unconfirmed', 'uncertain']) {
    post.status = status
    await sendTicket(storage, order, post, { now: 1000, newId })
    assert.equal(unansweredTickets(storage, 'b1', 1000)[0].request_id, 'id1')
  }
  await assert.rejects(sendTicket(storage, order, refuse(401), { now: 1000, newId }))
  assert.equal(unansweredTickets(storage, 'b1', 1000)[0].request_id, 'id1')
  await assert.rejects(sendTicket(storage, order, refuse(422), { now: 1000, newId }))
  assert.deepEqual(unansweredTickets(storage, 'b1', 1000), [])
})

test('ticket records expire, can be dismissed and survive blocked storage in memory', async () => {
  const lost = async () => { throw new Error('offline') }
  const storage = memory()
  storage.setItem('bullward-ticket-retry:broken', '{')
  await assert.rejects(sendTicket(storage, order, lost, { now: 1000 }))
  forgetTicket(storage, unansweredTickets(storage, 'b1', 1000)[0])
  assert.equal(storage.length, 0)
  await assert.rejects(sendTicket(storage, order, lost, { now: 1000 }))
  assert.deepEqual(unansweredTickets(storage, 'b1', 1000 + TICKET_RETRY_MS), [])
  const blocked = ticketStorage(() => { throw new Error('blocked') })
  await assert.rejects(sendTicket(blocked, order, lost, { now: 1000 }))
  assert.equal(unansweredTickets(ticketStorage(() => null), 'b1', 1000).length, 1)
})

test('the stock ticket saves the request before sending it and restores it on load', () => {
  const source = readFileSync(new URL('./components/PaperAccount.vue', import.meta.url), 'utf8')
  assert.ok(source.indexOf('keepRetry(sessionStorage, payload)') < source.indexOf("postJson('/api/paper/orders', payload)"))
  assert.match(source, /if \(orderRefused\(cause\.status, repeated\)\) clearRetry\(\)/)
  assert.match(source, /retry\.value = savedRetry\(sessionStorage, props\.book, props\.symbol\)/)
})
