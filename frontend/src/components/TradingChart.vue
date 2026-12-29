<script>
export default { inheritAttrs: false }
</script>

<script setup>
// A price chart that shows the portfolio's position, working orders, fills and automation levels for its ticker,
// and (on local paper portfolios) lets the user stage, move and cancel orders on the chart. Nothing is sent
// without a confirmation, and every request goes through the existing paper routes and their server-side checks.
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { buildTradeOverlays, chartOwnership, heldPosition } from '../chartOverlays'
import { cancelChartOrder, closeChartPosition, moveChartOrder, orderNotice, placeChartOrder, priceText, sameOrder, validShares } from '../chartTrading'
import { hoursFor } from '../orderHours'
import { formatMoney, hoursChoices } from '../orderTicket'
import PriceChart from './PriceChart.vue'

const props = defineProps({
  rows: { type: Array, default: () => [] },
  symbol: { type: String, default: '' },
  book: { type: String, default: null },
  bookName: { type: String, default: '' },
  automationBook: { type: String, default: null },
  tradable: Boolean,
  details: { type: Array, default: () => [] },
  market: { type: String, default: '' },
  engine: { type: String, default: '' },
  levels: { type: Object, default: null },
})
const emit = defineEmits(['ordered'])
const chart = ref(null)
const paper = ref(null)
const automation = ref(null)
const pending = ref(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const firstField = ref(null)
const confirmButton = ref(null)
const QTY_KEY = 'bullward-chart-quantity'

const symbolKey = computed(() => String(props.symbol || '').toUpperCase())
const last = computed(() => props.rows.at(-1)?.close ?? null)
const canTrade = computed(() => Boolean(props.tradable && props.book))
const overlays = computed(() => {
  const built = buildTradeOverlays({
    symbol: symbolKey.value, paper: paper.value, details: props.details, automation: automation.value,
    last: last.value, tradable: canTrade.value,
  })
  if (!props.levels) return built
  return {
    lines: [...built.lines, ...(props.levels.lines ?? [])], zones: [...built.zones, ...(props.levels.zones ?? [])],
    vlines: [...built.vlines, ...(props.levels.vlines ?? [])], markers: [...built.markers, ...(props.levels.markers ?? [])],
  }
})
const held = computed(() => heldPosition(symbolKey.value, paper.value, props.details))
const automationRunning = computed(() => Boolean(automation.value?.run?.enabled ?? automation.value?.enabled))
const owned = computed(() => chartOwnership(symbolKey.value, paper.value))
const hours = computed(() => pending.value?.kind === 'place' ? hoursChoices(pending.value.orderType) : [])
const tone = computed(() => pending.value?.side === 'sell' || pending.value?.kind === 'cancel' || pending.value?.kind === 'close' ? 'sell'
  : pending.value?.side === 'buy' ? 'buy' : '')
const heading = computed(() => {
  const p = pending.value
  if (!p) return ''
  if (p.kind === 'place') return `${p.side === 'buy' ? 'Buy' : 'Sell'} ${symbolKey.value} · ${p.orderType}`
  if (p.kind === 'move') return `Move order #${p.order.id}`
  if (p.kind === 'cancel') return `Cancel order #${p.order.id}`
  return `Close ${symbolKey.value}`
})
const description = computed(() => {
  const p = pending.value
  if (!p) return ''
  if (p.kind === 'move') return `${p.order.side === 'buy' ? 'Buy' : 'Sell'} ${p.order.order_type} ${p.order.quantity}: ${priceText(p.from)} → ${priceText(p.price)}`
  if (p.kind === 'cancel') return `${p.order.side === 'buy' ? 'Buy' : 'Sell'} ${p.order.order_type} ${p.order.quantity} @ ${priceText(p.order.trigger_price)}`
  if (p.kind === 'close') return `Sell ${p.shares.toLocaleString('en-US')} shares at market.` +
    (p.managed ? ` Automation's ${p.managed.toLocaleString('en-US')} shares stay with the run.` : '') +
    (p.working ? ` ${p.working.toLocaleString('en-US')} more are already in working sell orders.` : '')
  return ''
})
const estimate = computed(() => {
  const p = pending.value
  if (p?.kind !== 'place') return ''
  const shares = validShares(p.quantity), price = Number(p.price)
  if (!shares || !(price > 0)) return ''
  const away = Number.isFinite(last.value) && last.value ? ` · ${(((price - last.value) / last.value) * 100).toFixed(2)}% from last` : ''
  return `≈ ${formatMoney(shares * price)}${away}`
})
const confirmLabel = computed(() => {
  const p = pending.value
  if (!p) return ''
  if (p.kind === 'place') return busy.value ? 'Sending…' : `Place paper ${p.side}`
  if (p.kind === 'move') return busy.value ? 'Moving…' : 'Move order'
  if (p.kind === 'cancel') return busy.value ? 'Cancelling…' : 'Cancel order'
  return busy.value ? 'Sending…' : 'Close position'
})

// --- reading the portfolio ---------------------------------------------------------------------
// One read at a time: a poll never aborts a slower one, and a change of portfolio or ticker (or unmount) bumps the
// generation so a late answer from the old scope is dropped.
let controller = null
let timer = null
let automationAt = 0
let generation = 0
let inFlight = false
let alive = true
async function refresh({ force = false } = {}) {
  const book = props.book, automationBook = props.automationBook ?? props.book
  if (!alive || (!book && !automationBook) || !symbolKey.value || (document.hidden && !force)) return
  if (inFlight && !force) return
  if (force) controller?.abort()
  const scope = generation
  const request = new AbortController()
  controller = request
  inFlight = true
  const current = () => alive && scope === generation && !request.signal.aborted
  const reads = []
  if (book) {
    reads.push(requestJson('/api/paper?' + new URLSearchParams({ book, symbol: symbolKey.value }), { signal: request.signal })
      .then(state => { if (current()) paper.value = state }).catch(() => {}))
  }
  if (automationBook && (force || Date.now() - automationAt > 10000)) {
    automationAt = Date.now()
    reads.push(requestJson('/api/paper/automation/active/' + encodeURIComponent(automationBook), { signal: request.signal })
      .then(state => { if (current()) automation.value = state }).catch(() => {}))
  }
  try { await Promise.all(reads) } finally { if (controller === request) inFlight = false }
}
function restart() {
  generation += 1
  clearInterval(timer)
  controller?.abort()
  inFlight = false
  paper.value = null
  automation.value = null
  automationAt = 0
  dismiss()
  notice.value = ''
  clearTimeout(noticeTimer)
  // A menu or drag that began on the old portfolio or ticker must not turn into a ticket on the new one.
  chart.value?.cancelInteraction?.()
  if (props.book || props.automationBook) {
    refresh({ force: true })
    timer = setInterval(refresh, 5000)
  }
}
function shown() { if (!document.hidden) refresh() }
watch(() => [props.book, props.automationBook, symbolKey.value], restart)
onMounted(() => {
  document.addEventListener('visibilitychange', shown)
  restart()
})
onBeforeUnmount(() => {
  alive = false
  generation += 1
  clearInterval(timer)
  clearTimeout(noticeTimer)
  controller?.abort()
  document.removeEventListener('visibilitychange', shown)
})

// --- chart actions -----------------------------------------------------------------------------
async function open(next) {
  if (!canTrade.value || busy.value) return
  error.value = ''
  // The ticket is bound to the portfolio and ticker it was opened on; submit refuses it after either changes.
  pending.value = { requestId: crypto.randomUUID(), book: props.book, bookName: props.bookName, symbol: symbolKey.value, ...next }
  await nextTick()
  ;(next.kind === 'place' ? firstField.value : confirmButton.value)?.focus()
}
function stage({ side, orderType, price }) {
  let remembered = null
  try { remembered = validShares(localStorage.getItem(QTY_KEY)) } catch { /* private mode */ }
  // A remembered size wins (capped at what is held for a sell); without one a sell defaults to the whole holding.
  const quantity = side === 'sell' && held.value ? Math.min(held.value.shares, remembered ?? held.value.shares) : remembered ?? 1
  const choices = hoursChoices(orderType).map(choice => choice.id)
  const preferred = hoursFor(props.market)
  open({ kind: 'place', side, orderType, price: priceText(price), quantity: String(quantity), hours: choices.includes(preferred) ? preferred : 'regular' })
}
// A line event is acted on only if that line is still on the chart now: a gesture that began before the portfolio,
// ticker or position changed must not stage a ticket from old data.
const currentLine = line => overlays.value.lines.find(item => item.id === line?.id) ?? null
function stageMove({ line, price }) {
  const now = currentLine(line)
  const order = now?.data?.order
  if (!order || !now.draggable || order.id !== line.data?.order?.id || priceText(price) === priceText(now.price)) {
    chart.value?.clearGhost()
    return
  }
  open({ kind: 'move', order, from: now.price, price })
}
function lineAction({ line, action }) {
  const now = currentLine(line)
  if (!now?.actions?.some(item => item.id === action)) return
  if (action === 'cancel' && now.data?.order) open({ kind: 'cancel', order: now.data.order })
  else if (action === 'close' && now.data?.shares > 0) open({ kind: 'close', shares: now.data.shares, managed: now.data.managed ?? 0, working: now.data.working ?? 0 })
}
function dismiss() {
  if (pending.value?.kind === 'move') chart.value?.clearGhost()
  pending.value = null
  error.value = ''
}
let noticeTimer = null
function tell(text) {
  if (!alive) return
  notice.value = text
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => { notice.value = '' }, 8000)
}
/** Why the confirmed ticket no longer matches what the chart shows now, or ''. */
function staleReason(p) {
  if (p.book !== props.book || p.symbol !== symbolKey.value) return 'The portfolio or ticker changed. Open the ticket again.'
  if (p.kind === 'move' || p.kind === 'cancel') {
    const latest = (paper.value?.orders ?? []).find(order => order.id === p.order.id)
    if (!sameOrder(p.order, latest)) return `Order #${p.order.id} changed since this ticket opened. Review it again.`
  }
  if (p.kind === 'close') {
    const own = owned.value?.own ?? 0
    if (own < p.shares) return `You now hold ${own.toLocaleString('en-US')} of your own shares to close. Review it again.`
  }
  return ''
}
async function submit() {
  const p = pending.value
  if (!p || busy.value || !canTrade.value) return
  const stale = staleReason(p)
  if (stale) {
    error.value = stale
    if (p.book !== props.book || p.symbol !== symbolKey.value) pending.value = null
    return
  }
  const scope = generation
  busy.value = true
  error.value = ''
  try {
    let result
    if (p.kind === 'place') {
      result = await placeChartOrder({ book: p.book, symbol: p.symbol, side: p.side, orderType: p.orderType, price: p.price,
        quantity: p.quantity, hours: p.hours, requestId: p.requestId })
      try { localStorage.setItem(QTY_KEY, String(validShares(p.quantity))) } catch { /* private mode */ }
      if (result?.status === 'rejected') {
        p.requestId = crypto.randomUUID()        // recorded as rejected: a corrected retry is a new order
        throw new Error(orderNotice(result))
      }
      if (scope === generation) tell(orderNotice(result, 'Paper order sent.'))
    } else if (p.kind === 'move') {
      result = await moveChartOrder(p.book, p.order, p.price)
      if (scope === generation) tell(`Paper order #${p.order.id} moved to ${priceText(p.price)}.`)
    } else if (p.kind === 'cancel') {
      await cancelChartOrder(p.book, p.order)
      if (scope === generation) tell(`Paper order #${p.order.id} cancelled.`)
    } else {
      result = await closeChartPosition({ book: p.book, symbol: p.symbol, shares: p.shares, requestId: p.requestId })
      if (result?.status === 'rejected') {
        p.requestId = crypto.randomUUID()
        throw new Error(orderNotice(result))
      }
      if (scope === generation) tell(orderNotice(result, `Sell order for ${p.symbol} sent.`))
    }
    if (pending.value === p) pending.value = null
    if (alive && scope === generation) {
      chart.value?.clearGhost()
      emit('ordered')
    }
  } catch (cause) {
    if (alive && pending.value === p) error.value = cause.message
  } finally {
    busy.value = false
    if (alive && scope === generation) await refresh({ force: true })
  }
}

defineExpose({
  resetView: () => chart.value?.resetView(),
  visibleRange: () => chart.value?.visibleRange() ?? null,
  screenshot: () => chart.value?.screenshot(),
  refresh: () => refresh({ force: true }),
})
</script>

<template>
  <div class="trading-chart">
    <PriceChart ref="chart" v-bind="$attrs" :rows="rows" :engine="engine" :overlays="overlays" :trading="canTrade"
                :watermark="symbolKey" @order-intent="stage" @order-move="stageMove" @line-action="lineAction" />
    <form v-if="pending" class="chart-ticket" role="dialog" aria-modal="false" :aria-label="heading" data-testid="chart-ticket"
          @submit.prevent="submit" @keydown.escape.stop="dismiss">
      <header><strong :class="tone">{{ heading }}</strong>
        <span class="paper-tag" title="Local paper portfolio: no real money" data-testid="chart-ticket-book">PAPER{{ pending.bookName ? ' · ' + pending.bookName : '' }}</span></header>
      <p v-if="automationRunning" class="ticket-note">Automation is running on this portfolio. This order is yours; the run does not manage it.</p>
      <template v-if="pending.kind === 'place'">
        <div class="ticket-fields">
          <label>Shares<input ref="firstField" v-model="pending.quantity" inputmode="numeric" autocomplete="off" data-testid="chart-ticket-qty"></label>
          <label>{{ pending.orderType === 'limit' ? 'Limit' : 'Stop' }} price<input v-model="pending.price" inputmode="decimal" autocomplete="off"></label>
          <label v-if="hours.length > 1">Hours<select v-model="pending.hours"><option v-for="choice in hours" :key="choice.id" :value="choice.id">{{ choice.label }}</option></select></label>
        </div>
        <p v-if="estimate" class="ticket-note">{{ estimate }}</p>
      </template>
      <p v-else class="ticket-note">{{ description }}</p>
      <p v-if="error" class="ticket-error" role="alert">{{ error }}</p>
      <div class="ticket-actions">
        <button ref="confirmButton" type="submit" :class="tone" :disabled="busy" data-testid="chart-ticket-confirm">{{ confirmLabel }}</button>
        <button type="button" :disabled="busy" @click="dismiss">Back</button>
      </div>
    </form>
    <p v-if="notice" class="chart-notice" role="status" data-testid="chart-notice">{{ notice }}</p>
  </div>
</template>

<style scoped>
.trading-chart { position: relative; }
.chart-ticket { position: absolute; z-index: 40; top: 36px; right: 72px; width: min(330px, calc(100% - 90px)); display: grid; gap: 8px; padding: 10px 12px;
  border: 1px solid var(--term-border-strong, #b4c0ca); border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff);
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.18); font-size: 12px; color: var(--term-text, #111827); }
.chart-ticket header { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.chart-ticket header strong { font-size: 13px; text-transform: capitalize; }
.chart-ticket .buy { color: var(--term-buy, #15803d); }
.chart-ticket .sell { color: var(--term-sell, #c62828); }
.paper-tag { padding: 1px 6px; border: 1px solid var(--term-border, #d5dce2); border-radius: 2px; color: var(--term-text-muted, #52606d); font-size: 10px; font-weight: 700; letter-spacing: 0.04em; }
.ticket-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(88px, 1fr)); gap: 6px; }
.ticket-fields label { display: grid; gap: 2px; color: var(--term-text-muted, #52606d); font-size: 11px; }
.ticket-fields input, .ticket-fields select { width: 100%; box-sizing: border-box; padding: 4px 6px; border: 1px solid var(--term-border, #d5dce2);
  border-radius: 2px; background: var(--term-surface-alt, #f3f5f7); color: var(--term-text, #111827); font: inherit; font-variant-numeric: tabular-nums; text-align: right; }
.ticket-note { margin: 0; color: var(--term-text-muted, #52606d); font-variant-numeric: tabular-nums; }
.ticket-error { margin: 0; color: var(--term-sell, #c62828); }
.ticket-actions { display: flex; gap: 6px; }
.ticket-actions button { padding: 5px 10px; border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff);
  color: var(--term-text, #111827); font-size: 12px; font-weight: 600; }
.ticket-actions button[type='submit'] { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent, #1d4ed8); color: #fff; }
.ticket-actions button.buy[type='submit'] { border-color: var(--term-buy, #15803d); background: var(--term-buy, #15803d); }
.ticket-actions button.sell[type='submit'] { border-color: var(--term-sell, #c62828); background: var(--term-sell, #c62828); }
.chart-notice { position: absolute; z-index: 35; top: 36px; left: 10px; margin: 0; padding: 4px 9px; border: 1px solid var(--term-border-strong, #b4c0ca);
  border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff); color: var(--term-text, #111827); font-size: 12px; box-shadow: 0 2px 8px rgba(0, 0, 0, 0.12); }
</style>
