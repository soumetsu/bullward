import { test } from 'node:test'
import assert from 'node:assert/strict'
import { candleIndex, mergeCandleDelta, recentLogicalRange, toChartData } from './chartData.js'

const rows = [
  { timestamp: '2026-11-09T14:30:00Z', open: 100, high: 103, low: 99, close: 102, volume: 1200 },
  { timestamp: '2026-11-09T14:31:00Z', open: 102, high: 104, low: 100, close: 101, volume: 850 },
]
test('live tail deltas retain unchanged candles and historical corrections keep order', () => {
  const changed = { ...rows[1], close: 103 }
  const appended = { ...rows[1], timestamp: '2026-11-09T14:32:00Z' }
  const updated = mergeCandleDelta(rows, [changed, appended], [])
  assert.deepEqual(updated, [rows[0], changed, appended])
  assert.equal(updated[0], rows[0])
  const correction = { ...rows[0], close: 100 }
  assert.deepEqual(mergeCandleDelta(updated, [correction], [changed.timestamp]), [correction, appended])
  assert.equal(candleIndex(updated, changed.timestamp), 1)
})
test('UTC minutes become distinct, aligned second timestamps in both chart series', () => {
  const { prices, volumes } = toChartData([...rows].reverse())
  assert.equal(prices[1].time - prices[0].time, 60)
  assert.equal(new Date(prices[1].time * 1000).toISOString(), '2026-11-09T14:31:00.000Z')
  assert.deepEqual(prices.map((r) => r.time), volumes.map((r) => r.time))
  assert.equal(prices[1].close, 101)
  assert.equal(volumes[1].value, 850)
})
test('reject duplicate minutes, ambiguous timezone, and malformed values', () => {
  assert.throws(() => toChartData([rows[0], rows[0]]), /duplicate/)
  assert.throws(() => toChartData([{ ...rows[0], timestamp: '2026-11-09T14:30:00' }]), /UTC/)
  assert.throws(() => toChartData([{ ...rows[0], volume: '1200' }]), /numeric/)
})

test('recent ranges use the newest candle and respect session gaps', () => {
  const minutes = Array.from({ length: 120 }, (_, index) => index * 60)
  assert.deepEqual(recentLogicalRange(minutes, 3600), { from: 59.5, to: 120.5 })
  const nextSession = [86400, 86460, 86520, 86580, 86640, 86700]
  assert.deepEqual(recentLogicalRange([...minutes, ...nextSession], 3600), { from: 119.5, to: 126.5 })
  assert.deepEqual(recentLogicalRange([...minutes, 86400], 3600), { from: 119.5, to: 125.5 })
  assert.deepEqual(recentLogicalRange([86400], 3600), { from: -4.5, to: 1.5 })
})
