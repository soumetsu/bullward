import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { contractParts, expiryLabel } from './contractLabel.js'
import { ORDER_HOURS, hoursFor, hoursLabel, hoursNote, marketNote } from './orderHours.js'

const text = (...args) => hoursNote(...args).text
const offer = (...args) => hoursNote(...args).offer?.id ?? null

test('the choices match what the backend accepts', () => {
  const backend = readFileSync(new URL('../../backend/order_hours.py', import.meta.url), 'utf8')
  assert.match(backend, new RegExp(`= ${ORDER_HOURS.map(item => `"${item.id}"`).join(', ')}\n`))
  for (const { id, phases } of ORDER_HOURS) {
    const name = { regular: 'REGULAR', extended: 'EXTENDED', all_day: 'ALL_DAY' }[id]
    const sessions = new RegExp(`${name}: \\(([^)]*)\\)`).exec(backend)[1].match(/[A-Z]+/g)
    assert.deepEqual([...phases].sort(), sessions.sort(), id)
  }
})

test('an order whose hours do not trade now says that it waits and offers the hours that do', () => {
  assert.equal(offer('regular', 'PRE'), 'extended')
  assert.equal(offer('regular', 'ATH'), 'extended')
  assert.equal(offer('regular', 'OVN'), 'all_day')
  assert.equal(offer('extended', 'OVN'), 'all_day')
  assert.match(text('regular', 'ATH'), /after hours now\. This order waits for the next regular session\.$/)
  assert.match(text('extended', 'OVN'), /overnight session now\. This order waits for the next premarket at 4 AM ET\.$/)
  for (const { id } of ORDER_HOURS) {
    assert.match(text(id, 'closed'), /market is closed now\. This order waits for/)
    assert.equal(offer(id, 'closed'), null, 'nothing trades then')
  }
  assert.match(text('all_day', 'closed'), /waits for the first new trade, usually after 3 AM ET on a trading day\.$/)
  assert.match(text('all_day', 'closed', true), /waits for the next trading day, which starts at 8 PM ET the evening before\.$/)
})

test('hours that trade now say what is different, and regular trading says nothing', () => {
  for (const { id } of ORDER_HOURS) for (const phase of ['RTH', undefined, 'unknown']) assert.deepEqual(hoursNote(id, phase), { text: '', offer: null })
  for (const id of ['extended', 'all_day']) for (const phase of ['PRE', 'ATH']) {
    assert.match(text(id, phase), /Spreads are wider/)
    assert.equal(offer(id, phase), null)
  }
  assert.match(text('all_day', 'OVN'), /no overnight prices.*A simulated order waits for the first new trade/)
  assert.match(text('all_day', 'OVN', true), /no overnight prices.*Check the price in Webull/)
})

test('a market order says that it waits, and which limit order trades instead', () => {
  assert.deepEqual(['RTH', undefined, 'unknown'].map(phase => marketNote(phase)), Array(3).fill({ text: '', offer: null }))
  assert.deepEqual(['PRE', 'ATH', 'OVN', 'closed'].map(phase => marketNote(phase).offer.id), ['extended', 'extended', 'all_day', 'extended'])
  assert.match(marketNote('closed').text, /^The market is closed now\. A market order fills in regular hours only/)
  assert.deepEqual([marketNote('PRE', true).offer, /A stop order works in regular hours only/.test(marketNote('PRE', true).text)], [null, true])
  assert.deepEqual(['RTH', 'PRE', 'ATH', 'OVN', 'closed', undefined].map(hoursFor), ['regular', 'extended', 'extended', 'all_day', 'regular', 'regular'])
})

test('names of hours, also of an order that Webull works at night only', () => {
  assert.deepEqual(['regular', 'extended', 'all_day', 'overnight', null, 'x'].map(hoursLabel), ['Regular hours', 'Extended hours', '24 hours', 'Overnight only', '', ''])
})

test('an expiration date reads as a day and its days to expiration in New York', () => {
  const evening = new Date('2026-12-25T03:00:00Z')        // still Thursday, December 24 in New York
  assert.deepEqual(expiryLabel('2026-12-31', evening), { day: 'Thu, Dec 31, 2026', dte: '7 DTE' })
  assert.deepEqual(['2026-12-24', '2026-12-25', '2026-12-23', '2028-01-21'].map(date => expiryLabel(date, evening).dte), ['0 DTE', '1 DTE', 'Expired', '393 DTE'])
  assert.equal(expiryLabel('2026-03-09', new Date('2026-03-08T04:30:00Z')).dte, '2 DTE', 'the clock change adds no day')
  assert.deepEqual(expiryLabel('soon', evening), { day: 'soon', dte: '' })
  assert.equal(contractParts('SPY261231C00740000', evening).days, 7)
})
