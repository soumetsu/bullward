import test from 'node:test'
import assert from 'node:assert/strict'
import { contractParts } from './contractLabel.js'
import { positionRow, sessionSummary, sparkline, tapeTrade } from './quoteView.js'

const regular = { price: 155.07, previous: 137.5, time: Date.parse('2026-12-18T21:00:00Z') }
const trade = { source: 'schwab', last: 151.04, time: Date.parse('2026-12-21T03:44:04Z') }
const extended = tapeTrade(regular, trade, 'OVN')
const quote = { ...regular, extended, '1W': 150, points: [150, 151, 153] }
const position = { gain: '22', basis: '100', price: '109' }

test('regular price and day change stay distinct from the later session', () => {
  const row = positionRow(position, quote, 'Day', 'OVN')
  assert.equal(row.regular.changeText, '+$17.57 (+12.78%)')
  assert.equal(row.price, 155.07)
  assert.equal(row.extended.label, 'Overnight')
  assert.equal(row.extended.changeText, '-$4.03 (-2.60%)')
  assert.equal(positionRow(position, quote, 'Extended', 'OVN').price, 151.04)
  assert.equal(sessionSummary(extended, 'RTH'), null)
  assert.equal(tapeTrade(regular, trade, 'RTH'), null)
  assert.equal(tapeTrade(regular, { ...trade, time: regular.time }, 'ATH'), null)
  assert.equal(sessionSummary({ ...extended, session: 'PRE' }, 'PRE').label, 'Premarket')
  assert.equal(sessionSummary({ ...extended, session: 'ATH' }, 'closed').label, 'After hours')
})

test('range changes use only the requested basis and never substitute a daily move', () => {
  assert.equal(positionRow(position, quote, '1W').percent.toFixed(2), '3.38')
  assert.equal(positionRow(position, quote, '1M').percent, null)
  assert.equal(positionRow(position, quote, 'Total P&L').percent, 22)
  assert.equal(positionRow({ gain: '0' }, null, 'Total P&L').price, 0)
  assert.equal(positionRow({ gain: '0' }, null, 'Total P&L').percent, null)
  assert.equal(positionRow(position, null, 'Extended').price, null)
  assert.equal(positionRow(position, null, 'Day').price, 109)
  assert.equal(sparkline([10, 10], 10).baseline, 15)
})

test('contracts keep root, date, strike, right and Eastern calendar days to expiration', () => {
  const now = new Date('2026-12-21T02:00:00Z')
  const call = contractParts('SPY   261221C00730500', now)
  assert.equal(call.symbol, 'SPY')
  assert.equal(call.date, '12/21')
  assert.equal(call.strike, 730.5)
  assert.equal(call.days, 1)
  assert.equal(call.type, 'Call')
  assert.equal(contractParts('SPY270115P00700000', now).date, '01/15/2027')
  assert.equal(contractParts('SPY261220P00700000', now).days, 0)
  assert.equal(contractParts('SPY', now), null)
})
