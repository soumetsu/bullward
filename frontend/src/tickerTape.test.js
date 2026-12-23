import { test } from 'node:test'
import assert from 'node:assert/strict'
import { TAPE_MAX_SYMBOLS, staleLabel, tapeEntry, tapeSource, tapeSymbols } from './tickerTape.js'

test('tapeSymbols keeps defaults first, adds stock holdings, drops options and junk', () => {
  const symbols = tapeSymbols([
    { symbol: 'pltr' }, { symbol: 'AAPL' }, { symbol: 'AAPL261218C00330000', instrument: 'OPTION' }, { symbol: 'bad ticker' }, null,
  ], ['SPY', 'AAPL'])
  assert.deepEqual(symbols, ['SPY', 'AAPL', 'PLTR'])
})

test('tapeSymbols caps the list', () => {
  const many = Array.from({ length: 60 }, (_, index) => ({ symbol: 'A' + index }))
  assert.equal(tapeSymbols(many, []).length, TAPE_MAX_SYMBOLS)
})

test('tapeEntry formats up, down and missing values honestly', () => {
  assert.deepEqual(tapeEntry({ symbol: 'AAPL', last: 328.51, change: 1.94, percent: 0.594 }), {
    symbol: 'AAPL', price: '328.51', change: '+1.94', percent: '+0.59%', arrow: '▲', direction: 'up', delayed: false,
  })
  const down = tapeEntry({ symbol: 'TSLA', last: 1234.5, change: -3.2, percent: -0.26, delayed: true })
  assert.equal(down.price, '1,234.50')
  assert.equal(down.change, '−3.20')
  assert.equal(down.direction, 'down')
  assert.equal(down.delayed, true)
  const missing = tapeEntry({ symbol: 'XYZ', last: null, change: null })
  assert.equal(missing.price, '—')
  assert.equal(missing.change, '')
  assert.equal(missing.direction, 'flat')
  assert.equal(tapeEntry({ symbol: 'P', last: 0.4567 }).price, '0.4567')
})

test('tapeSource names the feed and flags delays', () => {
  assert.equal(tapeSource([]), 'No quotes')
  assert.equal(tapeSource([{ source: 'schwab' }]), 'Schwab')
  assert.equal(tapeSource([{ source: 'schwab' }, { source: 'webull' }]), 'Schwab + Webull')
  assert.equal(tapeSource([{ source: 'webull', delayed: true }]), 'Webull · delayed')
})

test('staleLabel states the age of retained quotes after a failed refresh', () => {
  const now = 1_800_000_000_000
  assert.equal(staleLabel(now - 45_000, now), 'Stale · 45s')
  assert.equal(staleLabel(now - 180_000, now), 'Stale · 3m')
  assert.equal(staleLabel(now - (2 * 3600 + 5 * 60) * 1000, now), 'Stale · 2h 5m')
  assert.equal(staleLabel(0, now), 'Stale')
})
