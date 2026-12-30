<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../../api'
import { formatPriceByAsset, formatUsd, futuresPreview } from '../../markets'
import BullChart from '../BullChart.vue'
import ExplainButton from '../ExplainButton.vue'
import MarketPrimer from './MarketPrimer.vue'
import MaAccountBar from './MaAccountBar.vue'
import MaAutomationPanel from './MaAutomationPanel.vue'

const props = defineProps({ profile: { type: Object, required: true } })
const emit = defineEmits(['changed'])

const marketStatus = ref(null)
const strategies = ref([])
const catalog = ref([])
const quotes = ref([])
const accounts = ref([])
const selectedAccountId = ref('')
const accountState = ref(null)
const selectedSymbol = ref('/MES')
const bars = ref([])
const loading = ref(true)
const ordering = ref(false)
const error = ref('')
const orderMsg = ref('')
let pollTimer = null
let alive = true
let stateTicket = 0
let barsTicket = 0

const ticket = reactive({
  side: 'buy',
  contracts: 1,
  orderType: 'market',
  limitPrice: null,
  stopLoss: null,
  takeProfit: null,
})

const quoteMap = computed(() => Object.fromEntries(quotes.value.map(q => [q.symbol, q])))
const catalogMap = computed(() => Object.fromEntries(catalog.value.map(c => [c.symbol, c])))
const selectedQuote = computed(() => quoteMap.value[selectedSymbol.value] ?? null)
const selectedSpec = computed(() => catalogMap.value[selectedSymbol.value] ?? null)
const availableSymbols = computed(() => catalog.value.map(c => c.symbol))
const activePrice = computed(() => {
  const q = selectedQuote.value
  if (!q) return null
  if (ticket.orderType === 'limit' && Number(ticket.limitPrice) > 0) return Number(ticket.limitPrice)
  return Number(q.mark || q.last || q.ask || q.bid) || null
})
const preview = computed(() => futuresPreview({
  price: activePrice.value,
  contracts: ticket.contracts,
  multiplier: selectedSpec.value?.multiplier,
  initialMargin: selectedSpec.value?.initial_margin,
  tickSize: selectedSpec.value?.tick_size,
  tickValue: selectedSpec.value?.tick_value,
  stopPrice: ticket.stopLoss,
  equity: accountState.value?.account?.equity,
}))
const marginPct = computed(() => {
  const acc = accountState.value?.account
  if (!acc || !(Number(acc.equity) > 0)) return 0
  return Math.min(100, Math.round((Number(acc.margin_used || 0) / Number(acc.equity)) * 100))
})
const priceFmt = value => formatPriceByAsset('futures', value, selectedSymbol.value)

async function loadMetaAndQuotes() {
  try {
    const [m, q] = await Promise.all([
      requestJson('/api/markets/futures/meta'),
      requestJson('/api/markets/futures/quotes'),
    ])
    marketStatus.value = q.status || m.status
    strategies.value = m.strategies ?? []
    catalog.value = q.catalog ?? m.catalog ?? []
    quotes.value = q.quotes ?? []
  } catch (err) {
    error.value = err.message
  }
}

async function loadAccounts(preferredId = '') {
  if (!props.profile?.id) return
  try {
    const res = await requestJson('/api/markets/futures/accounts?profile_id=' + encodeURIComponent(props.profile.id))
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
  if (!selectedSymbol.value) return
  const sym = selectedSymbol.value, ticket = ++barsTicket
  try {
    const res = await requestJson(`/api/markets/futures/bars?symbol=${encodeURIComponent(sym)}&interval=15m`)
    if (!alive || ticket !== barsTicket || sym !== selectedSymbol.value) return
    bars.value = (res.bars ?? []).map(b => ({ ...b, ended: true }))
  } catch {
    if (alive && ticket === barsTicket) bars.value = []
  }
}

async function placeOrder() {
  orderMsg.value = ''
  error.value = ''
  if (!selectedAccountId.value) { error.value = 'Create or select a Futures paper account first.'; return }
  ordering.value = true
  try {
    const res = await postJson(`/api/markets/accounts/${encodeURIComponent(selectedAccountId.value)}/orders`, {
      symbol: selectedSymbol.value,
      side: ticket.side,
      quantity: Math.floor(Number(ticket.contracts)),
      order_type: ticket.orderType,
      limit_price: ticket.orderType === 'limit' ? Number(ticket.limitPrice) : null,
      stop_loss: ticket.stopLoss ? Number(ticket.stopLoss) : null,
      take_profit: ticket.takeProfit ? Number(ticket.takeProfit) : null,
      request_id: crypto.randomUUID(),
    })
    orderMsg.value = `Paper ${ticket.side === 'buy' ? 'LONG' : 'SHORT'} ${res.quantity || ticket.contracts} × ${res.symbol || selectedSymbol.value} (${res.status || 'submitted'})`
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
  await Promise.all([loadMetaAndQuotes(), loadAccounts(selectedAccountId.value), loadBars()])
  loading.value = false
}

watch(selectedSymbol, loadBars)
watch(selectedAccountId, loadAccountState)
watch(() => props.profile?.id, () => { selectedAccountId.value = ''; refreshAll() })

onMounted(async () => {
  alive = true
  await refreshAll()
  if (!alive) return
  pollTimer = setInterval(() => {
    if (!document.hidden && alive) {
      loadMetaAndQuotes()
      if (selectedAccountId.value) loadAccountState()
    }
  }, 15000)
})
onBeforeUnmount(() => { alive = false; clearInterval(pollTimer) })
</script>

<template>
  <div class="ma-workspace numeric" data-testid="futures-workspace">
    <div class="ma-head">
      <div>
        <span class="eyebrow">PAPER MONEY · CME MICRO &amp; E-MINI FUTURES</span>
        <h1>⟠ Futures (CME Globex)</h1>
      </div>
      <div class="ma-head-meta">
        <span class="status-pill" :class="{ open: marketStatus?.is_open }">
          ● {{ marketStatus?.label || 'Globex Schedule' }}
        </span>
        <button type="button" @click="refreshAll">Refresh</button>
      </div>
    </div>

    <MarketPrimer asset-class="futures" />
    <MaAccountBar asset-class="futures" asset-label="Futures" :profile="profile"
                  :accounts="accounts" :selected-id="selectedAccountId" margined
                  @select="selectedAccountId = $event" @changed="id => { loadAccounts(id); emit('changed') }" />

    <section v-if="accountState" class="panel margin-bar" data-testid="futures-margin-health">
      <div class="margin-nums">
        <div><small>Account Equity</small><strong>{{ formatUsd(accountState.account.equity) }}</strong></div>
        <div><small>Initial Margin Used <ExplainButton term="initial margin" section="Futures" /></small><strong>{{ formatUsd(accountState.account.margin_used) }}</strong></div>
        <div><small>Free Margin</small><strong>{{ formatUsd(accountState.account.free_margin) }}</strong></div>
        <div><small>Margin Utilization</small><strong :class="marginPct >= 75 ? 'loss' : marginPct >= 50 ? 'warn' : 'gain'">{{ marginPct }}%</strong></div>
      </div>
      <div class="margin-track"><div class="margin-fill" :class="{ warn: marginPct >= 50, danger: marginPct >= 75 }" :style="{ width: marginPct + '%' }"></div></div>
    </section>

    <p v-if="error" class="ma-err" role="alert">{{ error }}</p>
    <p v-if="orderMsg" class="ma-ok" role="status">{{ orderMsg }}</p>

    <div class="ma-grid">
      <section class="panel ma-list" aria-label="CME Futures catalog">
        <div class="sub-head"><h2>CME Contracts</h2><ExplainButton term="contract rollover" section="Futures" /></div>
        <div class="pair-list">
          <button v-for="item in catalog" :key="item.symbol" type="button"
                  class="pair-row" :class="{ active: selectedSymbol === item.symbol }"
                  @click="selectedSymbol = item.symbol">
            <span>
              <strong>{{ item.symbol }}</strong> <small class="inline-tag">{{ item.roll_symbol }}</small>
              <small>{{ item.display_name }}</small>
              <small v-if="item.event_meta?.days_to_rollover != null" :class="{ warn: item.event_meta.rollover_soon }">
                Roll in {{ item.event_meta.days_to_rollover }}d · IM {{ formatUsd(item.initial_margin) }}
              </small>
            </span>
            <span class="pair-px">
              <strong>{{ formatPriceByAsset('futures', quoteMap[item.symbol]?.mark, item.symbol) }}</strong>
              <small v-if="quoteMap[item.symbol]?.indicative" class="ind-tag">INDICATIVE</small>
              <small v-else>{{ quoteMap[item.symbol]?.source || '—' }}</small>
            </span>
          </button>
        </div>
      </section>

      <section class="panel ma-chart" aria-label="Futures specs and chart">
        <div class="sub-head">
          <div>
            <h2>{{ selectedSymbol }} · {{ selectedSpec?.display_name || 'Contract' }}</h2>
            <small class="muted" v-if="selectedSpec">
              Front Month: <strong>{{ selectedSpec.roll_symbol }}</strong> (exp {{ selectedSpec.expiry_at }})
              · Tick {{ selectedSpec.tick_size }} = {{ formatUsd(selectedSpec.tick_value) }}
              · Multiplier ×{{ selectedSpec.multiplier }}
            </small>
          </div>
          <ExplainButton term="tick value" section="Futures" />
        </div>

        <p v-if="selectedQuote?.indicative" class="ind-banner" role="status">
          Showing delayed ETF proxy quote (indicative only). New simulated futures entries are safely blocked until live Schwab Market Data is connected.
        </p>

        <BullChart v-if="bars.length >= 2" :rows="bars" :price-format="priceFmt" :watermark="selectedSymbol" :tools="false" height="330px"
                   :label="selectedSymbol + ' futures candlestick chart'" />
        <div v-else class="spec-card">
          <h3>Contract Specification</h3>
          <dl class="spec-grid" v-if="selectedSpec">
            <div><dt>Category</dt><dd>{{ selectedSpec.category }}</dd></div>
            <div><dt>Front-Month Code</dt><dd>{{ selectedSpec.roll_symbol }}</dd></div>
            <div><dt>Initial Margin</dt><dd>{{ formatUsd(selectedSpec.initial_margin) }} / ct</dd></div>
            <div><dt>Maintenance Margin</dt><dd>{{ formatUsd(selectedSpec.maintenance_margin) }} / ct</dd></div>
            <div><dt>Tick Size / Value</dt><dd>{{ selectedSpec.tick_size }} / {{ formatUsd(selectedSpec.tick_value) }}</dd></div>
            <div><dt>Point Multiplier</dt><dd>${{ selectedSpec.multiplier }} / pt</dd></div>
          </dl>
          <small class="muted">Live intraday Globex bars populate automatically as Schwab quotes stream into the local cache.</small>
        </div>
      </section>

      <section class="panel ma-ticket" aria-label="Futures order ticket">
        <div class="sub-head">
          <h2>Long / Short Ticket</h2>
          <ExplainButton term="notional vs margin" section="Futures" />
        </div>
        <div class="side-toggle">
          <button type="button" :class="{ active: ticket.side === 'buy', buy: true }" @click="ticket.side = 'buy'">Buy (Long)</button>
          <button type="button" :class="{ active: ticket.side === 'sell', sell: true }" @click="ticket.side = 'sell'">Sell (Short)</button>
        </div>
        <form class="ticket-form" @submit.prevent="placeOrder">
          <label>
            <span>Contracts (whole integers)</span>
            <input v-model.number="ticket.contracts" type="number" min="1" max="100" step="1" required>
          </label>
          <label>
            <span>Order Type</span>
            <select v-model="ticket.orderType">
              <option value="market">Market</option>
              <option value="limit">Limit</option>
            </select>
          </label>
          <label v-if="ticket.orderType === 'limit'">
            <span>Limit Price</span>
            <input v-model.number="ticket.limitPrice" type="number" step="any" required>
          </label>
          <div class="bracket-row">
            <label><span>Stop Loss</span><input v-model.number="ticket.stopLoss" type="number" step="any" placeholder="Recommended"></label>
            <label><span>Take Profit</span><input v-model.number="ticket.takeProfit" type="number" step="any" placeholder="Optional"></label>
          </div>
          <dl v-if="preview" class="preview-box" data-testid="futures-risk-preview">
            <div><dt>Notional Exposure</dt><dd>{{ formatUsd(preview.notional) }}</dd></div>
            <div><dt>Required Initial Margin</dt><dd>{{ formatUsd(preview.requiredMargin) }}</dd></div>
            <div v-if="preview.effectiveLeverage != null"><dt>Effective Leverage</dt><dd>{{ preview.effectiveLeverage }}×</dd></div>
            <div><dt>$ per Point / Tick</dt><dd>{{ formatUsd(preview.dollarPerPoint) }} / {{ formatUsd(preview.dollarPerTick) }}</dd></div>
            <div v-if="preview.stopRisk != null"><dt>Dollar Risk at Stop</dt><dd class="loss">{{ formatUsd(preview.stopRisk) }}</dd></div>
          </dl>
          <button type="submit" class="primary-action" :disabled="ordering || !selectedAccountId || Boolean(selectedQuote?.indicative)">
            {{ selectedQuote?.indicative ? 'Live Schwab Quote Required' : (ordering ? 'Submitting…' : `Paper ${ticket.side === 'buy' ? 'LONG' : 'SHORT'} ${ticket.contracts} ${selectedSymbol}`) }}
          </button>
        </form>
      </section>
    </div>

    <MaAutomationPanel asset-class="futures" :account-id="selectedAccountId" :strategies="strategies"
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
.status-pill { padding: 4px 10px; border-radius: 99px; font-size: 12px; font-weight: 700; background: #fef3c7; color: #92400e; }
.status-pill.open { background: #dcfce7; color: #166534; }
.margin-bar { display: grid; gap: 8px; padding: 10px 14px; }
.margin-nums { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 12px; }
.margin-nums small { display: block; font-size: 11px; color: var(--term-text-muted, #64748b); }
.margin-nums strong { font-size: 16px; }
.margin-track { height: 8px; border-radius: 99px; background: var(--term-border, #e2e8f0); overflow: hidden; }
.margin-fill { height: 100%; background: #16a34a; }
.margin-fill.warn { background: #d97706; }
.margin-fill.danger { background: #dc2626; }
.ma-err { margin: 0; padding: 8px 12px; border-radius: 6px; background: #fef2f2; color: #b91c1c; font-size: 13px; }
.ma-ok { margin: 0; padding: 8px 12px; border-radius: 6px; background: #f0fdf4; color: #15803d; font-size: 13px; }
.ind-banner { margin: 0 0 10px; padding: 8px 10px; border-radius: 5px; background: rgba(245, 158, 11, 0.12); color: #92400e; font-size: 12.5px; }
.ma-grid { display: grid; grid-template-columns: 270px minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
@media (max-width: 1120px) { .ma-grid { grid-template-columns: 1fr; } }
.sub-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; }
.sub-head h2 { margin: 0; font-size: 15px; }
.pair-list { display: grid; gap: 4px; }
.pair-row { display: flex; justify-content: space-between; align-items: center; width: 100%; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; background: transparent; color: inherit; text-align: left; cursor: pointer; }
.pair-row:hover { background: var(--term-accent-soft, #f1f5f9); }
.pair-row.active { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); }
.pair-row small { display: block; font-size: 11px; color: var(--term-text-muted, #64748b); }
.pair-row .inline-tag { display: inline; padding: 1px 4px; border-radius: 3px; background: rgba(128,128,128,0.14); font-weight: 700; }
.pair-px { text-align: right; }
.ind-tag { color: #b45309 !important; font-weight: 700; }
.spec-card { padding: 12px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 6px; display: grid; gap: 10px; }
.spec-card h3 { margin: 0; font-size: 14px; }
.spec-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin: 0; }
.spec-grid dt { font-size: 11px; color: var(--term-text-muted, #64748b); }
.spec-grid dd { margin: 2px 0 0; font-weight: 700; font-size: 14px; }
.side-toggle { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 10px; }
.side-toggle button { padding: 7px; font-weight: 700; border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 5px; background: transparent; cursor: pointer; }
.side-toggle button.buy.active { background: #15803d; color: #fff; border-color: #15803d; }
.side-toggle button.sell.active { background: #dc2626; color: #fff; border-color: #dc2626; }
.ticket-form { display: grid; gap: 9px; }
.ticket-form label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.bracket-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.preview-box { margin: 2px 0; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; display: grid; gap: 4px; font-size: 12px; }
.preview-box > div { display: flex; justify-content: space-between; gap: 8px; }
.preview-box dt { color: var(--term-text-muted, #64748b); }
.preview-box dd { margin: 0; font-weight: 700; }
.gain { color: #15803d; }
.warn { color: #b45309; }
.loss { color: #dc2626; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12px; margin: 0; }
</style>
