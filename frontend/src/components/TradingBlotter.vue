<script setup>
import AutomationBadge from './AutomationBadge.vue'
import { computed, nextTick, ref, watch } from 'vue'
import { contractLabel } from '../contractLabel'
import { hoursLabel } from '../orderHours'
import {
  LOCAL_ORDER_TYPES,
  WEBULL_ORDER_TYPES,
  canModifyRemote,
  easternDateKey,
  formatMoney,
  formatPercent,
  formatPrice,
  formatQty,
  formatUtcTimestamp,
  hoursChoices,
  isSameEasternDay,
  localModifyBody,
  localModifyDraft,
  nextRovingTabIndex,
  normalizeClosedRow,
  normalizePositionRow,
  remoteModifyBody,
  remoteModifyDraft,
  sortRows,
} from '../orderTicket'

const props = defineProps({
  orders: { type: Array, default: () => [] },
  tickets: { type: Array, default: () => [] },
  positions: { type: Array, default: () => [] },
  pnl: { type: Array, default: () => [] },
  closedPositions: Object,
  closedPeriod: { type: String, default: 'daily' },
  closedError: { type: String, default: '' },
  todayKey: { type: String, default: '' },
  symbol: { type: String, default: '' },
  portfolioName: { type: String, default: '' },
  automation: Object,
  live: Boolean,
  archived: Boolean,
  book: { type: String, default: 'live' },
  remote: Boolean,
  ordersOnly: Boolean,
  historyOnly: Boolean,
  locked: Boolean,
  submitting: Boolean,
  retry: Object,
  quote: Object,
  estimated: Boolean,
  defaultTab: { type: String, default: 'history' },
  canLiquidateAi: Boolean,
  aiLiquidateState: {
    type: Object,
    default: () => ({ busy: false, preview: null, error: '', notice: '' }),
  },
  canSelectSymbol: Boolean,
})

const emit = defineEmits([
  'cancel-order',
  'modify-order',
  'cancel-remote-order',
  'modify-remote-order',
  'fill-here',
  'update:closedPeriod',
  'request-ai-liquidate',
  'confirm-ai-liquidate',
  'cancel-ai-liquidate',
  'select-symbol',
])

const RECENT_ORDER_LIMIT = 5
const eastern = { timeZone: 'America/New_York' }
const submittedFmt = new Intl.DateTimeFormat('en-US', {
  ...eastern,
  month: 'short',
  day: 'numeric',
  year: 'numeric',
  hour: 'numeric',
  minute: '2-digit',
  second: '2-digit',
  timeZoneName: 'short',
})

const activeTab = ref(props.defaultTab)
const search = ref('')
const statusFilter = ref('')
const period = ref('today')
const showOlderOrders = ref(false)
const posSort = ref({ key: 'marketValue', dir: 'desc' })
const closedSort = ref({ key: 'lastClosedAt', dir: 'desc' })
const localToday = ref(easternDateKey(new Date()))
const tabRefs = new Map()

function setTabRef(id, el) {
  if (el) tabRefs.set(id, el)
  else tabRefs.delete(id)
}

watch(() => props.defaultTab, value => { activeTab.value = value })
watch(() => props.orders, () => { localToday.value = easternDateKey(new Date()) })
watch(period, value => { if (value === 'all') showOlderOrders.value = false })

const effectiveToday = computed(() => props.todayKey || localToday.value)

const positionRows = computed(() =>
  sortRows((props.positions ?? []).map(item => normalizePositionRow(item)), posSort.value))

const openOrders = computed(() =>
  (props.orders ?? []).filter(item => item.status === 'pending'))

const openRemoteTickets = computed(() => {
  const terminal = new Set(['filled', 'cancelled', 'canceled', 'rejected', 'expired', 'failed'])
  return (props.tickets ?? []).filter(item => !terminal.has(String(item.status || '').toLowerCase()))
})

// One form at a time: `{ key, before, draft, terms, problem, sending }` of a change, or the ticket whose cancel asks first.
const editing = ref(null), asking = ref('')
const blocked = computed(() => props.locked || props.submitting || Boolean(props.retry))
/** What an open order says about itself. A form that was opened on other terms has expired. */
const localTerms = item => JSON.stringify([localModifyDraft(item), item.filled_quantity ?? null])
const remoteTerms = ticket => JSON.stringify([remoteModifyDraft(ticket), ticket.filled_qty ?? null])
function edit(key, before, terms) {
  asking.value = ''
  editing.value = editing.value?.key === key ? null : { key, before, draft: { ...before }, terms, problem: '', sending: false }
}
function send(event, target, { error, body }) {
  const form = editing.value
  form.problem = error
  if (error) return
  form.sending = true
  // The form closes only when the change was accepted: a refused one keeps what was typed.
  emit(event, { ...target, body, done: (accepted, message) => {
    if (accepted && editing.value === form) editing.value = null
    else Object.assign(form, { sending: false, problem: message || 'The order was not changed.' })
  } })
}
function sendLocal(item) {
  if (blocked.value || editing.value.terms !== localTerms(item)) return
  send('modify-order', { id: item.id }, localModifyBody(props.book, editing.value.before, editing.value.draft, { live: props.live }))
}
function sendRemote(ticket) {
  if (blocked.value || editing.value.terms !== remoteTerms(ticket)) return
  send('modify-remote-order', { ref: ticket.ref }, remoteModifyBody(props.book, editing.value.before, editing.value.draft))
}
/** The row's button. An automated order only opens or closes its confirmation here, and nothing is sent. */
function cancelTicket(ticket) {
  if (blocked.value) return
  editing.value = null
  if (ticket.automated) { asking.value = asking.value === ticket.ref ? '' : ticket.ref; return }
  asking.value = ''
  emit('cancel-remote-order', { ref: ticket.ref, automated: false })
}
/** Only the button of the confirmation reaches this. */
function confirmCancelAutomated(ticket) {
  if (blocked.value || asking.value !== ticket.ref) return
  asking.value = ''
  emit('cancel-remote-order', { ref: ticket.ref, automated: true })
}
watch(() => props.book, () => { editing.value = null; asking.value = '' })

const matchingOrders = computed(() => (props.orders ?? []).filter(o =>
  o.symbol.includes(search.value.trim().toUpperCase())
  && (!statusFilter.value || o.status === statusFilter.value)))

const visibleOrders = computed(() => matchingOrders.value.filter(o =>
  !props.live || props.archived || period.value === 'all'
  || isSameEasternDay(o.submitted_at, effectiveToday.value)))

const displayedOrders = computed(() => {
  if (!props.live || props.archived) return visibleOrders.value
  if (showOlderOrders.value) return matchingOrders.value
  return period.value === 'today' ? visibleOrders.value.slice(0, RECENT_ORDER_LIMIT) : visibleOrders.value
})

const hiddenOlderCount = computed(() =>
  props.live && !props.archived && !showOlderOrders.value
    ? Math.max(0, matchingOrders.value.length - displayedOrders.value.length)
    : 0)

const closedRows = computed(() =>
  sortRows((props.closedPositions?.items ?? []).map(item => normalizeClosedRow(item)), closedSort.value))

const tabs = computed(() => {
  const list = []
  if (props.live && !props.archived) {
    list.push({ id: 'positions', label: 'Positions', count: positionRows.value.length })
  }
  list.push({ id: 'open', label: 'Open orders', count: openOrders.value.length + openRemoteTickets.value.length })
  list.push({ id: 'history', label: 'Order history', count: (props.orders?.length ?? 0) + (props.tickets?.length ?? 0) })
  if (props.live && !props.archived) {
    list.push({ id: 'closed', label: 'Closed positions', count: closedRows.value.length })
  }
  if (props.historyOnly || !props.live) {
    list.push({ id: 'pnl', label: 'P&L ledger', count: props.pnl.length })
  }
  return list
})

watch(tabs, available => {
  if (!available.some(t => t.id === activeTab.value)) {
    activeTab.value = available[0]?.id ?? 'history'
  }
}, { immediate: true })

function setTab(id) {
  if (tabs.value.some(t => t.id === id)) activeTab.value = id
}

function resetFilters() {
  showOlderOrders.value = false
}

function toggleSort(sortRef, key) {
  if (sortRef.value.key === key) {
    sortRef.value = { key, dir: sortRef.value.dir === 'asc' ? 'desc' : 'asc' }
  } else {
    sortRef.value = { key, dir: key === 'symbol' ? 'asc' : 'desc' }
  }
}

function sortIndicator(sortState, key) {
  if (sortState.key !== key) return ''
  return sortState.dir === 'asc' ? '↑' : '↓'
}

function onTabKeydown(event, index) {
  const nextIndex = nextRovingTabIndex(index, event.key, tabs.value.length)
  if (nextIndex === null) return
  event.preventDefault()
  const nextTab = tabs.value[nextIndex]
  activeTab.value = nextTab.id
  nextTick(() => tabRefs.get(nextTab.id)?.focus())
}

defineExpose({ setTab, resetFilters })
</script>

<template>
  <div class="term-blotter-col" @keydown.esc="emit('cancel-ai-liquidate')">
    <div class="term-blotter-head">
      <div class="term-tabs" role="tablist" aria-label="Trading blotter">
        <button
          v-for="(tab, idx) in tabs"
          :key="tab.id"
          :ref="(el) => setTabRef(tab.id, el)"
          type="button"
          role="tab"
          class="term-tab"
          :id="`blotter-tab-${tab.id}`"
          :aria-selected="activeTab === tab.id"
          :aria-controls="`blotter-panel-${tab.id}`"
          :tabindex="activeTab === tab.id ? 0 : -1"
          @click="activeTab = tab.id"
          @keydown="onTabKeydown($event, idx)"
        >
          {{ tab.label }}
          <span class="term-tab-count">{{ tab.count }}</span>
        </button>
      </div>
      <a v-if="ordersOnly" class="term-label" href="/?source=paper" style="text-decoration: underline;">
        Full portfolio
      </a>
    </div>

    <!-- POSITIONS TAB -->
    <div
      v-if="activeTab === 'positions'"
      id="blotter-panel-positions"
      role="tabpanel"
      aria-labelledby="blotter-tab-positions"
    >
      <div v-if="canLiquidateAi && !remote" class="term-blotter-tools">
        <span class="term-label">{{ portfolioName || 'Portfolio' }} holdings <AutomationBadge :automation="automation" dot-only /></span>
        <button
          type="button"
          class="term-row-btn term-row-btn-danger"
          style="margin-left: auto;"
          :disabled="aiLiquidateState.busy || locked"
          @click="emit('request-ai-liquidate')"
        >
          Liquidate AI positions…
        </button>
      </div>

      <div
        v-if="aiLiquidateState.preview?.length"
        class="term-confirm-box sell"
        style="margin: 8px 12px;"
        role="region"
        aria-label="Confirm AI position liquidation"
        data-testid="ai-liquidate-confirm"
      >
        <div class="term-confirm-head">Confirm AI liquidation · {{ portfolioName }} <AutomationBadge :automation="automation" dot-only /></div>
        <p class="term-confirm-summary">
          {{ aiLiquidateState.preview.map(o => `${o.qty} × ${contractLabel(o.code)}`).join(' · ') }}
        </p>
        <p class="term-confirm-meta">
          Stops active automation, cancels pending automated orders, and submits close orders.
        </p>
        <div class="term-confirm-actions">
          <button
            type="button"
            class="term-submit-btn sell"
            :disabled="aiLiquidateState.busy"
            @click="emit('confirm-ai-liquidate')"
          >
            Confirm liquidate
          </button>
          <button
            type="button"
            class="term-confirm-cancel"
            :disabled="aiLiquidateState.busy"
            @click="emit('cancel-ai-liquidate')"
          >
            Cancel
          </button>
        </div>
      </div>

      <p v-if="aiLiquidateState.notice" class="term-status-bar" style="margin: 8px 12px;" role="status">
        {{ aiLiquidateState.notice }}
      </p>
      <p v-if="aiLiquidateState.error" class="term-alert-bar" style="margin: 8px 12px;" role="alert">
        {{ aiLiquidateState.error }}
      </p>

      <p v-if="!positionRows.length" class="term-empty">No open positions.</p>
      <div v-else class="term-blotter-scroll">
        <table class="term-table" aria-label="Blotter positions">
          <thead>
            <tr>
              <th scope="col" class="col-left">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'symbol')">
                  Symbol {{ sortIndicator(posSort, 'symbol') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'shares')">
                  Qty {{ sortIndicator(posSort, 'shares') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'avgCost')">
                  Avg cost {{ sortIndicator(posSort, 'avgCost') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'last')">
                  Last {{ sortIndicator(posSort, 'last') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'marketValue')">
                  Mkt value {{ sortIndicator(posSort, 'marketValue') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'openPnl')">
                  Open P&amp;L {{ sortIndicator(posSort, 'openPnl') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(posSort, 'openPnlPct')">
                  Open % {{ sortIndicator(posSort, 'openPnlPct') }}
                </button>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in positionRows" :key="row.symbol">
              <th scope="row" class="col-left" :title="row.symbol">
                <button
                  v-if="canSelectSymbol && !row.isOption"
                  type="button"
                  class="term-symbol-btn"
                  @click="emit('select-symbol', row.symbol)"
                >
                  {{ row.displaySymbol }}
                </button>
                <span v-else class="term-mono" style="font-weight: 700;">{{ row.displaySymbol }}</span>
              </th>
              <td class="num">{{ formatQty(row.shares) }}</td>
              <td class="num">{{ formatPrice(row.avgCost) }}</td>
              <td class="num">{{ formatPrice(row.last) }}</td>
              <td class="num">{{ formatMoney(row.marketValue) }}</td>
              <td
                class="num"
                :class="{
                  'positive-change': row.tone === 'positive',
                  'negative-change': row.tone === 'negative',
                }"
              >
                {{ row.openPnl == null ? '—' : formatMoney(row.openPnl, { signed: true }) }}
              </td>
              <td
                class="num"
                :class="{
                  'positive-change': row.tone === 'positive',
                  'negative-change': row.tone === 'negative',
                }"
              >
                {{ formatPercent(row.openPnlPct) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="estimated" class="term-blotter-footer">
        <span class="term-quote-meta">Some values use imported cost until a market price is recorded.</span>
      </div>
    </div>

    <!-- OPEN ORDERS TAB -->
    <div
      v-if="activeTab === 'open'"
      id="blotter-panel-open"
      role="tabpanel"
      aria-labelledby="blotter-tab-open"
    >
      <p v-if="!openOrders.length && !openRemoteTickets.length" class="term-empty">No open orders.</p>
      <div v-else class="term-blotter-scroll">
        <table class="term-table" aria-label="Open orders">
          <thead>
            <tr>
              <th scope="col" class="col-left">ID</th>
              <th scope="col" class="col-left">Symbol</th>
              <th scope="col" class="col-left">Side / Type</th>
              <th scope="col">Qty</th>
              <th scope="col">Trigger</th>
              <th scope="col" class="col-left">Origin</th>
              <th scope="col" class="col-left">Submitted (ET)</th>
              <th scope="col">Action</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="item in openOrders" :key="item.id">
            <tr :class="{ 'pending-order': item.manual }">
              <td class="col-left term-mono">#{{ item.id }}</td>
              <th scope="row" class="col-left term-mono" style="font-weight: 700;">{{ item.symbol }}</th>
              <td class="col-left">
                <span class="term-tag" :class="item.side === 'buy' ? 'term-tag-buy' : 'term-tag-sell'">
                  {{ (item.action || item.side).toUpperCase() }}
                </span>
                {{ item.order_type }}
                <small v-if="item.hours || (live && item.order_type === 'market')" class="term-quote-meta">· {{ hoursLabel(item.hours ?? 'regular') }}</small>
              </td>
              <td class="num">{{ item.quantity ?? '—' }}</td>
              <td class="num">{{ item.trigger_price ? formatPrice(item.trigger_price) : 'Market' }}</td>
              <td class="col-left">
                <span v-if="item.origin && item.origin !== 'Manual'" class="term-tag term-tag-auto">AUTO</span>
                {{ item.origin || 'Manual' }}
              </td>
              <td class="col-left term-mono">{{ submittedFmt.format(new Date(item.submitted_at)) }}</td>
              <td>
                <button
                  v-if="item.manual && !archived"
                  type="button"
                  class="term-row-btn term-row-btn-danger"
                  :disabled="locked || submitting || Boolean(retry)"
                  @click="emit('cancel-order', item.id)"
                >
                  Cancel order #{{ item.id }}
                </button>
                <button
                  v-if="item.manual && !archived"
                  type="button"
                  class="term-row-btn"
                  style="margin-left: 4px;"
                  :disabled="blocked"
                  :aria-expanded="editing?.key === item.id"
                  data-testid="paper-modify"
                  @click="edit(item.id, localModifyDraft(item), localTerms(item))"
                >
                  Modify…
                </button>
                <button
                  v-if="!live && !archived && quote && item.manual && item.order_type === 'market'"
                  type="button"
                  class="term-row-btn"
                  style="margin-left: 4px;"
                  :disabled="locked || submitting || Boolean(retry)"
                  @click="emit('fill-here', item.id)"
                >
                  Fill order #{{ item.id }} now at {{ formatMoney(quote.price) }}
                </button>
              </td>
            </tr>
            <tr v-if="editing?.key === item.id && item.manual && !archived">
              <td colspan="8" class="col-left term-edit-cell">
                <div class="term-edit" role="group" :aria-label="`Change order #${item.id}`" data-testid="paper-modify-form">
                  <label v-if="item.quantity != null">Quantity<input v-model="editing.draft.quantity" inputmode="numeric" autocomplete="off"></label>
                  <label>Order type<select v-model="editing.draft.type"><option v-for="[id, label] in LOCAL_ORDER_TYPES" :key="id" :value="id">{{ label }}</option></select></label>
                  <label v-if="editing.draft.type !== 'market'">Trigger price<input v-model="editing.draft.price" inputmode="decimal" autocomplete="off"></label>
                  <label v-if="live && editing.draft.type !== 'market'">Hours<select v-model="editing.draft.hours"><option v-for="choice in hoursChoices(editing.draft.type)" :key="choice.id" :value="choice.id">{{ choice.label }}</option></select></label>
                  <button type="button" class="term-row-btn" :disabled="blocked || editing.sending || editing.terms !== localTerms(item)" @click="sendLocal(item)">Change order</button>
                  <button type="button" class="term-row-btn" @click="editing = null">Keep it</button>
                  <p v-if="editing.terms !== localTerms(item)" role="alert" data-testid="modify-expired">This order changed while the form was open. Close it and open it again.</p>
                  <p v-if="editing.problem" role="alert">{{ editing.problem }}</p>
                </div>
              </td>
            </tr>
            </template>
            <template v-for="(ticket, idx) in openRemoteTickets" :key="ticket.ref ?? 'ticket-' + idx">
            <tr>
              <td class="col-left term-mono">T{{ idx + 1 }}</td>
              <th scope="row" class="col-left term-mono" :title="ticket.code">{{ contractLabel(ticket.code) }}</th>
              <td class="col-left">
                <span class="term-tag" :class="String(ticket.side).toUpperCase() === 'BUY' ? 'term-tag-buy' : 'term-tag-sell'">
                  {{ ticket.side }}
                </span>
                {{ ticket.status }}
                <small v-if="ticket.hours" class="term-quote-meta">· {{ hoursLabel(ticket.hours) }}</small>
              </td>
              <td class="num">{{ ticket.qty }}</td>
              <td class="num">{{ ticket.price ? formatPrice(ticket.price) : '—' }}</td>
              <td class="col-left">
                <span v-if="ticket.automated" class="term-tag term-tag-auto">AUTO</span>
                {{ ticket.automated ? 'Auto' : 'Manual' }}
              </td>
              <td class="col-left term-mono">{{ new Date(ticket.submitted).toLocaleString() }}</td>
              <td>
                <template v-if="ticket.ref && !archived">
                  <button
                    type="button"
                    class="term-row-btn term-row-btn-danger"
                    :disabled="blocked"
                    data-testid="webull-cancel"
                    @click="cancelTicket(ticket)"
                  >
                    Cancel
                  </button>
                  <button
                    v-if="canModifyRemote(ticket)"
                    type="button"
                    class="term-row-btn"
                    style="margin-left: 4px;"
                    :disabled="blocked"
                    :aria-expanded="editing?.key === ticket.ref"
                    data-testid="webull-modify"
                    @click="edit(ticket.ref, remoteModifyDraft(ticket), remoteTerms(ticket))"
                  >
                    Modify…
                  </button>
                </template>
                <span v-else class="term-quote-meta">Broker</span>
              </td>
            </tr>
            <tr v-if="ticket.warning">
              <td colspan="8" class="col-left term-edit-cell">
                <div class="term-edit">
                  <p class="term-alert-bar" role="alert" data-testid="webull-ticket-warning">{{ ticket.warning }}</p>
                </div>
              </td>
            </tr>
            <tr v-if="ticket.ref && asking === ticket.ref && !archived">
              <td colspan="8" class="col-left term-edit-cell">
                <div class="term-edit" role="group" aria-label="Confirm cancelling an automated order" data-testid="webull-cancel-confirm">
                  <p>Automation placed this order. Cancel it anyway?</p>
                  <button type="button" class="term-row-btn term-row-btn-danger" :disabled="blocked" data-testid="webull-cancel-automated" @click="confirmCancelAutomated(ticket)">Cancel automated order</button>
                  <button type="button" class="term-row-btn" @click="asking = ''">Keep it</button>
                </div>
              </td>
            </tr>
            <tr v-if="editing?.key === ticket.ref && canModifyRemote(ticket) && !archived">
              <td colspan="8" class="col-left term-edit-cell">
                <div class="term-edit" role="group" :aria-label="`Change the order for ${ticket.code}`" data-testid="webull-modify-form">
                  <label>Quantity<input v-model="editing.draft.quantity" inputmode="numeric" autocomplete="off"></label>
                  <label>Order type<select v-model="editing.draft.type"><option value="">As it is</option><option v-for="[id, label] in WEBULL_ORDER_TYPES" :key="id" :value="id">{{ label }}</option></select></label>
                  <label v-if="!editing.draft.type || editing.draft.type.includes('limit')">Limit price<input v-model="editing.draft.limit" inputmode="decimal" autocomplete="off" placeholder="As it is"></label>
                  <label v-if="!editing.draft.type || editing.draft.type.startsWith('stop')">Stop price<input v-model="editing.draft.stop" inputmode="decimal" autocomplete="off" placeholder="As it is"></label>
                  <label>Time in force<select v-model="editing.draft.tif"><option value="">As it is</option><option value="day">Day</option><option value="gtc">GTC</option></select></label>
                  <button type="button" class="term-row-btn" :disabled="blocked || editing.sending || editing.terms !== remoteTerms(ticket)" @click="sendRemote(ticket)">Change order</button>
                  <button type="button" class="term-row-btn" @click="editing = null">Keep it</button>
                  <p v-if="editing.terms !== remoteTerms(ticket)" role="alert" data-testid="modify-expired">This order changed while the form was open. Close it and open it again.</p>
                  <p v-if="editing.problem" role="alert">{{ editing.problem }}</p>
                </div>
              </td>
            </tr>
            </template>
          </tbody>
        </table>
      </div>
    </div>

    <!-- ORDER HISTORY TAB -->
    <div
      v-if="activeTab === 'history'"
      id="blotter-panel-history"
      role="tabpanel"
      aria-labelledby="blotter-tab-history"
    >
      <div v-if="orders.length" class="term-blotter-tools">
        <label v-if="live && !archived">
          Submitted (ET)
          <select v-model="period">
            <option value="today">Today</option>
            <option value="all">All</option>
          </select>
        </label>
        <label>
          Find ticker
          <input v-model="search" placeholder="All symbols" autocomplete="off">
        </label>
        <label>
          Status
          <select v-model="statusFilter">
            <option value="">All orders</option>
            <option v-for="s in ['pending', 'filled', 'cancelled', 'rejected']" :key="s" :value="s">{{ s }}</option>
          </select>
        </label>
      </div>

      <p v-if="!orders.length && !tickets.length" class="term-empty">No paper orders yet.</p>
      <p v-else-if="orders.length && !displayedOrders.length" class="term-empty">
        {{ live && !archived && period === 'today' && !showOlderOrders ? 'No matching orders today.' : 'No matching orders.' }}
      </p>

      <div v-if="displayedOrders.length" class="term-blotter-scroll">
        <table class="term-table" aria-label="Order history">
          <thead>
            <tr>
              <th scope="col" class="col-left">Submitted (ET)</th>
              <th scope="col" class="col-left">ID</th>
              <th scope="col" class="col-left">Symbol</th>
              <th scope="col" class="col-left">Side / Type</th>
              <th scope="col">Qty</th>
              <th scope="col" class="col-left">Status</th>
              <th scope="col">Fill price</th>
              <th scope="col">Total</th>
              <th scope="col" class="col-left">Origin</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="o in displayedOrders" :key="o.id" class="order-line">
              <td class="col-left term-mono">
                <time :datetime="o.submitted_at">{{ submittedFmt.format(new Date(o.submitted_at)) }}</time>
              </td>
              <td class="col-left term-mono">#{{ o.id }}</td>
              <th scope="row" class="col-left term-mono" style="font-weight: 700;">{{ o.symbol }}</th>
              <td class="col-left">
                <span class="term-tag" :class="o.side === 'buy' ? 'term-tag-buy' : 'term-tag-sell'">
                  {{ o.side.toUpperCase() }}
                </span>
                {{ o.order_type }}
                <span v-if="o.trigger_price" class="term-mono">{{ formatPrice(o.trigger_price) }}</span>
                <small v-if="o.hours" class="term-quote-meta">· {{ hoursLabel(o.hours) }}</small>
              </td>
              <td class="num">{{ o.quantity ?? '—' }}</td>
              <td class="col-left">
                <strong>{{ o.status }}</strong>
                <span v-if="o.reason && !o.price" class="term-quote-meta"> · {{ o.reason }}</span>
              </td>
              <td class="num">{{ o.price ? formatPrice(o.price) : '—' }}</td>
              <td class="num">{{ o.price && o.quantity ? formatMoney(Number(o.price) * Number(o.quantity)) : '—' }}</td>
              <td class="col-left">
                <span v-if="o.origin && o.origin !== 'Manual'" class="term-tag term-tag-auto">AUTO</span>
                {{ o.origin || 'Manual' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="live && !archived && (hiddenOlderCount > 0 || showOlderOrders)" class="older-orders-bar">
        <button
          type="button"
          class="older-orders-toggle"
          :aria-expanded="showOlderOrders"
          @click="showOlderOrders = !showOlderOrders"
        >
          {{ showOlderOrders ? 'Hide older orders' : `Show older orders (${hiddenOlderCount})` }}
        </button>
      </div>

      <section v-if="tickets.length" style="border-top: 1px solid var(--term-border);">
        <div class="term-blotter-tools">
          <span class="term-label">{{ remote ? 'Recent Webull paper orders' : 'Option orders' }}</span>
        </div>
        <div class="term-blotter-scroll">
          <table class="term-table" aria-label="Option and broker tickets">
            <thead>
              <tr>
                <th scope="col" class="col-left">Contract</th>
                <th scope="col" class="col-left">Side</th>
                <th scope="col">Qty</th>
                <th scope="col" class="col-left">Status</th>
                <th scope="col">Price</th>
                <th scope="col" class="col-left">Submitted</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(o, i) in tickets" :key="i">
                <th scope="row" class="col-left term-mono" :title="o.code">{{ contractLabel(o.code) }}</th>
                <td class="col-left">
                  <span class="term-tag" :class="String(o.side).toUpperCase() === 'BUY' ? 'term-tag-buy' : 'term-tag-sell'">
                    {{ o.side }}
                  </span>
                  <span v-if="o.automated" class="term-tag term-tag-auto" style="margin-left: 4px;">AUTO</span>
                </td>
                <td class="num">{{ o.qty }}</td>
                <td class="col-left">
                  {{ o.status }} <small v-if="o.hours" class="term-quote-meta">· {{ hoursLabel(o.hours) }}</small>
                  <p v-if="o.warning" class="term-alert-bar" style="margin: 4px 0 0;" role="alert">{{ o.warning }}</p>
                </td>
                <td class="num">{{ o.price ? formatPrice(o.price) : '—' }}</td>
                <td class="col-left term-mono">{{ new Date(o.submitted).toLocaleString() }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <details v-if="orders.length" class="term-subdetails">
        <summary>Detailed order records</summary>
        <div class="term-blotter-scroll" style="margin-top: 6px;">
          <table class="term-table" aria-label="Paper orders">
            <thead>
              <tr>
                <th scope="col" class="col-left">ID</th>
                <th scope="col" class="col-left">Submitted (UTC)</th>
                <th scope="col" class="col-left">Symbol</th>
                <th scope="col" class="col-left">Action</th>
                <th scope="col">Shares</th>
                <th scope="col" class="col-left">Status</th>
                <th scope="col">Fill price</th>
                <th scope="col">Obs</th>
                <th scope="col" class="col-left">Executed (UTC)</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in displayedOrders" :key="'det-' + item.id">
                <td class="col-left term-mono">
                  {{ item.id }}
                  <span v-if="item.origin && item.origin !== 'Manual'" class="term-tag term-tag-auto">AUTO</span>
                </td>
                <td class="col-left term-mono">{{ formatUtcTimestamp(item.submitted_at) }}</td>
                <td class="col-left term-mono">{{ item.symbol }}</td>
                <td class="col-left">
                  {{ item.action }} · {{ item.order_type }}
                  <strong v-if="item.trigger_price">{{ formatPrice(item.trigger_price) }}</strong>
                </td>
                <td class="num">{{ item.quantity ?? '—' }}</td>
                <td class="col-left">{{ item.status }}<template v-if="item.reason"> · {{ item.reason }}</template></td>
                <td class="num">{{ item.price ? formatMoney(item.price) : '—' }}</td>
                <td class="num">{{ item.observation_id ?? '—' }}</td>
                <td class="col-left term-mono">{{ formatUtcTimestamp(item.executed_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </details>
    </div>

    <!-- CLOSED POSITIONS TAB -->
    <div
      v-if="activeTab === 'closed'"
      id="blotter-panel-closed"
      role="tabpanel"
      aria-labelledby="blotter-tab-closed"
    >
      <div class="term-blotter-tools">
        <label>
          Period
          <select
            :value="closedPeriod"
            aria-label="Closed positions period"
            @change="emit('update:closedPeriod', $event.target.value)"
          >
            <option value="daily">Daily</option>
            <option value="weekly">Weekly</option>
            <option value="monthly">Monthly</option>
            <option value="all">All time</option>
          </select>
        </label>
        <div
          v-if="closedPositions?.items?.length"
          class="term-mono"
          style="margin-left: auto; font-size: 12px; font-weight: 700;"
          :class="{
            'positive-change': Number(closedPositions.total_gain) > 0,
            'negative-change': Number(closedPositions.total_gain) < 0,
          }"
        >
          Realized {{ formatMoney(closedPositions.total_gain, { signed: true }) }}
          <span v-if="closedPositions.total_gain_percent != null">
            ({{ formatPercent(closedPositions.total_gain_percent) }})
          </span>
        </div>
      </div>

      <p v-if="closedError" class="term-alert-bar" style="margin: 8px 12px;" role="alert">{{ closedError }}</p>
      <p v-else-if="!closedPositions" class="term-empty">Loading closed positions…</p>
      <p v-else-if="!closedRows.length" class="term-empty">
        No closed positions {{ closedPeriod === 'daily' ? 'today' : closedPeriod === 'weekly' ? 'in the last 7 days' : closedPeriod === 'monthly' ? 'in the last 30 days' : 'yet' }}.
      </p>
      <div v-else class="term-blotter-scroll">
        <table class="term-table" aria-label="Closed positions">
          <thead>
            <tr>
              <th scope="col" class="col-left">
                <button type="button" class="term-sort-btn" @click="toggleSort(closedSort, 'symbol')">
                  Symbol {{ sortIndicator(closedSort, 'symbol') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(closedSort, 'shares')">
                  Qty {{ sortIndicator(closedSort, 'shares') }}
                </button>
              </th>
              <th scope="col">Trades</th>
              <th scope="col">Cost</th>
              <th scope="col">Proceeds</th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(closedSort, 'gain')">
                  Realized {{ sortIndicator(closedSort, 'gain') }}
                </button>
              </th>
              <th scope="col">
                <button type="button" class="term-sort-btn" @click="toggleSort(closedSort, 'gainPct')">
                  Return % {{ sortIndicator(closedSort, 'gainPct') }}
                </button>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in closedRows" :key="row.raw.instrument + ':' + row.symbol">
              <th scope="row" class="col-left term-mono" style="font-weight: 700;" :title="row.symbol">
                {{ row.displaySymbol }}
              </th>
              <td class="num">{{ formatQty(row.shares) }}</td>
              <td class="num">{{ row.trades }}</td>
              <td class="num">{{ formatMoney(row.cost) }}</td>
              <td class="num">{{ formatMoney(row.proceeds) }}</td>
              <td
                class="num"
                :class="{
                  'positive-change': row.tone === 'positive',
                  'negative-change': row.tone === 'negative',
                }"
              >
                {{ formatMoney(row.gain, { signed: true }) }}
              </td>
              <td
                class="num"
                :class="{
                  'positive-change': row.tone === 'positive',
                  'negative-change': row.tone === 'negative',
                }"
              >
                {{ formatPercent(row.gainPct) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- P&L LEDGER TAB -->
    <div
      v-if="activeTab === 'pnl'"
      id="blotter-panel-pnl"
      role="tabpanel"
      aria-labelledby="blotter-tab-pnl"
    >
      <p v-if="!pnl.length" class="term-empty">No valuations yet.</p>
      <div v-else class="term-blotter-scroll">
        <table class="term-table" aria-label="Paper profit and loss">
          <thead>
            <tr>
              <th scope="col" class="col-left">Event time</th>
              <th scope="col" class="col-left">Symbol</th>
              <th scope="col" class="col-left">Price source</th>
              <th scope="col" class="col-left">Price time</th>
              <th scope="col">Price</th>
              <th scope="col">Cash</th>
              <th scope="col">Shares</th>
              <th scope="col">Realized</th>
              <th scope="col">Unrealized</th>
              <th scope="col">Total P&amp;L</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in pnl" :key="item.id">
              <td class="col-left term-mono">{{ formatUtcTimestamp(item.event_time) }}</td>
              <td class="col-left term-mono">{{ item.symbol }}</td>
              <td class="col-left">{{ item.event }}</td>
              <td class="col-left term-mono">{{ formatUtcTimestamp(item.price_time) }}</td>
              <td class="num">{{ formatMoney(item.price) }}</td>
              <td class="num">{{ formatMoney(item.cash) }}</td>
              <td class="num">{{ item.shares }}</td>
              <td class="num">{{ formatMoney(item.realized) }}</td>
              <td class="num">{{ formatMoney(item.unrealized) }}</td>
              <td class="num">{{ formatMoney(item.total) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Replay keeps P&L ledger directly accessible when not on the P&L tab -->
    <section v-if="!live && activeTab !== 'pnl' && pnl.length" style="border-top: 1px solid var(--term-border);">
      <div class="term-blotter-tools">
        <span class="term-label">P&amp;L valuation ledger</span>
      </div>
      <div class="term-blotter-scroll">
        <table class="term-table" aria-label="Paper profit and loss">
          <thead>
            <tr>
              <th scope="col" class="col-left">Event time</th>
              <th scope="col" class="col-left">Symbol</th>
              <th scope="col" class="col-left">Price source</th>
              <th scope="col" class="col-left">Price time</th>
              <th scope="col">Price</th>
              <th scope="col">Cash</th>
              <th scope="col">Shares</th>
              <th scope="col">Realized</th>
              <th scope="col">Unrealized</th>
              <th scope="col">Total P&amp;L</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in pnl" :key="'replay-' + item.id">
              <td class="col-left term-mono">{{ formatUtcTimestamp(item.event_time) }}</td>
              <td class="col-left term-mono">{{ item.symbol }}</td>
              <td class="col-left">{{ item.event }}</td>
              <td class="col-left term-mono">{{ formatUtcTimestamp(item.price_time) }}</td>
              <td class="num">{{ formatMoney(item.price) }}</td>
              <td class="num">{{ formatMoney(item.cash) }}</td>
              <td class="num">{{ item.shares }}</td>
              <td class="num">{{ formatMoney(item.realized) }}</td>
              <td class="num">{{ formatMoney(item.unrealized) }}</td>
              <td class="num">{{ formatMoney(item.total) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<style scoped>
.term-edit-cell { white-space:normal; }
/* It stays in view while the wide table scrolls under it. */
.term-edit { position:sticky; left:0; display:flex; flex-wrap:wrap; align-items:end; gap:8px; max-width:min(100%, calc(100vw - 48px)); padding:6px 0; }
.term-edit label { display:grid; gap:2px; font-size:11.5px; color:var(--term-text-muted); }
.term-edit :is(input, select) { width:120px; min-height:28px; padding:2px 6px; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); background:var(--term-surface); color:var(--term-text); font:inherit; }
.term-edit p { flex:1 1 100%; margin:0; }
.term-edit p[role=alert] { color:var(--term-neg); }
</style>
