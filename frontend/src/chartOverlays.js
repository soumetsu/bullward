// Turns paper-portfolio and automation state into chart overlays: the position's average-cost line with open P&L,
// working orders, fills, and what automation is doing (entry, active stop, target, trailing stop, flatten time).
// The browser only displays these numbers; the backend computed every stop and target.
import { DOWN_COLOR, UP_COLOR } from './chartData.js'
import { formatUtc } from './chart/scale.js'

export const OVERLAY_LAYERS = {
  position: { label: 'Position', title: 'Average cost line with open P&L' },
  orders: { label: 'Orders', title: 'Working paper orders' },
  fills: { label: 'Fills', title: 'Buy and sell fills' },
  automation: { label: 'Automation', title: 'Automation entry, stop, target and trailing stop' },
  sessions: { label: 'Sessions', title: 'Shade pre-market, after-hours and overnight bars' },
}
export const DEFAULT_LAYERS = { position: true, orders: true, fills: true, automation: true, sessions: true }
export const POSITION_COLOR = '#2f7de1'
const AUTOMATION_STOP = '#d9480f'
const AUTOMATION_TARGET = '#0c8a5f'

const num = value => {
  if (value === null || value === undefined || value === '') return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}
const seconds = text => {
  const ms = Date.parse(text)
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null
}
const money = (value, signed = false) => {
  const text = Math.abs(value).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return (value < 0 ? '-' : signed && value > 0 ? '+' : '') + text
}
const typeShort = { limit: 'LMT', stop: 'STP', market: 'MKT', stop_limit: 'STP LMT' }
const HOURS = { regular: 'Regular hours', extended: 'Extended hours', all_day: '24 hours' }

export function readLayers(storage) {
  try {
    const saved = JSON.parse(storage.getItem('bullward-chart-layers') || '{}')
    return Object.fromEntries(Object.keys(DEFAULT_LAYERS).map(key => [key, typeof saved[key] === 'boolean' ? saved[key] : DEFAULT_LAYERS[key]]))
  } catch { return { ...DEFAULT_LAYERS } }
}

export function saveLayers(storage, layers) {
  try { storage.setItem('bullward-chart-layers', JSON.stringify(layers)) } catch { /* private mode */ }
}

/** The held position for `symbol` from a paper state ({ account }) or a portfolio's position_details row. */
export function heldPosition(symbol, paper, details) {
  const account = paper?.account
  if (account && account.symbol === symbol) {
    // The paper account for this ticker is authoritative: a flat account means no position, whatever older
    // workspace details still say.
    const shares = num(account.shares) ?? 0
    const basis = num(account.cost_basis)
    return shares > 0 && basis !== null ? { shares, average: basis / shares, source: 'paper' } : null
  }
  const row = (details ?? []).find(item => item.symbol === symbol && item.instrument !== 'OPTION')
  const shares = num(row?.shares)
  const basis = num(row?.basis)
  if (row && shares && basis !== null) return { shares, average: basis / shares, source: 'portfolio' }
  return null
}

/** Working (pending) orders and filled orders of one symbol, newest first as the backend sends them. */
export function symbolOrders(symbol, paper) {
  const orders = (paper?.orders ?? []).filter(order => order.symbol === symbol)
  return {
    working: orders.filter(order => order.status === 'pending'),
    filled: orders.filter(order => order.status === 'filled' && num(order.price) !== null && seconds(order.executed_at) !== null),
  }
}

export const canMoveOrder = (order, tradable) => Boolean(tradable && order.manual && ['limit', 'stop'].includes(order.order_type) && num(order.trigger_price))

/** The server's split of a paper holding (Prompt 95 review): the shares automation positions manage (any run, stopped
 * ones too), the shares working manual sells already cover, and the user's own shares a Close may sell. The server
 * applies the same split when the Close is submitted. Null until /api/paper has answered for this symbol. */
export function chartOwnership(symbol, paper) {
  const owned = paper?.ownership
  if (!owned || owned.symbol !== symbol) return null
  return { managed: num(owned.managed) ?? 0, working: num(owned.working_sells) ?? 0, own: num(owned.own) ?? 0 }
}

/** Automation positions of one stock symbol that are still live (pending entry, open or exiting). */
export function automationPositions(symbol, automation) {
  return (automation?.positions ?? []).filter(item => item.symbol === symbol && item.instrument === 'stock' &&
    ['pending', 'open', 'exiting'].includes(item.status))
}

export function buildTradeOverlays({ symbol, paper, details, automation, last, tradable = false, layers = DEFAULT_LAYERS }) {
  const lines = [], zones = [], vlines = [], markers = []
  const held = heldPosition(symbol, paper, details)
  if (layers.position && held) {
    const owned = chartOwnership(symbol, paper)
    const managed = Math.min(held.shares, owned?.managed ?? 0)
    const working = Math.min(held.shares - managed, owned?.working ?? 0)
    const own = owned ? Math.min(held.shares, owned.own) : 0
    const pnl = Number.isFinite(last) ? (last - held.average) * held.shares : null
    const percent = pnl !== null && held.average ? ((last - held.average) / held.average) * 100 : null
    const tail = pnl === null ? '' : `  ${money(pnl, true)} (${percent >= 0 ? '+' : ''}${percent.toFixed(2)}%)`
    lines.push({
      id: 'position', kind: 'position', layer: 'position', price: held.average, color: POSITION_COLOR, width: 1.5, style: 'solid',
      title: `LONG ${held.shares.toLocaleString('en-US')} @ ${money(held.average)}${tail}`,
      tooltip: `Average cost of ${held.shares.toLocaleString('en-US')} shares` + (pnl === null ? '' : `\nOpen P&L at the last price: ${money(pnl, true)}`)
        + (managed ? `\nAutomation manages ${managed.toLocaleString('en-US')} of them.` : '')
        + (working ? `\nWorking sell orders cover ${working.toLocaleString('en-US')} of them.` : '')
        + (managed || working ? ' Close sells only the rest.' : ''),
      // Close sells only the user's own shares (the server's split, checked again on submit), so it never takes a
      // position out from under a run. No Close until /api/paper has said whose shares these are.
      actions: tradable && owned && held.source === 'paper' && own > 0 ? [{ id: 'close', label: 'Close', title: `Sell your ${own.toLocaleString('en-US')} shares at market (asks first)` }] : [],
      data: { shares: own, held: held.shares, managed, working, average: held.average },
    })
  }
  const { working, filled } = symbolOrders(symbol, paper)
  if (layers.orders) {
    for (const order of working) {
      const price = num(order.trigger_price)
      if (price === null) continue
      const buy = order.side === 'buy'
      const owner = order.manual ? '' : ` · ${order.origin && order.origin !== 'Manual' ? order.origin : 'AUTO'}`
      const movable = canMoveOrder(order, tradable)
      lines.push({
        id: 'order-' + order.id, kind: 'order', layer: 'orders', price, color: buy ? UP_COLOR : DOWN_COLOR, style: 'dashed', width: 1.5,
        title: `${buy ? 'BUY' : 'SELL'} ${typeShort[order.order_type] ?? order.order_type.toUpperCase()} ${order.quantity ?? ''}${owner}`.trim(),
        tooltip: `Paper order #${order.id} · ${buy ? 'Buy' : 'Sell'} ${order.order_type} ${order.quantity ?? ''} @ ${money(price)}` +
          `\n${HOURS[order.hours] ?? 'Regular hours'}` + (movable ? ' · Drag to move' : order.manual ? '' : ' · Managed by automation'),
        draggable: movable,
        actions: tradable && order.manual ? [{ id: 'cancel', label: '✕', title: `Cancel paper order #${order.id}` }] : [],
        data: { order },
      })
    }
  }
  if (layers.fills) {
    for (const order of filled.slice(0, 250)) {
      const buy = order.side === 'buy'
      const price = num(order.price)
      markers.push({
        layer: 'fills', time: seconds(order.executed_at), position: buy ? 'below' : 'above', shape: buy ? 'arrowUp' : 'arrowDown',
        color: buy ? UP_COLOR : DOWN_COLOR, text: `${buy ? 'B' : 'S'} ${order.quantity ?? ''}`.trim(),
        tooltip: `${buy ? 'Bought' : 'Sold'} ${order.quantity ?? ''} @ ${money(price)}\n${formatUtc(seconds(order.executed_at))} · ${order.origin ?? 'Manual'}`,
        price,
      })
    }
  }
  if (layers.automation) {
    for (const item of automationPositions(symbol, automation)) {
      const entry = num(item.entry_price)
      const stop = num(item.exit_profile?.stop ?? item.active_stop)
      const target = num(item.exit_profile?.target ?? item.exit_plan?.take_profit)
      const trail = num(item.exit_plan?.trail_distance)
      const opened = seconds(item.opened_at) ?? undefined
      const pct = level => entry ? ` (${level >= entry ? '+' : ''}${(((level - entry) / entry) * 100).toFixed(2)}%)` : ''
      if (entry !== null && (!held || Math.abs(held.average - entry) > 0.005 || item.status === 'pending')) {
        lines.push({
          id: 'auto-entry-' + item.id, kind: 'auto-entry', layer: 'automation', price: entry, color: POSITION_COLOR, style: 'dotted', fromTime: opened,
          title: item.status === 'pending' ? 'AUTO ENTRY (pending)' : 'AUTO ENTRY',
          tooltip: `Automation entry ${money(entry)} · ${item.quantity} shares`,
        })
      }
      if (stop !== null) {
        const reason = item.exit_profile?.stop_reason ? ` · ${item.exit_profile.stop_reason}` : ''
        lines.push({
          id: 'auto-stop-' + item.id, kind: 'auto-stop', layer: 'automation', price: stop, color: AUTOMATION_STOP, style: 'dashed', width: 1.5, fromTime: opened,
          title: `${trail ? 'TRAIL STOP' : 'AUTO STOP'}${pct(stop)}`,
          tooltip: `Active automation stop ${money(stop)}${trail ? ` · trails by ${money(trail)}` : ''}${reason}\nThe backend exit engine moves and executes it.`,
        })
      }
      if (target !== null) {
        lines.push({
          id: 'auto-target-' + item.id, kind: 'auto-target', layer: 'automation', price: target, color: AUTOMATION_TARGET, style: 'dashed', width: 1.5, fromTime: opened,
          title: `AUTO TARGET${pct(target)}`,
          tooltip: `Automation take-profit ${money(target)}`,
        })
      }
      if (entry !== null && stop !== null) zones.push({ layer: 'automation', id: 'risk-' + item.id, from: entry, to: stop, fromTime: opened, color: 'rgba(200, 91, 79, 0.10)' })
      if (entry !== null && target !== null) zones.push({ layer: 'automation', id: 'reward-' + item.id, from: entry, to: target, fromTime: opened, color: 'rgba(20, 133, 116, 0.10)' })
      const flatten = seconds(item.flatten_at)
      if (flatten !== null) vlines.push({ layer: 'automation', time: flatten, color: AUTOMATION_STOP, label: 'Flatten', style: 'dashed' })
    }
  }
  return { lines, zones, vlines, markers }
}

/** The order a right-click at `price` suggests, relative to the last price: below it buys on a limit and sells on a stop. */
/** Keep only the overlay items whose layer is switched on (items without a layer always show). */
export function filterLayers(overlays, layers) {
  if (!overlays) return { lines: [], zones: [], vlines: [], markers: [] }
  const keep = item => !item.layer || layers[item.layer] !== false
  return {
    lines: (overlays.lines ?? []).filter(keep), zones: (overlays.zones ?? []).filter(keep),
    vlines: (overlays.vlines ?? []).filter(keep), markers: (overlays.markers ?? []).filter(keep),
  }
}

export function contextOrders(price, last) {
  const rounded = Math.round(price * 100) / 100
  if (!(rounded > 0)) return []
  const below = Number.isFinite(last) ? rounded < last : true
  return [
    { side: 'buy', orderType: below ? 'limit' : 'stop', price: rounded },
    { side: 'sell', orderType: below ? 'stop' : 'limit', price: rounded },
  ]
}

/** A Trade Analyzer plan (entry, stop, target, break-even) as chart lines with risk and reward zones. Short plans flip. */
export function planLevels(plan, { short = false } = {}) {
  const entry = num(plan?.entry), stop = num(plan?.stop), target = num(plan?.target), even = num(plan?.break_even)
  const lines = [], zones = []
  const pct = level => entry ? ` (${level >= entry ? '+' : ''}${(((level - entry) / entry) * 100).toFixed(2)}%)` : ''
  if (entry !== null) lines.push({ id: 'plan-entry', kind: 'plan', price: entry, color: POSITION_COLOR, style: 'dotted', width: 1.5, title: 'PLAN ENTRY', tooltip: `Suggested entry ${money(entry)}` })
  if (stop !== null) lines.push({ id: 'plan-stop', kind: 'plan', price: stop, color: AUTOMATION_STOP, style: 'dashed', width: 1.5, title: `PLAN STOP${pct(stop)}`, tooltip: `Suggested stop ${money(stop)}` })
  if (target !== null) lines.push({ id: 'plan-target', kind: 'plan', price: target, color: AUTOMATION_TARGET, style: 'dashed', width: 1.5, title: `PLAN TARGET${pct(target)}`, tooltip: `Suggested target ${money(target)}` })
  if (even !== null && even !== entry) lines.push({ id: 'plan-even', kind: 'plan', price: even, color: '#7b8794', style: 'dotted', title: 'BREAK-EVEN', tooltip: `Break-even after costs ${money(even)}` })
  if (entry !== null && stop !== null) zones.push({ id: 'plan-risk', from: entry, to: stop, color: 'rgba(200, 91, 79, 0.10)', label: short ? 'Risk (short)' : 'Risk' })
  if (entry !== null && target !== null) zones.push({ id: 'plan-reward', from: entry, to: target, color: 'rgba(20, 133, 116, 0.10)', label: 'Reward' })
  return { lines, zones, vlines: [], markers: [] }
}
