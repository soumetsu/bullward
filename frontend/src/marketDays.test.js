import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  MARKET_DAYS_URL, countdown, marketClock, marketDate, marketDays, readNotices, readSessions, refreshMarketDays,
} from './marketDays.js'

const early = { day: '2026-12-24', text: 'Market closes early today at 1:00 PM ET (Christmas Eve).' }
const MORNING = Date.parse('2026-12-24T15:00:00Z')

test('only readable notices are kept', () => {
  assert.deepEqual(readNotices({ notices: [early, null, { day: '2026-12-25', text: '' }, { text: 'x' }, { ...early, kind: 'early' }] }),
    [early, early])
  for (const answer of [null, undefined, {}, { notices: {} }, 'text']) assert.deepEqual(readNotices(answer), [])
})

test('the market date is the one in New York', () => {
  assert.equal(marketDate(Date.parse('2026-12-25T03:00:00Z')), '2026-12-24')
  assert.equal(marketDate(Date.parse('2026-12-25T06:00:00Z')), '2026-12-25')
})

test('a failed read keeps the notices of the same day only', async () => {
  const asked = []
  await refreshMarketDays(async url => { asked.push(url); return { notices: [early] } }, MORNING)
  assert.deepEqual(asked, [MARKET_DAYS_URL])
  assert.deepEqual({ ...marketDays.notices[0] }, early)
  const down = async () => { throw new Error('down') }
  await refreshMarketDays(down, MORNING + 3600_000)
  assert.equal(marketDays.notices.length, 1)
  await refreshMarketDays(down, MORNING + 86_400_000)
  assert.equal(marketDays.notices.length, 0)
})

const at = text => Date.parse(text)
const EVE = [at('2026-12-24T14:30:00Z'), at('2026-12-24T18:00:00Z')], MONDAY = [at('2026-12-28T14:30:00Z'), at('2026-12-28T21:00:00Z')]

test('only readable sessions are kept', () => {
  assert.deepEqual(readSessions({ sessions: [EVE, null, [1], [2, 1], ['a', 'b'], [1, Infinity], MONDAY] }), [EVE, MONDAY])
  for (const answer of [null, undefined, {}, { sessions: 'x' }]) assert.deepEqual(readSessions(answer), [])
})

test('the countdown shows days, hours or the last minutes', () => {
  const minute = 60_000, hour = 60 * minute
  assert.equal(countdown(63 * hour + 59 * minute), '2d 15h')
  assert.equal(countdown(24 * hour), '1d 0h')
  assert.equal(countdown(2 * hour + 5 * minute + 30_000), '2h 05m')
  assert.equal(countdown(hour), '1h 00m')
  assert.equal(countdown(5 * minute + 3000), '5m 03s')
  assert.equal(countdown(400), '0m 01s')
  assert.equal(countdown(-5), '0m 00s')
})

test('the clock counts to the close, then to the next open, without a new read', () => {
  const plan = { sessions: [EVE, MONDAY], ahead: 0 }
  assert.deepEqual(marketClock(plan, at('2026-12-24T13:00:00Z')), { open: false, text: 'Opens 9:30 AM ET · in 1h 30m' })
  assert.deepEqual(marketClock(plan, EVE[0]), { open: true, text: 'Closes 1:00 PM ET · in 3h 30m' })
  assert.deepEqual(marketClock(plan, EVE[1] - 1000), { open: true, text: 'Closes 1:00 PM ET · in 0m 01s' })
  assert.deepEqual(marketClock(plan, EVE[1]), { open: false, text: 'Opens Mon 9:30 AM ET · in 3d 20h' })
  assert.equal(marketClock(plan, MONDAY[0]).open, true)
  assert.equal(marketClock(plan, MONDAY[1]), null)
  assert.equal(marketClock({ sessions: [], ahead: 0 }, EVE[0]), null)
})

test('the clock uses the time of the server', async () => {
  const wrong = Date.now() + 7_200_000
  await refreshMarketDays(async () => ({ notices: [], sessions: [EVE, MONDAY], now: wrong }), MORNING)
  assert.ok(Math.abs(marketDays.ahead - 7_200_000) < 2000)
  assert.equal(marketClock({ ...marketDays, ahead: 7_200_000 }, EVE[0] - 7_200_000).open, true)
  await refreshMarketDays(async () => { throw new Error('down') }, MORNING + 86_400_000)
  assert.deepEqual(marketDays.sessions.map(row => [...row]), [EVE, MONDAY])       // still true after a failed read
  await refreshMarketDays(async () => ({ notices: [] }), MORNING)
  assert.deepEqual([marketDays.sessions.length, marketDays.ahead], [0, 0])        // an older server
})
