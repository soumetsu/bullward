import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DASHBOARD_MARKET_LIMIT, defaultMarketKeys, normalizeMarketKeys, parseMarketKey,
  parseStockDraft, portfolioMarketKey, stockMarketKey,
} from './dashboardMarkets.js'

test('dashboard market choices normalize, deduplicate and cap saved preferences', () => {
  const oversized = ['stock:SPY', 'stock:SPY', 'bad', 'portfolio:live', 'portfolio:00000000-0000-4000-8000-000000000001',
    ...Array.from({ length: 20 }, (_, i) => `stock:T${i}`)]
  const result = normalizeMarketKeys(oversized)
  assert.deepEqual(result.slice(0, 3), ['stock:SPY', 'portfolio:live', 'portfolio:00000000-0000-4000-8000-000000000001'])
  assert.equal(result.length, DASHBOARD_MARKET_LIMIT)
  assert.deepEqual(normalizeMarketKeys(null), defaultMarketKeys())
})

test('dashboard market helpers distinguish stocks and portfolios including built-in live book', () => {
  assert.equal(stockMarketKey(' aapl '), 'stock:AAPL')
  assert.equal(portfolioMarketKey('live'), 'portfolio:live')
  assert.deepEqual(parseMarketKey('stock:QQQ'), { type: 'stock', id: 'QQQ' })
  assert.deepEqual(parseMarketKey('portfolio:live'), { type: 'portfolio', id: 'live' })
  assert.deepEqual(parseMarketKey('portfolio:abc-123'), { type: 'portfolio', id: 'abc-123' })
  assert.equal(parseMarketKey('portfolio:../../etc'), null)
  assert.deepEqual(parseStockDraft('apple, AAPL; msft\nMSFT bad!'), ['APPLE', 'AAPL', 'MSFT'])
})
