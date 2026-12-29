import assert from 'node:assert/strict'
import test from 'node:test'
import {
  clampView, floorIndex, formatDuration, formatPrice, formatUtc, formatVolume, indexAt, layoutTags, linearTicks, logTicks,
  logicalToTime, niceStep, padRange, panView, pickTicks, priceMapper, tickLabel, timeToLogical, timeWeight, typicalStep,
  visibleIndices, xOf, zoomView,
} from './chart/scale.js'
import { OVERNIGHT, POST, PRE, REGULAR, easternOffset, sessionFlags, sessionOf } from './chart/sessions.js'
import { cleanDrawings, distanceToSegment, fibLevels, hitDrawing, loadDrawings, measureText, saveDrawings } from './chart/drawings.js'

const at = text => Date.parse(text) / 1000

test('nice steps and ticks land on round numbers', () => {
  assert.equal(niceStep(10, 5), 2)
  assert.equal(niceStep(1, 4), 0.25)
  assert.equal(niceStep(0.07, 7), 0.01)
  assert.deepEqual(linearTicks(99.3, 101.1, 4), [99.5, 100, 100.5, 101])
  assert.deepEqual(linearTicks(0.1, 0.3, 2), [0.1, 0.2, 0.3])
  assert.deepEqual(linearTicks(5, 5, 4), [])
  const log = logTicks(1, 1000, 8)
  assert.ok(log.includes(1) && log.includes(10) && log.includes(100) && log.includes(1000))
  assert.deepEqual(logTicks(100, 110, 4), linearTicks(100, 110, 4))
})

test('padding keeps a flat range visible and respects log space', () => {
  const flat = padRange(100, 100)
  assert.ok(flat.min < 100 && flat.max > 100)
  const padded = padRange(90, 110, { top: 0.1, bottom: 0.1 })
  assert.deepEqual([padded.min, padded.max], [88, 112])
  const log = padRange(10, 1000, { top: 0.1, bottom: 0.1, log: true })
  assert.ok(Math.abs(Math.log(log.max) - Math.log(1000) - (Math.log(1000) - Math.log(10)) * 0.1) < 1e-9)
})

test('price mapper round-trips on linear and log scales', () => {
  const linear = priceMapper({ min: 100, max: 200, top: 10, height: 100 })
  assert.equal(linear.toY(200), 10)
  assert.equal(linear.toY(100), 110)
  assert.ok(Math.abs(linear.fromY(60) - 150) < 1e-9)
  const log = priceMapper({ min: 10, max: 1000, top: 0, height: 200, log: true })
  assert.ok(Math.abs(log.toY(100) - 100) < 1e-9)
  assert.ok(Math.abs(log.fromY(100) - 100) < 1e-9)
  assert.equal(priceMapper({ min: -5, max: 5, top: 0, height: 10, log: true }).log, false)
})

test('the time view zooms around the cursor and never loses the data', () => {
  const view = { from: 0, to: 100 }
  assert.equal(xOf(50, view, 1000), 500)
  assert.equal(indexAt(500, view, 1000), 50)
  const zoomed = zoomView(view, 0.5, 50, 1000, { minBars: 4, maxBars: 5000 })
  assert.deepEqual(zoomed, { from: 25, to: 75 })
  assert.deepEqual(zoomView({ from: 0, to: 10 }, 0.01, 5, 1000, { minBars: 4, maxBars: 5000 }), { from: 3, to: 7 })
  const panned = panView({ from: 0, to: 100 }, -10000, 500, { minBars: 4, maxBars: 5000 })
  assert.ok(panned.to >= 0.5 && panned.to - panned.from === 100)
  const right = panView({ from: 0, to: 100 }, 10000, 500, { minBars: 4, maxBars: 5000 })
  assert.equal(right.from, 498.5)
  assert.deepEqual(clampView({ from: 0, to: 9000 }, 100, { minBars: 4, maxBars: 200 }), { from: 0, to: 200 })
  assert.deepEqual(visibleIndices({ from: -3.2, to: 7.4 }, 5), { first: 0, last: 4 })
})

test('time lookups find the containing candle and extrapolate past the data', () => {
  const times = [0, 60, 120, 180, 240]
  assert.equal(floorIndex(times, -1), -1)
  assert.equal(floorIndex(times, 0), 0)
  assert.equal(floorIndex(times, 119), 1)
  assert.equal(floorIndex(times, 999), 4)
  assert.equal(typicalStep(times), 60)
  assert.equal(timeToLogical(times, 90), 1.5)
  assert.equal(timeToLogical(times, 360), 6)
  assert.equal(timeToLogical(times, -60), -1)
  for (const logical of [-2, 0, 1.25, 4, 7.5]) assert.ok(Math.abs(timeToLogical(times, logicalToTime(times, logical)) - logical) < 1e-9)
  // Overnight gaps take no space: the next morning's bar is the next logical index.
  const gap = [at('2026-12-28T20:59:00Z'), at('2026-12-29T14:30:00Z')]
  assert.equal(timeToLogical(gap, gap[1]), 1)
})

test('time ticks prefer bigger boundaries and keep their spacing', () => {
  assert.equal(timeWeight(at('2025-12-31T00:00:00Z'), at('2026-01-01T00:00:00Z')), 60)
  assert.equal(timeWeight(at('2026-02-27T00:00:00Z'), at('2026-03-02T00:00:00Z')), 50)
  assert.equal(timeWeight(at('2026-03-02T20:00:00Z'), at('2026-03-03T14:30:00Z')), 40)
  assert.equal(timeWeight(at('2026-03-03T14:59:00Z'), at('2026-03-03T15:00:00Z')), 32)
  assert.equal(timeWeight(at('2026-03-03T15:01:00Z'), at('2026-03-03T15:02:00Z')), 10)
  assert.equal(tickLabel(at('2026-03-03T15:00:00Z'), 32), '15:00')
  assert.equal(tickLabel(at('2026-03-03T00:00:00Z'), 40), 'Mar 3')
  assert.equal(tickLabel(at('2026-03-01T00:00:00Z'), 50), 'Mar')
  assert.equal(tickLabel(at('2026-01-01T00:00:00Z'), 60), '2026')
  const picked = pickTicks([{ index: 0, weight: 10, x: 0 }, { index: 1, weight: 40, x: 30 }, { index: 2, weight: 10, x: 120 }], 78)
  assert.deepEqual(picked.map(item => item.index), [1, 2])
})

test('text formatting is compact and stable', () => {
  assert.equal(formatPrice(1234.5), '1,234.50')
  assert.equal(formatPrice(0.12345), '0.1235')
  assert.equal(formatVolume(1234567), '1.23M')
  assert.equal(formatVolume(15300), '15.3K')
  assert.equal(formatUtc(at('2026-12-29T14:31:00Z')), '2026-12-29 14:31 UTC')
  assert.equal(formatDuration(3 * 86400 + 4 * 3600), '3d 4h')
  assert.equal(formatDuration(5400), '1h 30m')
  const tags = layoutTags([{ y: 50 }, { y: 52 }, { y: 54 }], 0, 200, 16)
  assert.deepEqual(tags.map(tag => tag.ty), [50, 66, 82])
  assert.deepEqual(layoutTags([{ y: 199 }], 0, 200, 16).map(tag => tag.ty), [192])
})

test('New York sessions follow daylight saving time', () => {
  assert.equal(easternOffset(at('2026-01-15T12:00:00Z')), -300)
  assert.equal(easternOffset(at('2026-07-15T12:00:00Z')), -240)
  assert.equal(sessionOf(at('2026-01-15T14:30:00Z')), REGULAR)        // 09:30 EST
  assert.equal(sessionOf(at('2026-01-15T14:29:00Z')), PRE)
  assert.equal(sessionOf(at('2026-07-15T13:30:00Z')), REGULAR)        // 09:30 EDT
  assert.equal(sessionOf(at('2026-07-15T20:00:00Z')), POST)           // 16:00 EDT
  assert.equal(sessionOf(at('2026-07-16T01:00:00Z')), OVERNIGHT)      // 21:00 EDT
  assert.equal(sessionOf(at('2026-07-18T15:00:00Z')), OVERNIGHT)      // Saturday
  assert.equal(sessionFlags([at('2026-07-15T13:30:00Z')], 86400), null)
  assert.equal(sessionFlags([at('2026-07-15T14:00:00Z'), at('2026-07-15T14:01:00Z')], 60), null)
  assert.deepEqual([...sessionFlags([at('2026-07-15T12:00:00Z'), at('2026-07-15T14:00:00Z')], 60)], [PRE, REGULAR])
})

test('drawings hit-test in screen space and survive storage round trips', () => {
  assert.equal(distanceToSegment(5, 5, 0, 0, 10, 0), 5)
  assert.equal(distanceToSegment(-3, 4, 0, 0, 10, 0), 5)
  assert.deepEqual(fibLevels(100, 200).map(level => level.price), [200, 176.4, 161.8, 150, 138.2, 121.4, 100])
  assert.deepEqual(measureText({ price: 100 }, { price: 110 }, { bars: 5, seconds: 300 }), { change: 10, percent: 10, bars: 5, seconds: 300 })
  const trend = { type: 'trend', points: [{}, {}] }
  const screen = [{ x: 0, y: 0 }, { x: 100, y: 100 }]
  assert.equal(hitDrawing(trend, screen, 1, 1, 500), 'p0')
  assert.equal(hitDrawing(trend, screen, 50, 52, 500), 'body')
  assert.equal(hitDrawing(trend, screen, 50, 80, 500), null)
  assert.equal(hitDrawing({ type: 'hline', points: [{}] }, [{ x: 10, y: 40 }], 300, 43, 500), 'body')
  assert.equal(hitDrawing({ type: 'rect', points: [{}, {}] }, screen, 50, 50, 500), 'body')
  const memory = new Map()
  const storage = { getItem: k => memory.get(k) ?? null, setItem: (k, v) => memory.set(k, v), removeItem: k => memory.delete(k) }
  const drawn = [
    { id: 'a', type: 'hline', color: '#2f7de1', points: [{ time: 1, price: 100 }] },
    { id: 'b', type: 'measure', points: [{ time: 1, price: 1 }, { time: 2, price: 2 }] },
    { id: 'c', type: 'trend', color: 'red; x', points: [{ time: 1, price: NaN }, { time: 2, price: 2 }] },
    { id: 'd', type: 'fib', color: 'javascript:', points: [{ time: 1, price: 1 }, { time: 2, price: 2 }] },
  ]
  saveDrawings(storage, 'spy', drawn)
  const loaded = loadDrawings(storage, 'SPY')
  assert.deepEqual(loaded.map(item => item.id), ['a', 'd'])
  assert.equal(loaded[1].color, '#2f7de1')
  assert.deepEqual(cleanDrawings('nope'), [])
  storage.setItem('bullward-drawings:BAD', '{broken')
  assert.deepEqual(loadDrawings(storage, 'bad'), [])
  saveDrawings(storage, 'spy', [])
  assert.equal(memory.has('bullward-drawings:SPY'), false)
})
