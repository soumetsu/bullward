import assert from 'node:assert/strict'
import test from 'node:test'

import {
  announceWatchlists,
  buildWatchlistRows,
  chunkSymbols,
  dayMovers,
  filterAndSortWatchlistRows,
  hasHoldings,
  onWatchlists,
  summarizeWatchlist,
  watchlistSymbolUrl,
  watchlistToCsv,
} from './watchlists.js'

test('chunkSymbols deduplicates, uppercases, and splits batches cleanly', () => {
  const chunks = chunkSymbols(['aapl', 'SPY', 'AAPL', 'gld', 'slv'], 2)
  assert.deepEqual(chunks, [['AAPL', 'SPY'], ['GLD', 'SLV']])
})

test('buildWatchlistRows enriches CSV rows with live quotes, avgCost, weights, and fallback cleanly', () => {
  const stored = [
    { symbol: 'AVGO', shares: '10', price: '300', value: '3000', basis: '2800', gain: '200' },
    { symbol: 'GLD', shares: '20', price: '200', value: '4000', gain: '-100' }, // basis inferred as 4100
    { symbol: 'SLV' }, // watch-only symbol
  ]
  const quotes = {
    AVGO: { symbol: 'AVGO', last: 320, previous: 310, change: 10, percent: 3.2258, source: 'schwab' },
    SLV: { symbol: 'SLV', last: 31.5, previous: 32, change: -0.5, percent: -1.5625, source: 'webull' },
  }

  const liveRows = buildWatchlistRows(stored, quotes, { useLive: true })
  const bySym = Object.fromEntries(liveRows.map(r => [r.symbol, r]))

  // AVGO uses live price $320 -> marketValue $3,200, basis $2,800, totalGain +$400, dayDollarChange +$100.
  assert.equal(bySym.AVGO.effectivePrice, 320)
  assert.equal(bySym.AVGO.priceMode, 'live')
  assert.equal(bySym.AVGO.avgCost, 280)
  assert.equal(bySym.AVGO.marketValue, 3200)
  assert.equal(bySym.AVGO.totalGain, 400)
  assert.equal(bySym.AVGO.dayDollarChange, 100)

  // GLD has no live quote -> cleanly falls back to CSV snapshot ($200, $4,000, -$100, basis $4,100).
  assert.equal(bySym.GLD.effectivePrice, 200)
  assert.equal(bySym.GLD.priceMode, 'csv')
  assert.equal(bySym.GLD.basis, 4100)
  assert.equal(bySym.GLD.avgCost, 205)
  assert.equal(bySym.GLD.totalGain, -100)

  // Weights sum to 100% across rows with marketValue (3200 + 4000 = 7200).
  assert.ok(Math.abs(bySym.AVGO.weightPct + bySym.GLD.weightPct - 100) < 1e-6)
  assert.equal(bySym.SLV.weightPct, null)
  assert.equal(bySym.SLV.effectivePrice, 31.5)

  // Toggle useLive: false -> returns pure CSV snapshot values.
  const csvRows = buildWatchlistRows(stored, quotes, { useLive: false })
  const avgoCsv = csvRows.find(r => r.symbol === 'AVGO')
  assert.equal(avgoCsv.effectivePrice, 300)
  assert.equal(avgoCsv.priceMode, 'csv')
  assert.equal(avgoCsv.totalGain, 200)
})

test('summarizeWatchlist, filterAndSortWatchlistRows, and watchlistToCsv compute KPIs and exports', () => {
  const rows = buildWatchlistRows(
    [
      { symbol: 'AVGO', shares: 10, price: 300, value: 3000, basis: 2800, gain: 200 },
      { symbol: 'GLD', shares: 20, price: 200, value: 4000, basis: 4100, gain: -100 },
      { symbol: 'SLV' },
    ],
    {
      AVGO: { symbol: 'AVGO', last: 320, previous: 310, change: 10, percent: 3.23, source: 'schwab' },
      GLD: { symbol: 'GLD', last: 195, previous: 200, change: -5, percent: -2.5, source: 'schwab' },
    },
  )

  const kpi = summarizeWatchlist(rows)
  assert.equal(kpi.symbolCount, 3)
  assert.equal(kpi.heldCount, 2)
  assert.equal(kpi.liveCount, 2)
  assert.equal(kpi.totalValue, 7100)
  assert.equal(kpi.totalBasis, 6900)
  assert.equal(kpi.totalGain, 200)
  assert.equal(kpi.totalDayChange, 0) // +100 on AVGO, -100 on GLD
  assert.equal(kpi.gainers, 1)
  assert.equal(kpi.losers, 1)
  assert.equal(kpi.topHolding.symbol, 'GLD')
  assert.equal(kpi.bestDay.symbol, 'AVGO')
  assert.equal(kpi.worstDay.symbol, 'GLD')

  const gainers = filterAndSortWatchlistRows(rows, { filter: 'gainers' })
  assert.deepEqual(gainers.map(r => r.symbol), ['AVGO'])

  const sortedByWeight = filterAndSortWatchlistRows(rows, { sortKey: 'weightPct', sortDir: 'desc' })
  assert.deepEqual(sortedByWeight.map(r => r.symbol), ['GLD', 'AVGO', 'SLV'])

  const csv = watchlistToCsv(sortedByWeight)
  assert.ok(csv.startsWith('Symbol,Shares,Price,Day Change %'))
  assert.ok(csv.includes('AVGO,10,320.00,3.23'))
})

test('the movers of the day leave out tickers that did not trade on the latest date', () => {
  const friday = Date.parse('2026-12-18T21:00:00Z'), monday = Date.parse('2026-12-21T15:00:00Z')
  const row = (symbol, percent, time = monday) => ({ symbol, percent, time })
  const quotes = [row('A', 1), row('B', -2), row('C', 9, friday), row('D', 3), row('E', 0), row('F', -5), row('G', 3), row('H', null), row('I', 4, null)]
  const found = dayMovers(quotes, 2)
  assert.deepEqual([found.date, found.traded], ['2026-12-21', 6])
  assert.deepEqual(found.rises.map(item => item.symbol), ['D', 'G'])
  assert.deepEqual(found.falls.map(item => item.symbol), ['F', 'B'])
  assert.deepEqual(dayMovers(quotes.filter(item => item.time === friday)).rises.map(item => item.symbol), ['C'])
  assert.deepEqual(dayMovers(undefined), { date: null, traded: 0, rises: [], falls: [] })
})

test('a change reaches this page and the other windows until it is stopped', () => {
  const page = new EventTarget(), stored = []
  page.localStorage = { setItem: (key, value) => stored.push([key, value]) }
  let calls = 0
  const stop = onWatchlists(() => { calls += 1 }, page)
  const storage = key => page.dispatchEvent(Object.assign(new Event('storage'), { key }))
  announceWatchlists(page)
  assert.equal(calls, 1)
  storage(stored[0][0])
  storage('something-else')
  assert.equal(calls, 2)
  stop()
  announceWatchlists(page)
  storage(stored[0][0])
  assert.equal(calls, 2)
  page.localStorage = { setItem: () => { throw new Error('blocked') } }
  announceWatchlists(page)
})

test('the address of one ticker and the rows that carry holdings', () => {
  assert.equal(watchlistSymbolUrl('p', 'l', 'BRK.B'), '/api/profiles/p/watchlists/l/symbols/BRK.B')
  assert.equal(hasHoldings({ symbol: 'SPY', shares: '2', price: null }), true)
  assert.equal(hasHoldings({ symbol: 'SPY', shares: null, price: null }), false)
  assert.equal(hasHoldings({ symbol: 'SPY' }), false)
  assert.equal(hasHoldings(undefined), false)
})
