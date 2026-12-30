<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../../api'
import { eventPayoff, formatPriceByAsset, formatUsd } from '../../markets'
import BullChart from '../BullChart.vue'
import ExplainButton from '../ExplainButton.vue'
import MarketPrimer from './MarketPrimer.vue'
import MaAccountBar from './MaAccountBar.vue'
import MaAutomationPanel from './MaAutomationPanel.vue'

const props = defineProps({ profile: { type: Object, required: true } })
const emit = defineEmits(['changed'])

const strategies = ref([])
const marketStatus = ref(null)
const events = ref([])
const accounts = ref([])
const selectedAccountId = ref('')
const accountState = ref(null)
const selectedSymbol = ref('')
const venue = ref('all')
const category = ref('all')
const search = ref('')
const bars = ref([])
const loading = ref(true)
const barsLoading = ref(false)
const ordering = ref(false)
const error = ref('')
const orderMsg = ref('')
let pollTimer = null
let alive = true
let stateTicket = 0
let barsTicket = 0

const ticket = reactive({
  outcome: 'yes',
  contracts: 25,
  orderType: 'market',
  limitCents: 50,
})

const selectedEvent = computed(() => events.value.find(e => e.symbol === selectedSymbol.value) ?? events.value[0] ?? null)
const availableSymbols = computed(() => events.value.slice(0, 14).map(e => e.symbol))
const yesProb = computed(() => Number(selectedEvent.value?.mark ?? 0.5))
const noProb = computed(() => Math.max(0.01, Math.min(0.99, Number((1 - yesProb.value).toFixed(4)))))
const contractPrice = computed(() => {
  if (ticket.orderType === 'limit') {
    return Math.max(0.01, Math.min(0.99, Number(ticket.limitCents || 50) / 100))
  }
  const ev = selectedEvent.value
  if (!ev) return 0.5
  return ticket.outcome === 'yes' ? Number(ev.ask || ev.mark || 0.5) : Number(ev.no_ask || (1 - (ev.bid || ev.mark || 0.5)))
})
const payoff = computed(() => eventPayoff(contractPrice.value, ticket.contracts))
const probFmt = value => formatPriceByAsset('events', value)

async function loadMetaAndEvents() {
  try {
    const query = new URLSearchParams({ venue: venue.value, category: category.value, q: search.value.trim() })
    const [m, q] = await Promise.all([
      requestJson('/api/markets/events/meta'),
      requestJson('/api/markets/events/quotes?' + query),
    ])
    strategies.value = m.strategies ?? []
    marketStatus.value = q.status || m.status
    events.value = q.quotes ?? []
    if (!events.value.some(e => e.symbol === selectedSymbol.value)) {
      selectedSymbol.value = events.value[0]?.symbol ?? ''
    }
  } catch (err) {
    error.value = err.message
  }
}

async function loadAccounts(preferredId = '') {
  if (!props.profile?.id) return
  try {
    const res = await requestJson('/api/markets/events/accounts?profile_id=' + encodeURIComponent(props.profile.id))
    accounts.value = res.accounts ?? []
    if (preferredId && accounts.value.some(a => a.id === preferredId)) selectedAccountId.value = preferredId
    else if (!accounts.value.some(a => a.id === selectedAccountId.value)) selectedAccountId.value = accounts.value[0]?.id ?? ''
    if (selectedAccountId.value) await loadAccountState()
    else accountState.value = null
  } catch (err) {
    error.value = err.message
  }
}

async function loadAccountState() {
  if (!selectedAccountId.value) { accountState.value = null; return }
  const id = selectedAccountId.value, ticket = ++stateTicket
  try {
    const data = await requestJson(`/api/markets/accounts/${encodeURIComponent(id)}/state`)
    if (alive && ticket === stateTicket && id === selectedAccountId.value) accountState.value = data
  } catch (err) {
    if (alive && ticket === stateTicket) error.value = err.message
  }
}

async function loadBars() {
  const ev = selectedEvent.value
  if (!ev) { bars.value = []; return }
  const sym = ev.symbol, ticket = ++barsTicket
  barsLoading.value = true
  try {
    const q = new URLSearchParams({ symbol: sym, interval: '1h' })
    const res = await requestJson('/api/markets/events/bars?' + q)
    if (!alive || ticket !== barsTicket || sym !== selectedEvent.value?.symbol) return
    bars.value = (res.bars ?? []).map(b => ({ ...b, ended: true }))
  } catch {
    if (alive && ticket === barsTicket) bars.value = []
  } finally {
    if (alive && ticket === barsTicket) barsLoading.value = false
  }
}

async function placeOrder() {
  orderMsg.value = ''
  error.value = ''
  const ev = selectedEvent.value
  if (!selectedAccountId.value) { error.value = 'Create or select an Events paper account first.'; return }
  if (!ev) { error.value = 'Select an event contract first.'; return }
  ordering.value = true
  try {
    const side = ticket.outcome === 'yes' ? 'buy_yes' : 'buy_no'
    const res = await postJson(`/api/markets/accounts/${encodeURIComponent(selectedAccountId.value)}/orders`, {
      symbol: ev.symbol,
      side,
      quantity: Math.floor(Number(ticket.contracts)),
      order_type: ticket.orderType,
      limit_price: ticket.orderType === 'limit' ? contractPrice.value : null,
      request_id: crypto.randomUUID(),
    })
    orderMsg.value = `Paper ${side.toUpperCase()} ${res.quantity || ticket.contracts} × ${ev.symbol} (${res.status || 'submitted'}) @ ${probFmt(res.fill_price || contractPrice.value)}`
    await loadAccounts(selectedAccountId.value)
    await loadAccountState()
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally {
    ordering.value = false
  }
}

async function refreshAll() {
  await Promise.all([loadMetaAndEvents(), loadAccounts(selectedAccountId.value)])
  await loadBars()
  loading.value = false
}

watch(selectedSymbol, loadBars)
watch([venue, category], loadMetaAndEvents)
watch(selectedAccountId, loadAccountState)
watch(() => props.profile?.id, () => { selectedAccountId.value = ''; refreshAll() })

onMounted(async () => {
  alive = true
  await refreshAll()
  if (!alive) return
  pollTimer = setInterval(() => {
    if (!document.hidden && alive && selectedAccountId.value) loadAccountState()
  }, 20000)
})
onBeforeUnmount(() => { alive = false; clearInterval(pollTimer) })
</script>

<template>
  <div class="ma-workspace numeric" data-testid="events-workspace">
    <div class="ma-head">
      <div>
        <span class="eyebrow">PAPER MONEY · BINARY PREDICTION MARKETS</span>
        <h1>◎ Events (Kalshi &amp; Polymarket)</h1>
      </div>
      <div class="ma-head-meta">
        <span class="status-pill open">● {{ marketStatus?.label || '24/7 Open' }}</span>
        <button type="button" @click="refreshAll">Refresh</button>
      </div>
    </div>

    <MarketPrimer asset-class="events" />
    <MaAccountBar asset-class="events" asset-label="Events" :profile="profile"
                  :accounts="accounts" :selected-id="selectedAccountId"
                  @select="selectedAccountId = $event" @changed="id => { loadAccounts(id); emit('changed') }" />

    <section class="panel ev-filters">
      <label><span>Venue</span>
        <select v-model="venue">
          <option value="all">All Venues (Kalshi + Polymarket)</option>
          <option value="kalshi">Kalshi (CFTC)</option>
          <option value="polymarket">Polymarket</option>
        </select>
      </label>
      <label><span>Category</span>
        <select v-model="category">
          <option value="all">All Categories</option>
          <option value="Economics">Economics / Macro</option>
          <option value="Politics">Politics</option>
          <option value="Crypto">Crypto</option>
          <option value="Sports">Sports</option>
        </select>
      </label>
      <label class="grow"><span>Search event questions</span>
        <input v-model="search" type="search" placeholder="CPI, Fed, rate cut, election…" @keydown.enter="loadMetaAndEvents">
      </label>
      <button type="button" @click="loadMetaAndEvents">Search</button>
    </section>

    <p v-if="error" class="ma-err" role="alert">{{ error }}</p>
    <p v-if="orderMsg" class="ma-ok" role="status">{{ orderMsg }}</p>

    <div class="ev-grid">
      <section class="panel ev-list" aria-label="Event contracts">
        <div class="sub-head"><h2>Active Contracts ({{ events.length }})</h2></div>
        <p v-if="!events.length && !loading" class="muted">No matching markets returned from Kalshi/Polymarket right now.</p>
        <div class="event-cards">
          <button v-for="ev in events" :key="ev.symbol" type="button"
                  class="ev-row" :class="{ active: selectedEvent?.symbol === ev.symbol }"
                  @click="selectedSymbol = ev.symbol">
            <div class="ev-row-top">
              <span class="venue-pill" :data-venue="ev.venue">{{ ev.venue.toUpperCase() }}</span>
              <span class="prob-pill">YES {{ probFmt(ev.mark) }}</span>
            </div>
            <strong class="ev-title">{{ ev.display_name }}</strong>
            <small class="muted">Vol ${{ Math.round(ev.volume_24h || 0).toLocaleString('en-US') }} · {{ ev.category }}</small>
          </button>
        </div>
      </section>

      <section class="panel ev-detail" aria-label="Event details and resolution rules">
        <template v-if="selectedEvent">
          <div class="sub-head">
            <div>
              <span class="venue-pill" :data-venue="selectedEvent.venue">{{ selectedEvent.venue.toUpperCase() }}</span>
              <small class="muted"> · {{ selectedEvent.symbol }}</small>
              <h2 class="ev-heading">{{ selectedEvent.display_name }}</h2>
            </div>
          </div>

          <div class="prob-bar-wrap">
            <div class="prob-labels">
              <span class="yes-lbl">YES {{ (yesProb * 100).toFixed(1) }}% ({{ probFmt(selectedEvent.ask || yesProb) }})</span>
              <ExplainButton term="implied probability" section="Events" />
              <span class="no-lbl">NO {{ (noProb * 100).toFixed(1) }}% ({{ probFmt(selectedEvent.no_ask || noProb) }})</span>
            </div>
            <div class="prob-track" role="img" :aria-label="`Implied probability YES ${(yesProb * 100).toFixed(0)} percent`">
              <div class="prob-fill" :style="{ width: Math.round(yesProb * 100) + '%' }"></div>
            </div>
          </div>

          <div class="rules-box" data-testid="event-resolution-rules">
            <div class="rules-head">
              <strong>Official Resolution Rules &amp; Oracle</strong>
              <ExplainButton term="resolution rules" section="Events" />
            </div>
            <p class="rules-src"><strong>Source:</strong> {{ selectedEvent.resolution_source || 'Exchange rules' }}</p>
            <p v-if="selectedEvent.resolution_rules" class="rules-txt">{{ selectedEvent.resolution_rules }}</p>
            <small v-if="selectedEvent.close_time" class="muted">Scheduled close: {{ selectedEvent.close_time }}</small>
          </div>

          <div class="ev-chart-wrap">
            <h3>YES Probability History (1¢–99¢)</h3>
            <p v-if="barsLoading" class="muted">Loading probability curve…</p>
            <BullChart v-else-if="bars.length >= 2" :rows="bars" :price-format="probFmt" :tools="false" height="240px"
                       label="Historical implied probability chart" />
            <p v-else class="muted">Live probability history is available for Polymarket CLOB markets; live L1 quote is shown above.</p>
          </div>
        </template>
        <p v-else class="muted">Select an event market on the left to inspect its implied odds and resolution rules.</p>
      </section>

      <section class="panel ma-ticket" aria-label="Binary contract order ticket">
        <div class="sub-head">
          <h2>Binary Payoff Ticket</h2>
          <ExplainButton term="binary contract" section="Events" />
        </div>
        <div class="side-toggle">
          <button type="button" :class="{ active: ticket.outcome === 'yes', buy: true }" @click="ticket.outcome = 'yes'">
            Buy YES · {{ probFmt(selectedEvent?.ask || yesProb) }}
          </button>
          <button type="button" :class="{ active: ticket.outcome === 'no', sell: true }" @click="ticket.outcome = 'no'">
            Buy NO · {{ probFmt(selectedEvent?.no_ask || noProb) }}
          </button>
        </div>
        <form class="ticket-form" @submit.prevent="placeOrder">
          <label>
            <span>Contracts ($1.00 payout each if right)</span>
            <input v-model.number="ticket.contracts" type="number" min="1" max="100000" step="1" required>
          </label>
          <label>
            <span>Order Type</span>
            <select v-model="ticket.orderType">
              <option value="market">Market</option>
              <option value="limit">Limit (¢)</option>
            </select>
          </label>
          <label v-if="ticket.orderType === 'limit'">
            <span>Limit Price (1¢–99¢)</span>
            <input v-model.number="ticket.limitCents" type="number" min="1" max="99" step="1" required>
          </label>

          <dl v-if="payoff" class="preview-box" data-testid="event-payoff-box">
            <div><dt>Implied Probability</dt><dd>{{ payoff.impliedProbPct }}%</dd></div>
            <div><dt>Total Cost / Max Loss</dt><dd class="loss">{{ formatUsd(payoff.maxLoss) }}</dd></div>
            <div><dt>Max Payout if {{ ticket.outcome.toUpperCase() }}</dt><dd>{{ formatUsd(payoff.payout) }}</dd></div>
            <div><dt>Net Profit if Right</dt><dd class="gain">+{{ formatUsd(payoff.netProfit) }} (+{{ payoff.roiPct }}%)</dd></div>
            <div v-if="accountState"><dt>Cash Available</dt><dd>{{ formatUsd(accountState.account.cash) }}</dd></div>
          </dl>

          <button type="submit" class="primary-action" :disabled="ordering || !selectedAccountId || !selectedEvent">
            {{ ordering ? 'Submitting…' : `Paper Buy ${ticket.outcome.toUpperCase()} (${ticket.contracts})` }}
          </button>
        </form>
      </section>
    </div>

    <MaAutomationPanel asset-class="events" :account-id="selectedAccountId" :strategies="strategies"
                       :available-symbols="availableSymbols" :run="accountState?.run"
                       :positions="accountState?.positions ?? []" :closed-positions="accountState?.closed_positions ?? []"
                       @changed="() => { loadAccounts(selectedAccountId); emit('changed') }" />
  </div>
</template>

<style scoped>
.ma-workspace { max-width: 1440px; margin: 0 auto; display: grid; gap: 14px; }
.ma-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: end; gap: 12px; }
.ma-head h1 { margin: 2px 0 0; font-size: 24px; }
.ma-head-meta { display: flex; align-items: center; gap: 8px; }
.status-pill { padding: 4px 10px; border-radius: 99px; font-size: 12px; font-weight: 700; background: #dcfce7; color: #166534; }
.ev-filters { display: flex; flex-wrap: wrap; align-items: end; gap: 10px; padding: 10px 12px; }
.ev-filters label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.ev-filters .grow { flex: 1; min-width: 220px; }
.ma-err { margin: 0; padding: 8px 12px; border-radius: 6px; background: #fef2f2; color: #b91c1c; font-size: 13px; }
.ma-ok { margin: 0; padding: 8px 12px; border-radius: 6px; background: #f0fdf4; color: #15803d; font-size: 13px; }
.ev-grid { display: grid; grid-template-columns: 300px minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
@media (max-width: 1120px) { .ev-grid { grid-template-columns: 1fr; } }
.sub-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; }
.sub-head h2 { margin: 0; font-size: 15px; }
.event-cards { display: grid; gap: 6px; max-height: 560px; overflow-y: auto; }
.ev-row { display: grid; gap: 4px; width: 100%; padding: 9px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 6px; background: transparent; color: inherit; text-align: left; cursor: pointer; }
.ev-row:hover { background: var(--term-accent-soft, #f1f5f9); }
.ev-row.active { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); }
.ev-row-top { display: flex; justify-content: space-between; align-items: center; }
.ev-title { font-size: 13px; line-height: 1.35; }
.ev-heading { margin: 6px 0 0; font-size: 17px; line-height: 1.35; }
.venue-pill { display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 10.5px; font-weight: 700; background: #e2e8f0; color: #334155; }
.venue-pill[data-venue="kalshi"] { background: #dcfce7; color: #166534; }
.venue-pill[data-venue="polymarket"] { background: #dbeafe; color: #1e40af; }
.prob-pill { font-size: 12px; font-weight: 700; color: var(--term-accent, #1d4ed8); }
.prob-bar-wrap { margin: 12px 0; display: grid; gap: 6px; }
.prob-labels { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 700; }
.yes-lbl { color: #15803d; }
.no-lbl { color: #dc2626; }
.prob-track { height: 12px; border-radius: 99px; background: #fecaca; overflow: hidden; }
.prob-fill { height: 100%; background: #16a34a; }
.rules-box { margin: 12px 0; padding: 10px 12px; border-left: 4px solid #d97706; border-radius: 5px; background: rgba(245, 158, 11, 0.08); display: grid; gap: 5px; font-size: 12.5px; }
.rules-head { display: flex; align-items: center; gap: 6px; }
.rules-src, .rules-txt { margin: 0; line-height: 1.45; }
.ev-chart-wrap h3 { margin: 10px 0 6px; font-size: 13.5px; }
.side-toggle { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 10px; }
.side-toggle button { padding: 8px 6px; font-weight: 700; font-size: 12.5px; border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 5px; background: transparent; cursor: pointer; }
.side-toggle button.buy.active { background: #15803d; color: #fff; border-color: #15803d; }
.side-toggle button.sell.active { background: #dc2626; color: #fff; border-color: #dc2626; }
.ticket-form { display: grid; gap: 9px; }
.ticket-form label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.preview-box { margin: 2px 0; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; display: grid; gap: 4px; font-size: 12px; }
.preview-box > div { display: flex; justify-content: space-between; gap: 8px; }
.preview-box dt { color: var(--term-text-muted, #64748b); }
.preview-box dd { margin: 0; font-weight: 700; }
.gain { color: #15803d; }
.loss { color: #dc2626; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12px; margin: 0; }
</style>
