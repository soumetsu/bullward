import { test } from 'node:test'
import assert from 'node:assert/strict'
import { MARKET_DAYS_URL, marketDate, marketDays, readNotices, refreshMarketDays } from './marketDays.js'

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
