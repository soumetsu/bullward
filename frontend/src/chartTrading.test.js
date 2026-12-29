import assert from 'node:assert/strict'
import test from 'node:test'
import { closeBody, expectedOrder, moveBody, orderNotice, placeBody, priceText, sameOrder, validShares } from './chartTrading.js'

const spec = { book: 'b1', symbol: 'SPY', side: 'buy', orderType: 'limit', price: 507.454, quantity: '5', hours: 'extended', requestId: 'r1' }

test('a chart order becomes a paper order body with a rounded price and allowed hours', () => {
  assert.deepEqual(placeBody(spec), {
    error: '',
    body: { request_id: 'r1', book: 'b1', symbol: 'SPY', action: 'buy', quantity: 5, order_type: 'limit', trigger_price: '507.45', hours: 'extended' },
  })
  assert.equal(placeBody({ ...spec, orderType: 'stop' }).body.hours, 'regular', 'stop orders are regular hours only')
  assert.equal(placeBody({ ...spec, hours: 'whenever' }).body.hours, 'regular')
})

test('chart orders need a paper book and refuse bad tickers, sizes, prices and order types', () => {
  assert.equal(placeBody({ ...spec, book: 'live' }).body.book, 'live', "'live' is the Default paper portfolio's id")
  assert.match(placeBody({ ...spec, book: null }).error, /paper portfolios only/)
  assert.match(placeBody({ ...spec, symbol: 'spy; drop' }).error, /single stock ticker/)
  assert.match(placeBody({ ...spec, quantity: '0' }).error, /whole number/)
  assert.match(placeBody({ ...spec, quantity: '2.5' }).error, /whole number/)
  assert.match(placeBody({ ...spec, quantity: '2000000' }).error, /whole number/)
  assert.match(placeBody({ ...spec, price: 0 }).error, /above zero/)
  assert.match(placeBody({ ...spec, price: '0.0049' }).error, /above zero/, 'the rounded price that is sent must be above zero')
  assert.match(placeBody({ ...spec, price: 2e9 }).error, /above zero/)
  assert.match(placeBody({ ...spec, orderType: 'market' }).error, /limit or stop/)
  assert.match(placeBody({ ...spec, side: 'close' }).error, /limit or stop/)
  assert.equal(validShares(' 12 '), 12)
  assert.equal(priceText('99.999'), '100.00')
})

test('moving an order changes only its price, and only for your own working orders', () => {
  const order = { id: 7, manual: true, status: 'pending', quantity: 5, order_type: 'limit', trigger_price: '190', hours: 'regular' }
  assert.deepEqual(moveBody('b1', order, 188.456), { error: '', body: { book: 'b1', trigger_price: '188.46',
    expected: { quantity: 5, order_type: 'limit', trigger_price: '190', hours: 'regular' } } })
  assert.match(moveBody('b1', order, 190).error, /Change something/)
  assert.match(moveBody('b1', order, 190.001).error, /Change something/)
  assert.match(moveBody('b1', { ...order, manual: false }, 188).error, /your own working orders/)
  assert.match(moveBody('b1', { ...order, status: 'filled' }, 188).error, /your own working orders/)
})

test('order results read as plain sentences', () => {
  assert.equal(orderNotice({ id: 3, status: 'pending', trigger_price: '101.5' }), 'Paper order #3 is working at 101.50.')
  assert.equal(orderNotice({ id: 3, status: 'filled', price: '100' }), 'Paper order #3 filled at 100.00.')
  assert.equal(orderNotice({ id: 3, status: 'rejected', reason: 'Not enough cash' }), 'Paper order #3 was rejected: Not enough cash.')
  assert.equal(orderNotice(null, 'Sent.'), 'Sent.')
})

test('closing from the chart sells exactly the confirmed shares, never "close all"', () => {
  assert.deepEqual(closeBody({ book: 'b1', symbol: 'SPY', shares: 15, requestId: 'r2' }),
    { error: '', body: { request_id: 'r2', book: 'b1', symbol: 'SPY', action: 'sell', quantity: 15, order_type: 'market', keep_automation: true } })
  assert.match(closeBody({ book: 'b1', symbol: 'SPY', shares: 0, requestId: 'r2' }).error, /no shares/)
  assert.match(closeBody({ book: null, symbol: 'SPY', shares: 5, requestId: 'r2' }).error, /paper portfolios only/)
})

test('a confirmed order must still match the working order before it is changed', () => {
  const order = { id: 7, status: 'pending', side: 'buy', order_type: 'limit', quantity: 5, trigger_price: '190' }
  assert.equal(sameOrder(order, { ...order, trigger_price: '190.00' }), true)
  assert.equal(sameOrder(order, { ...order, order_type: 'stop' }), false)
  assert.equal(sameOrder(order, { ...order, quantity: 6 }), false)
  assert.equal(sameOrder(order, { ...order, status: 'filled' }), false)
  assert.equal(sameOrder(order, undefined), false)
})

test('changes carry the order as the user confirmed it, so the server can refuse a stale view', () => {
  assert.deepEqual(expectedOrder({ quantity: '3', order_type: 'stop', trigger_price: 470, hours: null }),
    { quantity: 3, order_type: 'stop', trigger_price: '470', hours: null })
})
