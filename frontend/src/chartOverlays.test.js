import assert from 'node:assert/strict'
import test from 'node:test'
import {
  DEFAULT_LAYERS, automationPositions, buildTradeOverlays, chartOwnership, canMoveOrder, contextOrders, heldPosition, readLayers, saveLayers, symbolOrders,
} from './chartOverlays.js'
import { historyRows } from './chartHistory.js'

const paper = {
  account: { symbol: 'SPY', shares: 10, cost_basis: '5000' },
  orders: [
    { id: 9, symbol: 'SPY', side: 'buy', status: 'pending', order_type: 'limit', trigger_price: '480.5', quantity: 5, manual: true, hours: 'regular', origin: 'Manual' },
    { id: 8, symbol: 'SPY', side: 'sell', status: 'pending', order_type: 'stop', trigger_price: '470', quantity: 10, manual: false, origin: 'AUTO' },
    { id: 7, symbol: 'SPY', side: 'buy', status: 'pending', order_type: 'market', trigger_price: null, quantity: 1, manual: true },
    { id: 6, symbol: 'SPY', side: 'buy', status: 'filled', price: '500', executed_at: '2026-12-29T14:31:10Z', quantity: 10, origin: 'Manual' },
    { id: 5, symbol: 'QQQ', side: 'buy', status: 'filled', price: '400', executed_at: '2026-12-29T14:31:10Z', quantity: 1 },
    { id: 4, symbol: 'SPY', side: 'sell', status: 'cancelled', order_type: 'limit', trigger_price: '520', quantity: 1, manual: true },
  ],
  ownership: { symbol: 'SPY', shares: 10, managed: 10, working_sells: 0, own: 0 },
}
const automation = {
  positions: [
    { id: 'p1', symbol: 'SPY', instrument: 'stock', status: 'open', entry_price: '500', quantity: 10, active_stop: 490,
      exit_plan: { take_profit: 520, trail_distance: 3 }, exit_profile: null, opened_at: '2026-12-29T14:31:00Z', flatten_at: '2026-12-29T20:55:00Z' },
    { id: 'p2', symbol: 'SPY', instrument: 'option', status: 'open', entry_price: '2.5', quantity: 1, active_stop: 1 },
    { id: 'p3', symbol: 'SPY', instrument: 'stock', status: 'closed', entry_price: '480', quantity: 1, active_stop: 470 },
  ],
}

test('the held position comes from the paper account, then from portfolio details', () => {
  assert.deepEqual(heldPosition('SPY', paper), { shares: 10, average: 500, source: 'paper' })
  assert.equal(heldPosition('QQQ', paper), null)
  assert.deepEqual(heldPosition('QQQ', paper, [{ symbol: 'QQQ', shares: 4, basis: '1600' }]), { shares: 4, average: 400, source: 'portfolio' })
  assert.equal(heldPosition('QQQ', null, [{ symbol: 'QQQ', shares: 4, basis: '1600', instrument: 'OPTION' }]), null)
})

test('orders split into working and filled for one symbol only', () => {
  const { working, filled } = symbolOrders('SPY', paper)
  assert.deepEqual(working.map(order => order.id), [9, 8, 7])
  assert.deepEqual(filled.map(order => order.id), [6])
  assert.equal(canMoveOrder(paper.orders[0], true), true)
  assert.equal(canMoveOrder(paper.orders[0], false), false)
  assert.equal(canMoveOrder(paper.orders[1], true), false, 'automation orders are read-only')
  assert.equal(canMoveOrder(paper.orders[2], true), false, 'a market order has no price to drag')
  assert.deepEqual(automationPositions('SPY', automation).map(item => item.id), ['p1'])
})

test('overlays show position P&L, working orders, fills and automation levels', () => {
  const overlays = buildTradeOverlays({ symbol: 'SPY', paper, automation, last: 505, tradable: true })
  const byId = Object.fromEntries(overlays.lines.map(line => [line.id, line]))
  assert.equal(byId.position.price, 500)
  assert.match(byId.position.title, /LONG 10 @ 500\.00 {2}\+50\.00 \(\+1\.00%\)/)
  assert.deepEqual(byId.position.actions, [], 'automation manages all 10 shares, so the chart offers no Close')
  assert.match(byId.position.tooltip, /Automation manages 10 of them/)
  assert.equal(byId['order-9'].draggable, true)
  assert.deepEqual(byId['order-9'].actions.map(a => a.id), ['cancel'])
  assert.equal(byId['order-8'].draggable, false)
  assert.deepEqual(byId['order-8'].actions, [])
  assert.match(byId['order-8'].title, /SELL STP 10 · AUTO/)
  assert.equal(byId['order-7'], undefined)
  assert.equal(byId['auto-stop-p1'].price, 490)
  assert.match(byId['auto-stop-p1'].title, /TRAIL STOP \(-2\.00%\)/)
  assert.equal(byId['auto-target-p1'].price, 520)
  assert.equal(byId['auto-entry-p1'], undefined, 'the entry matches the position line, so it is not drawn twice')
  assert.deepEqual(overlays.zones.map(zone => [zone.from, zone.to]), [[500, 490], [500, 520]])
  assert.equal(overlays.vlines[0].label, 'Flatten')
  assert.equal(overlays.markers.length, 1)
  assert.equal(overlays.markers[0].shape, 'arrowUp')
  assert.equal(overlays.markers[0].time, Date.parse('2026-12-29T14:31:10Z') / 1000)
})

test('a read-only chart offers no actions and layers can be turned off', () => {
  const readOnly = buildTradeOverlays({ symbol: 'SPY', paper, automation, last: 505, tradable: false })
  assert.ok(readOnly.lines.every(line => !line.draggable && !(line.actions ?? []).length))
  const none = buildTradeOverlays({ symbol: 'SPY', paper, automation, last: 505, tradable: true,
    layers: { position: false, orders: false, fills: false, automation: false } })
  assert.deepEqual(none, { lines: [], zones: [], vlines: [], markers: [] })
  const exitProfile = buildTradeOverlays({ symbol: 'SPY', automation: { positions: [{ ...automation.positions[0], exit_profile: { stop: 495, target: 530 } }] }, last: 505 })
  assert.deepEqual(exitProfile.lines.filter(line => line.kind.startsWith('auto')).map(line => line.price), [500, 495, 530])
})

test('a right-click suggests a limit on the near side and a stop on the far side', () => {
  assert.deepEqual(contextOrders(99.996, 101), [
    { side: 'buy', orderType: 'limit', price: 100 }, { side: 'sell', orderType: 'stop', price: 100 },
  ])
  assert.deepEqual(contextOrders(105.123, 101), [
    { side: 'buy', orderType: 'stop', price: 105.12 }, { side: 'sell', orderType: 'limit', price: 105.12 },
  ])
  assert.deepEqual(contextOrders(-1, 101), [])
})

test('layer choices persist and ignore damaged storage', () => {
  const memory = new Map()
  const storage = { getItem: k => memory.get(k) ?? null, setItem: (k, v) => memory.set(k, v) }
  assert.deepEqual(readLayers(storage), DEFAULT_LAYERS)
  saveLayers(storage, { ...DEFAULT_LAYERS, fills: false })
  assert.equal(readLayers(storage).fills, false)
  memory.set('bullward-chart-layers', '{oops')
  assert.deepEqual(readLayers(storage), DEFAULT_LAYERS)
})

test('layer filtering hides switched-off items and keeps unlabelled ones', async () => {
  const { filterLayers } = await import('./chartOverlays.js')
  const overlays = buildTradeOverlays({ symbol: 'SPY', paper, automation, last: 505, tradable: true })
  const hidden = filterLayers({ ...overlays, lines: [...overlays.lines, { id: 'level', price: 1 }] }, { ...DEFAULT_LAYERS, automation: false, fills: false })
  assert.ok(hidden.lines.every(line => line.layer !== 'automation'))
  assert.ok(hidden.lines.some(line => line.id === 'level'))
  assert.deepEqual(hidden.zones, [])
  assert.deepEqual(hidden.markers, [])
  assert.deepEqual(filterLayers(null, DEFAULT_LAYERS), { lines: [], zones: [], vlines: [], markers: [] })
})

test('an analyzer plan becomes entry, stop, target and break-even lines with zones', async () => {
  const { planLevels } = await import('./chartOverlays.js')
  const levels = planLevels({ entry: '100', stop: 95, target: 110, break_even: 100.1 })
  assert.deepEqual(levels.lines.map(line => [line.id, line.price]), [['plan-entry', 100], ['plan-stop', 95], ['plan-target', 110], ['plan-even', 100.1]])
  assert.match(levels.lines[1].title, /PLAN STOP \(-5\.00%\)/)
  assert.deepEqual(levels.zones.map(zone => [zone.from, zone.to]), [[100, 95], [100, 110]])
  assert.deepEqual(planLevels(null), { lines: [], zones: [], vlines: [], markers: [] })
  assert.deepEqual(planLevels({ entry: 100 }).zones, [])
})

test('Close sells only the shares the server counts as the user\'s own', () => {
  const mixed = { ...paper, account: { symbol: 'SPY', shares: 25, cost_basis: '12500' },
    ownership: { symbol: 'SPY', shares: 25, managed: 10, working_sells: 4, own: 11 } }
  assert.deepEqual(chartOwnership('SPY', mixed), { managed: 10, working: 4, own: 11 })
  assert.equal(chartOwnership('QQQ', mixed), null, 'a split for another ticker is not this one')
  const line = buildTradeOverlays({ symbol: 'SPY', paper: mixed, automation: null, last: 505, tradable: true }).lines.find(item => item.id === 'position')
  assert.deepEqual(line.actions.map(action => action.id), ['close'])
  assert.deepEqual([line.data.shares, line.data.held, line.data.managed, line.data.working], [11, 25, 10, 4])
  assert.match(line.tooltip, /Automation manages 10 of them\.\nWorking sell orders cover 4 of them\. Close sells only the rest\./)
  // A stopped run's position is still managed: the server's count, not the browser's active-run read, decides.
  const stopped = { ...mixed, ownership: { symbol: 'SPY', shares: 25, managed: 25, working_sells: 0, own: 0 } }
  assert.deepEqual(buildTradeOverlays({ symbol: 'SPY', paper: stopped, automation: null, last: 505, tradable: true })
    .lines.find(item => item.id === 'position').actions, [])
})

test('a flat paper account wins over older portfolio details', () => {
  const flat = { account: { symbol: 'SPY', shares: 0, cost_basis: '0' } }
  assert.equal(heldPosition('SPY', flat, [{ symbol: 'SPY', shares: 10, basis: '5000' }]), null)
  assert.deepEqual(heldPosition('SPY', null, [{ symbol: 'SPY', shares: 10, basis: '5000' }]), { shares: 10, average: 500, source: 'portfolio' })
})

test('no Close until the server has said whose shares these are', () => {
  const own = { ...paper, account: { symbol: 'SPY', shares: 25, cost_basis: '12500' } }
  const line = ownership => buildTradeOverlays({ symbol: 'SPY', paper: { ...own, ownership }, automation: null, last: 505, tradable: true })
    .lines.find(item => item.id === 'position')
  assert.deepEqual(line(undefined).actions, [])
  assert.deepEqual(line({ symbol: 'SPY', shares: 25, managed: 0, working_sells: 0, own: 25 }).actions.map(action => action.id), ['close'])
  assert.deepEqual(line({ symbol: 'SPY', shares: 25, managed: 0, working_sells: 0, own: 25 }).actions.length, 1)
  assert.deepEqual(line({ symbol: 'SPY', shares: 25, managed: 0, working_sells: 0, own: 25 }).data.shares, 25)
})

test('saved history candles are flattened for the chart', () => {
  const data = { candles: [{ candle: { timestamp: '2026-12-29T15:35:00Z', open: 1, high: 2, low: 0.5, close: 1.5, volume: 9 }, ended: false, expected_minutes: 5 }] }
  assert.deepEqual(historyRows(data), [{ timestamp: '2026-12-29T15:35:00Z', open: 1, high: 2, low: 0.5, close: 1.5, volume: 9, ended: false, expected_minutes: 5 }])
  assert.deepEqual(historyRows({}), [])
  assert.equal(historyRows({ candles: Array.from({ length: 5 }, () => ({ candle: {} })) }, 3).length, 3)
})
