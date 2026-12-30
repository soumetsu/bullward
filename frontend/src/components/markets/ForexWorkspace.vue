<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../../api'
import { forexPreview, forexSessions, formatPriceByAsset, formatUsd } from '../../markets'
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
const selectedSymbol = ref('EUR/USD')
const interval = ref('1h')
const bars = ref([])
const barsSource = ref('')
const now = ref(new Date())
const loading = ref(true)
const ordering = ref(false)
const error = ref('')
const orderMsg = ref('')
let pollTimer = null
let clockTimer = null
let alive = true
let stateTicket = 0
let barsTicket = 0

const ticket = reactive({
  side: 'buy',
  units: 1000,
  orderType: 'market',
  limitPrice: null,
  stopPips: 25,
  targetPips: 50,
})

const sessions = computed(() => forexSessions(now.value))
const quoteMap = computed(() => Object.fromEntries(quotes.value.map(q => [q.symbol, q])))
const catalogMap = computed(() => Object.fromEntries(catalog.value.map(c => [c.symbol, c])))
const selectedQuote = computed(() => quoteMap.value[selectedSymbol.value] ?? null)
const selectedSpec = computed(() => catalogMap.value[selectedSymbol.value] ?? null)
const availableSymbols = computed(() => catalog.value.map(c => c.symbol))
const pipSize = computed(() => Number(selectedSpec.value?.tick_size || (selectedSymbol.value.includes('JPY') ? 0.01 : 0.0001)))
const activePrice = computed(() => {
  const q = selectedQuote.value
  if (!q) return null
  if (ticket.orderType === 'limit' && Number(ticket.limitPrice) > 0) return Number(ticket.limitPrice)
  return Number(ticket.side === 'buy' ? (q.ask || q.mark) : (q.bid || q.mark)) || null
})
const computedStop = computed(() => {
  if (!activePrice.value || !(Number(ticket.stopPips) > 0)) return null
  const delta = Number(ticket.stopPips) * pipSize.value
  return Number((ticket.side === 'buy' ? activePrice.value - delta : activePrice.value + delta).toFixed(5))
})
const computedTarget = computed(() => {
  if (!activePrice.value || !(Number(ticket.targetPips) > 0)) return null
  const delta = Number(ticket.targetPips) * pipSize.value
  return Number((ticket.side === 'buy' ? activePrice.value + delta : activePrice.value - delta).toFixed(5))
})
const preview = computed(() => forexPreview({
  symbol: selectedSymbol.value,
  price: activePrice.value,
  units: ticket.units,
  spreadPips: selectedQuote.value?.extra?.spread_pips,
  stopPips: ticket.stopPips,
  leverage: Number(accountState.value?.account?.leverage_limit || 20),
  quoteToUsd: selectedSymbol.value === 'EUR/GBP' ? quoteMap.value['GBP/USD']?.mark : null,
}))
const priceFmt = value => formatPriceByAsset('forex', value, selectedSymbol.value)

async function loadMetaAndQuotes() {
  try {
    const [m, q] = await Promise.all([
      requestJson('/api/markets/forex/meta'),
      requestJson('/api/markets/forex/quotes'),
    ])
    marketStatus.value = q.status || m.status
    strategies.value = m.strategies ?? []
    catalog.value = m.catalog ?? []
    quotes.value = q.quotes ?? []
  } catch (err) {
    error.value = err.message
  }
}

async function loadAccounts(preferredId = '') {
  if (!props.profile?.id) return
  try {
    const res = await requestJson('/api/markets/forex/accounts?profile_id=' + encodeURIComponent(props.profile.id))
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
  const sym = selectedSymbol.value, iv = interval.value, ticket = ++barsTicket
  try {
    const res = await requestJson(`/api/markets/forex/bars?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(iv)}`)
    if (!alive || ticket !== barsTicket || sym !== selectedSymbol.value || iv !== interval.value) return
    bars.value = (res.bars ?? []).map(b => ({ ...b, ended: true }))
    barsSource.value = res.source || ''
  } catch {
    if (alive && ticket === barsTicket) bars.value = []
  }
}

async function placeOrder() {
  orderMsg.value = ''
  error.value = ''
  if (!selectedAccountId.value) { error.value = 'Create or select a Forex paper account first.'; return }
  ordering.value = true
  try {
    const res = await postJson(`/api/markets/accounts/${encodeURIComponent(selectedAccountId.value)}/orders`, {
      symbol: selectedSymbol.value,
      side: ticket.side,
      quantity: Number(ticket.units),
      order_type: ticket.orderType,
      limit_price: ticket.orderType === 'limit' ? Number(ticket.limitPrice) : null,
      stop_loss: computedStop.value,
      take_profit: computedTarget.value,
      request_id: crypto.randomUUID(),
    })
    orderMsg.value = `Paper ${ticket.side.toUpperCase()} ${Number(res.quantity || ticket.units).toLocaleString('en-US')} ${res.symbol || selectedSymbol.value} (${res.status || 'submitted'})`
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

watch([selectedSymbol, interval], loadBars)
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
  clockTimer = setInterval(() => { if (alive) now.value = new Date() }, 30000)
})
onBeforeUnmount(() => { alive = false; clearInterval(pollTimer); clearInterval(clockTimer) })
</script>

<template>
  <div class="ma-workspace numeric" data-testid="forex-workspace">
    <div class="ma-head">
      <div>
        <span class="eyebrow">PAPER MONEY · 24/5 SPOT FOREIGN EXCHANGE</span>
        <h1>¤ Forex (Spot FX)</h1>
      </div>
      <div class="ma-head-meta">
        <span class="session-chip" :class="{ on: sessions.tokyo }">Tokyo</span>
        <span class="session-chip" :class="{ on: sessions.london }">London</span>
        <span class="session-chip" :class="{ on: sessions.newYork }">New York</span>
        <span v-if="sessions.overlap" class="session-chip overlap">London–NY Overlap</span>
        <ExplainButton term="FX session overlap" section="Forex" />
        <button type="button" @click="refreshAll">Refresh</button>
      </div>
    </div>

    <MarketPrimer asset-class="forex" />
    <MaAccountBar asset-class="forex" asset-label="Forex" :profile="profile"
                  :accounts="accounts" :selected-id="selectedAccountId" margined
                  @select="selectedAccountId = $event" @changed="id => { loadAccounts(id); emit('changed') }" />

    <p v-if="error" class="ma-err" role="alert">{{ error }}</p>
    <p v-if="orderMsg" class="ma-ok" role="status">{{ orderMsg }}</p>

    <div class="ma-grid">
      <section class="panel ma-list" aria-label="Forex pairs">
        <div class="sub-head"><h2>Major &amp; Cross Pairs</h2><ExplainButton term="pip" section="Forex" /></div>
        <div class="pair-list">
          <button v-for="item in catalog" :key="item.symbol" type="button"
                  class="pair-row" :class="{ active: selectedSymbol === item.symbol }"
                  @click="selectedSymbol = item.symbol">
            <span>
              <strong>{{ item.symbol }}</strong>
              <small>{{ item.display_name }}</small>
            </span>
            <span class="pair-px">
              <strong>{{ formatPriceByAsset('forex', quoteMap[item.symbol]?.mark, item.symbol) }}</strong>
              <small v-if="quoteMap[item.symbol]?.indicative" class="ind-tag">ECB REF</small>
              <small v-else-if="quoteMap[item.symbol]?.extra?.spread_pips != null">{{ quoteMap[item.symbol].extra.spread_pips }} pips</small>
            </span>
          </button>
        </div>
      </section>

      <section class="panel ma-chart" aria-label="Forex chart">
        <div class="sub-head">
          <div>
            <h2>{{ selectedSymbol }} · {{ selectedSpec?.display_name || 'Spot FX' }}</h2>
            <small class="muted" v-if="selectedQuote">
              Bid {{ priceFmt(selectedQuote.bid) }} · Ask {{ priceFmt(selectedQuote.ask) }} · Source: {{ selectedQuote.source }}
            </small>
          </div>
          <div class="int-pills">
            <button v-for="iv in ['15m', '1h', '1d']" :key="iv" type="button"
                    :aria-pressed="interval === iv" @click="interval = iv">{{ iv }}</button>
          </div>
        </div>

        <p v-if="selectedQuote?.indicative" class="ind-banner" role="status">
          Showing ECB daily reference rates (indicative display only). Add optional <code>OANDA_PRACTICE_API_KEY</code> + <code>OANDA_PRACTICE_ACCOUNT_ID</code> in <code>.env</code> or connect Schwab FX quotes to enable live L1 paper execution.
        </p>

        <BullChart v-if="bars.length >= 2" :rows="bars" :price-format="priceFmt" :watermark="selectedSymbol" :tools="false" height="350px"
                   :label="selectedSymbol + ' forex chart'" />
        <p v-else class="muted">No FX bars available yet for {{ selectedSymbol }} ({{ interval }}).</p>
        <small v-if="barsSource" class="muted">Bars source: {{ barsSource }} · {{ marketStatus?.label || '24/5 Sun–Fri' }}</small>
      </section>

      <section class="panel ma-ticket" aria-label="Forex order ticket">
        <div class="sub-head">
          <h2>Lot &amp; Pip Ticket</h2>
          <ExplainButton term="micro-lot" section="Forex" />
        </div>
        <div class="side-toggle">
          <button type="button" :class="{ active: ticket.side === 'buy', buy: true }" @click="ticket.side = 'buy'">Buy {{ selectedSpec?.base_currency || 'Base' }}</button>
          <button type="button" :class="{ active: ticket.side === 'sell', sell: true }" @click="ticket.side = 'sell'">Sell {{ selectedSpec?.base_currency || 'Base' }}</button>
        </div>
        <form class="ticket-form" @submit.prevent="placeOrder">
          <div class="lot-presets">
            <button type="button" :aria-pressed="ticket.units === 1000" @click="ticket.units = 1000">Micro (1k)</button>
            <button type="button" :aria-pressed="ticket.units === 10000" @click="ticket.units = 10000">Mini (10k)</button>
            <button type="button" :aria-pressed="ticket.units === 100000" @click="ticket.units = 100000">Std (100k)</button>
          </div>
          <label>
            <span>Position Size (Units, step 1,000)</span>
            <input v-model.number="ticket.units" type="number" min="1000" step="1000" required>
          </label>
          <div class="bracket-row">
            <label><span>Stop (pips)</span><input v-model.number="ticket.stopPips" type="number" min="0" step="5"></label>
            <label><span>Target (pips)</span><input v-model.number="ticket.targetPips" type="number" min="0" step="5"></label>
          </div>
          <dl v-if="preview" class="preview-box" data-testid="forex-pip-preview">
            <div><dt>Lots / Units</dt><dd>{{ preview.lots }} lots ({{ preview.units.toLocaleString('en-US') }})</dd></div>
            <div v-if="preview.pipValueUsd != null"><dt>$ Value per Pip</dt><dd>${{ preview.pipValueUsd.toFixed(2) }} / pip</dd></div>
            <div v-if="preview.spreadUsd != null"><dt>Est. Spread Cost</dt><dd>{{ formatUsd(preview.spreadUsd) }}</dd></div>
            <div v-if="preview.stopRiskUsd != null"><dt>Stop Risk ({{ ticket.stopPips }} pips)</dt><dd class="loss">{{ formatUsd(preview.stopRiskUsd) }}</dd></div>
            <div v-if="preview.requiredMargin != null"><dt>Required Margin</dt><dd>{{ formatUsd(preview.requiredMargin) }}</dd></div>
          </dl>
          <button type="submit" class="primary-action" :disabled="ordering || !selectedAccountId || Boolean(selectedQuote?.indicative)">
            {{ selectedQuote?.indicative ? 'Live L1 FX Feed Required' : (ordering ? 'Submitting…' : `Paper ${ticket.side.toUpperCase()} ${selectedSymbol}`) }}
          </button>
        </form>
      </section>
    </div>

    <MaAutomationPanel asset-class="forex" :account-id="selectedAccountId" :strategies="strategies"
                       :available-symbols="availableSymbols" :run="accountState?.run"
                       :positions="accountState?.positions ?? []" :closed-positions="accountState?.closed_positions ?? []"
                       @changed="() => { loadAccounts(selectedAccountId); emit('changed') }" />
  </div>
</template>

<style scoped>
.ma-workspace { max-width: 1440px; margin: 0 auto; display: grid; gap: 14px; }
.ma-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: end; gap: 12px; }
.ma-head h1 { margin: 2px 0 0; font-size: 24px; }
.ma-head-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.session-chip { padding: 3px 9px; border-radius: 99px; font-size: 11.5px; font-weight: 700; background: var(--term-border, #e2e8f0); color: var(--term-text-muted, #64748b); }
.session-chip.on { background: #dcfce7; color: #166534; }
.session-chip.overlap { background: #dbeafe; color: #1e40af; }
.ma-err { margin: 0; padding: 8px 12px; border-radius: 6px; background: #fef2f2; color: #b91c1c; font-size: 13px; }
.ma-ok { margin: 0; padding: 8px 12px; border-radius: 6px; background: #f0fdf4; color: #15803d; font-size: 13px; }
.ind-banner { margin: 0 0 10px; padding: 8px 10px; border-radius: 5px; background: rgba(245, 158, 11, 0.12); color: #92400e; font-size: 12.5px; }
.ma-grid { display: grid; grid-template-columns: 250px minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
@media (max-width: 1100px) { .ma-grid { grid-template-columns: 1fr; } }
.sub-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; }
.sub-head h2 { margin: 0; font-size: 15px; }
.pair-list { display: grid; gap: 4px; }
.pair-row { display: flex; justify-content: space-between; align-items: center; width: 100%; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; background: transparent; color: inherit; text-align: left; cursor: pointer; }
.pair-row:hover { background: var(--term-accent-soft, #f1f5f9); }
.pair-row.active { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); }
.pair-row small { display: block; font-size: 11px; color: var(--term-text-muted, #64748b); }
.pair-px { text-align: right; }
.ind-tag { color: #b45309 !important; font-weight: 700; }
.int-pills { display: flex; gap: 4px; }
.int-pills button { padding: 3px 8px; font-size: 12px; border: 1px solid var(--term-border, #cbd5e1); border-radius: 4px; background: transparent; cursor: pointer; }
.int-pills button[aria-pressed="true"] { background: var(--term-accent, #1d4ed8); color: #fff; border-color: var(--term-accent, #1d4ed8); }
.side-toggle { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 10px; }
.side-toggle button { padding: 7px; font-weight: 700; border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 5px; background: transparent; cursor: pointer; }
.side-toggle button.buy.active { background: #15803d; color: #fff; border-color: #15803d; }
.side-toggle button.sell.active { background: #dc2626; color: #fff; border-color: #dc2626; }
.lot-presets { display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px; }
.lot-presets button { padding: 4px; font-size: 11.5px; border: 1px solid var(--term-border, #cbd5e1); border-radius: 4px; background: transparent; cursor: pointer; }
.lot-presets button[aria-pressed="true"] { background: var(--term-accent-soft, #eff6ff); border-color: var(--term-accent, #1d4ed8); font-weight: 700; }
.ticket-form { display: grid; gap: 9px; }
.ticket-form label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.bracket-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.preview-box { margin: 2px 0; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; display: grid; gap: 4px; font-size: 12px; }
.preview-box > div { display: flex; justify-content: space-between; gap: 8px; }
.preview-box dt { color: var(--term-text-muted, #64748b); }
.preview-box dd { margin: 0; font-weight: 700; }
.loss { color: #dc2626; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12px; margin: 0; }
</style>
