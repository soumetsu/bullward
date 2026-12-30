import assert from 'node:assert/strict'
import test from 'node:test'
import {
  candleAt, closedTrades, compareCards, dashboardRuns, exitLabel, mergeTrades, minutes, money, percent, realizedCurve, replayInterval, returnCurves, reviewNote,
  rMultiple, sortTrades, tradeOverlays,
} from './performance.js'

const trade = {
  id: 'a', symbol: 'SPY', status: 'closed', instrument: 'stock', entry_price: 100, exit_price: 103, stop: 98, target: 104,
  opened_at: '2026-12-18T14:31:00+00:00', closed_at: '2026-12-18T15:01:00+00:00', hold_minutes: 30, realized: 30,
  exit_reason: 'take_profit', r: 1.5, finished: true,
}

test('formats money, percentages, R and holds', () => {
  assert.equal(money(-12.5), '-$12.50')
  assert.equal(money(30, true), '+$30.00')
  assert.equal(money(null), '—')
  assert.equal(percent(0.5, { rate: true, signed: false }), '50.00%')
  assert.equal(percent(0.123), '+0.12%')
  assert.equal(rMultiple(-0.75), '-0.75R')
  assert.deepEqual([minutes(30), minutes(150), minutes(4320)], ['30m', '2.5h', '3.0d'])
  assert.equal(exitLabel('max_hold_bars'), 'Max hold')
  assert.equal(exitLabel('some_new_reason'), 'some new reason')
})

test('return curves compound finalized days oldest first and skip the open day', () => {
  const days = [
    { session: '2026-12-19', final: false, return_pct: 5, spy_return_pct: 1 },
    { session: '2026-12-18', final: true, return_pct: 10, spy_return_pct: null },
    { session: '2026-12-17', final: true, return_pct: 10, spy_return_pct: 1 },
  ]
  const [run, spy] = returnCurves(days)
  assert.deepEqual(run.points.map(point => Number(point.value.toFixed(6))), [10, 21])
  assert.ok(run.points[0].time < run.points[1].time)
  assert.deepEqual(spy.points.map(point => point.value), [1.0000000000000009])
  assert.deepEqual(returnCurves(days.slice(0, 2)), [], 'one finalized day draws nothing')
})

test('the realized curve sums exits in time order and merges exits in the same second', () => {
  const curve = realizedCurve([
    { ...trade, id: 'b', closed_at: '2026-12-18T15:05:00Z', realized: -10 },
    trade,
    { ...trade, id: 'c', closed_at: '2026-12-18T15:05:00Z', realized: 5 },
    { ...trade, id: 'd', status: 'open', closed_at: null, realized: null, finished: false },
    { ...trade, id: 'e', closed_at: '2026-12-18T15:06:00Z', realized: null, settled: 15, finished: false, result_pending: true },
  ])
  assert.deepEqual(curve[0].points.map(point => point.value), [30, 25])
  assert.deepEqual(realizedCurve([trade]), [])
})

test('replay picks a candle size by hold and finds the entry candle', () => {
  assert.equal(replayInterval(trade), '1m')
  assert.equal(replayInterval({ ...trade, hold_minutes: 200 }), '5m')
  assert.equal(replayInterval({ ...trade, hold_minutes: 3000 }), '1d')
  assert.equal(replayInterval({ ...trade, instrument: 'option' }), null)
  const rows = Array.from({ length: 300 }, (_, index) => ({ timestamp: new Date(Date.parse('2026-12-18T14:30:00Z') + index * 60000).toISOString() }))
  assert.equal(candleAt(rows, '2026-12-18T14:31:40Z'), '2026-12-18T14:31:00.000Z')
  assert.equal(candleAt(rows, '2026-12-18T14:00:00Z'), '')
})

test('trade overlays draw entry, stop, target and exit with held-period zones and two markers', () => {
  const overlays = tradeOverlays(trade)
  assert.deepEqual(overlays.lines.map(line => [line.id, line.price]), [['replay-entry', 100], ['replay-stop', 98], ['replay-target', 104], ['replay-exit', 103]])
  assert.match(overlays.lines[1].title, /STOP \(-2\.00%\)/)
  assert.deepEqual(overlays.zones.map(zone => [zone.from, zone.to, zone.fromTime, zone.toTime]),
    [[100, 98, Date.parse(trade.opened_at) / 1000, Date.parse(trade.closed_at) / 1000], [100, 104, Date.parse(trade.opened_at) / 1000, Date.parse(trade.closed_at) / 1000]])
  assert.deepEqual(overlays.markers.map(marker => [marker.shape, marker.text]), [['arrowUp', 'Buy'], ['arrowDown', 'Target']])
  assert.deepEqual(tradeOverlays({}).lines, [])
})

test('trades sort by a column with unknown values last when descending', () => {
  const rows = [{ ...trade, id: 'x', r: null }, { ...trade, id: 'y', r: 2 }, { ...trade, id: 'z', r: -1 }]
  assert.deepEqual(sortTrades(rows, 'r').map(item => item.id), ['y', 'z', 'x'])
  assert.deepEqual(sortTrades(rows, 'r', false).map(item => item.id), ['x', 'z', 'y'])
})

test('comparing two runs marks the better side, with lower cost drag better', () => {
  const rows = compareCards({ net_pnl: 30, win_rate: 0.5, cost_drag_pct: 4, trades: 10 }, { net_pnl: -5, win_rate: 0.5, cost_drag_pct: 2, trades: 3 })
  const byKey = Object.fromEntries(rows.map(row => [row.key, row]))
  assert.equal(byKey.net_pnl.better, 'left')
  assert.equal(byKey.win_rate.better, '')
  assert.equal(byKey.cost_drag_pct.better, 'right')
  assert.equal(byKey.trades.better, '')
  assert.equal(byKey.profit_factor.left, '—')
})

test('the daily record names each review state', () => {
  assert.equal(reviewNote({ final: true, review: { status: 'ok' } }), '')
  assert.equal(reviewNote({ final: true, review: { status: 'failed', attempts: 2 } }), 'Review failed (try 2 of 3), retrying later')
  assert.equal(reviewNote({ final: true, review: { status: 'unavailable', attempts: 3 } }), 'Review unavailable after 3 tries')
  assert.equal(reviewNote({ final: true, review: { status: 'skipped', reason: 'No finished trades this session.' } }),
    'No review: no finished trades this session')
  assert.equal(reviewNote({ final: true }), 'Review pending')
  assert.equal(reviewNote({ final: false }), '—')
})

test('loaded trades keep one copy each, the one from the latest request', () => {
  const first = mergeTrades(new Map(), [{ id: 'a', r: 1 }, { id: 'b', r: 2 }], 1)
  const older = mergeTrades(first, [{ id: 'c', r: 3 }], 2)
  // A refresh (request 3) moves the boundary: 'b' fell off the first page but stays loaded.
  const refreshed = mergeTrades(older, [{ id: 'n', r: 0 }, { id: 'a', r: 1.5 }], 3)
  // An older-page reply that started before the refresh cannot restore the outdated copy of 'a'.
  const late = mergeTrades(refreshed, [{ id: 'a', r: 1 }, { id: 'd', r: 4 }], 2)
  assert.deepEqual([...late.values()].map(entry => [entry.item.id, entry.item.r]).sort(),
    [['a', 1.5], ['b', 2], ['c', 3], ['d', 4], ['n', 0]])
  assert.equal(late.size, 5)
  assert.equal(mergeTrades(late, null, 9).size, 5)
})

test('a trade that opened again leaves the closed list, and an older reply cannot bring it back', () => {
  const loaded = mergeTrades(mergeTrades(new Map(), [{ id: 'a', r: 1 }, { id: 'b', r: 2 }], 1), [{ id: 'c', r: 3 }], 2)
  const refreshed = mergeTrades(loaded, [{ id: 'b', r: 2 }], 4, ['a'])          // 'a' is open again
  const late = mergeTrades(refreshed, [{ id: 'a', r: 1 }], 3)                   // an older-page reply that started earlier
  assert.deepEqual(closedTrades(late).map(item => item.id).sort(), ['b', 'c'])
  const closedAgain = mergeTrades(late, [{ id: 'a', r: -0.5 }], 5)              // closed again, newer than the removal
  assert.deepEqual(closedTrades(closedAgain).map(item => [item.id, item.r]).sort(), [['a', -0.5], ['b', 2], ['c', 3]])
})

test('the open positions on screen win over an older-page copy that read before the reopening', () => {
  // The detail (request 4) started first but read after the reopening; the older page (request 5) read the old close.
  const detail = mergeTrades(new Map(), [{ id: 'b', r: 2 }], 4, ['a'])
  const olderPage = mergeTrades(detail, [{ id: 'a', r: 1 }, { id: 'c', r: 3 }], 5)
  assert.deepEqual(closedTrades(olderPage, ['a']).map(item => item.id).sort(), ['b', 'c'])
  // A later detail that no longer lists it open brings the close back.
  assert.deepEqual(closedTrades(olderPage, []).map(item => item.id).sort(), ['a', 'b', 'c'])
})

test('the Dashboard lists active runs only, running first', () => {
  const runs = [
    { id: 'old', state: 'running', started_at: '2026-12-01T10:00:00Z' },
    { id: 'gone', state: 'stopped', started_at: '2026-12-28T10:00:00Z' },
    { id: 'wait', state: 'waiting_open', started_at: '2026-12-29T10:00:00Z' },
    { id: 'new', state: 'running', started_at: '2026-12-20T10:00:00Z' },
    { id: 'hold', state: 'paused', started_at: '2026-12-29T11:00:00Z' },
  ]
  assert.deepEqual(dashboardRuns(runs).map(run => run.id), ['new', 'old', 'wait', 'hold'])
  assert.deepEqual(dashboardRuns(null), [])
})
