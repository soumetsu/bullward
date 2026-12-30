<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../../api'
import { cryptoUsdToQty, formatPriceByAsset, formatUsd } from '../../markets'
import BullChart from '../BullChart.vue'
import ExplainButton from '../ExplainButton.vue'
import MarketPrimer from './MarketPrimer.vue'
import MaAccountBar from './MaAccountBar.vue'
import MaAutomationPanel from './MaAutomationPanel.vue'

const props = defineProps({ profile: { type: Object, required: true } })
const emit = defineEmits(['changed'])

const meta = ref(null)
const marketStatus = ref(null)
const strategies = ref([])
const catalog = ref([])
const quotes = ref([])
const accounts = ref([])
const selectedAccountId = ref('')
const accountState = ref(null)
const selectedSymbol = ref('BTC-USD')
const interval = ref('15m')
const bars = ref([])
const barsSource = ref('')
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
  side: 'buy',
  sizeMode: 'usd',
  usdAmount: 500,
  quantity: 0.01,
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
  return Number(ticket.side === 'buy' ? (q.ask || q.mark || q.last) : (q.bid || q.mark || q.last)) || null
})
const computedQty = computed(() => {
  const step = Number(selectedSpec.value?.qty_step || 0.0001)
  if (ticket.sizeMode === 'usd') {
    return cryptoUsdToQty(ticket.usdAmount, activePrice.value, step)
  }
  return Number(ticket.quantity) > 0 ? Number(ticket.quantity) : 0
})
const estNotional = computed(() => (activePrice.value && computedQty.value > 0) ? activePrice.value * computedQty.value : 0)
const estFee = computed(() => estNotional.value * (Number(selectedSpec.value?.fee_bps || 10) / 10000))
const priceFmt = value => formatPriceByAsset('crypto', value, selectedSymbol.value)

async function loadMetaAndQuotes() {
  try {
    const [m, q] = await Promise.all([
      requestJson('/api/markets/crypto/meta'),
      requestJson('/api/markets/crypto/quotes'),
    ])
    meta.value = m.meta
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
    const res = await requestJson('/api/markets/crypto/accounts?profile_id=' + encodeURIComponent(props.profile.id))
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
  barsLoading.value = true
  try {
    const res = await requestJson(`/api/markets/crypto/bars?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(iv)}`)
    if (!alive || ticket !== barsTicket || sym !== selectedSymbol.value || iv !== interval.value) return
    bars.value = (res.bars ?? []).map(b => ({ ...b, ended: true }))
    barsSource.value = res.source || ''
  } catch (err) {
    if (alive && ticket === barsTicket) error.value = err.message
  } finally {
    if (alive && ticket === barsTicket) barsLoading.value = false
  }
}

function setPctOfCash(pct) {
  const cash = Number(accountState.value?.account?.cash || 0)
  if (cash > 0) {
    ticket.sizeMode = 'usd'
    ticket.usdAmount = Number((cash * pct).toFixed(2))
  }
}

async function placeOrder() {
  orderMsg.value = ''
  error.value = ''
  if (!selectedAccountId.value) { error.value = 'Create or select a Crypto paper account first.'; return }
  if (!(computedQty.value > 0)) { error.value = 'Enter a positive order size.'; return }
  ordering.value = true
  try {
    const res = await postJson(`/api/markets/accounts/${encodeURIComponent(selectedAccountId.value)}/orders`, {
      symbol: selectedSymbol.value,
      side: ticket.side,
      quantity: Number(computedQty.value.toFixed(8)),
      order_type: ticket.orderType,
      limit_price: ticket.orderType === 'limit' ? Number(ticket.limitPrice) : null,
      stop_loss: ticket.stopLoss ? Number(ticket.stopLoss) : null,
      take_profit: ticket.takeProfit ? Number(ticket.takeProfit) : null,
      request_id: crypto.randomUUID(),
    })
    orderMsg.value = `Paper ${ticket.side.toUpperCase()} ${res.symbol || selectedSymbol.value} (${res.status || 'submitted'}) @ ${priceFmt(res.fill_price || activePrice.value)}`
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
})
onBeforeUnmount(() => { alive = false; clearInterval(pollTimer) })
</script>

<template>
  <div class="ma-workspace numeric" data-testid="crypto-workspace">
    <div class="ma-head">
      <div>
        <span class="eyebrow">PAPER MONEY · 24/7 SPOT CRYPTO</span>
        <h1>₿ Crypto (Spot)</h1>
      </div>
      <div class="ma-head-meta">
        <span class="status-pill open">● {{ marketStatus?.label || '24/7 Open' }}</span>
        <button type="button" @click="refreshAll">Refresh</button>
      </div>
    </div>

    <MarketPrimer asset-class="crypto" />
    <MaAccountBar asset-class="crypto" asset-label="Crypto (Spot)" :profile="profile"
                  :accounts="accounts" :selected-id="selectedAccountId"
                  @select="selectedAccountId = $event" @changed="id => { loadAccounts(id); emit('changed') }" />

    <p v-if="error" class="ma-err" role="alert">{{ error }}</p>
    <p v-if="orderMsg" class="ma-ok" role="status">{{ orderMsg }}</p>

    <div class="ma-grid">
      <section class="panel ma-list" aria-label="Crypto pairs">
        <div class="sub-head"><h2>Spot Pairs</h2><small class="muted">Coinbase / Kraken</small></div>
        <div class="pair-list">
          <button v-for="item in catalog" :key="item.symbol" type="button"
                  class="pair-row" :class="{ active: selectedSymbol === item.symbol }"
                  @click="selectedSymbol = item.symbol">
            <span>
              <strong>{{ item.symbol }}</strong>
              <small>{{ item.display_name }}</small>
            </span>
            <span class="pair-px">
              <strong>{{ formatPriceByAsset('crypto', quoteMap[item.symbol]?.mark, item.symbol) }}</strong>
              <small v-if="quoteMap[item.symbol]?.extra?.spread_bps != null">{{ quoteMap[item.symbol].extra.spread_bps }} bps</small>
            </span>
          </button>
        </div>
      </section>

      <section class="panel ma-chart" aria-label="Crypto chart">
        <div class="sub-head">
          <div>
            <h2>{{ selectedSymbol }} · {{ selectedSpec?.display_name || 'Spot' }}</h2>
            <small class="muted" v-if="selectedQuote">
              Bid {{ priceFmt(selectedQuote.bid) }} · Ask {{ priceFmt(selectedQuote.ask) }}
              <template v-if="selectedQuote.extra?.spread_bps != null"> · Spread {{ selectedQuote.extra.spread_bps }} bps</template>
              · {{ selectedQuote.source }}
            </small>
          </div>
          <div class="int-pills">
            <button v-for="iv in ['5m', '15m', '1h', '1d']" :key="iv" type="button"
                    :aria-pressed="interval === iv" @click="interval = iv">{{ iv }}</button>
          </div>
        </div>
        <p v-if="barsLoading && !bars.length" class="muted">Loading candles…</p>
        <p v-else-if="!bars.length" class="muted">No candles returned yet for {{ selectedSymbol }} ({{ interval }}).</p>
        <BullChart v-else :rows="bars" :price-format="priceFmt" :watermark="selectedSymbol" :tools="false" height="360px"
                   :label="selectedSymbol + ' spot candlestick chart'" />
        <small v-if="barsSource" class="muted">Candles source: {{ barsSource }} · Paper simulation only</small>
      </section>

      <section class="panel ma-ticket" aria-label="Crypto paper order ticket">
        <div class="sub-head">
          <h2>Spot Order Ticket</h2>
          <ExplainButton term="fractional sizing" section="Crypto" />
        </div>
        <div class="side-toggle">
          <button type="button" :class="{ active: ticket.side === 'buy', buy: true }" @click="ticket.side = 'buy'">Buy</button>
          <button type="button" :class="{ active: ticket.side === 'sell', sell: true }" @click="ticket.side = 'sell'">Sell</button>
        </div>
        <form class="ticket-form" @submit.prevent="placeOrder">
          <div class="mode-toggle">
            <button type="button" :aria-pressed="ticket.sizeMode === 'usd'" @click="ticket.sizeMode = 'usd'">Order in USD ($)</button>
            <button type="button" :aria-pressed="ticket.sizeMode === 'qty'" @click="ticket.sizeMode = 'qty'">Order in Coins</button>
          </div>
          <label v-if="ticket.sizeMode === 'usd'">
            <span>Dollar Amount ($)</span>
            <input v-model.number="ticket.usdAmount" type="number" min="1" step="10" required>
          </label>
          <label v-else>
            <span>Quantity ({{ selectedSpec?.base_currency || 'Coins' }})</span>
            <input v-model.number="ticket.quantity" type="number" min="0.00001" step="any" required>
          </label>
          <div v-if="accountState" class="quick-pct">
            <button type="button" @click="setPctOfCash(0.1)">10% cash</button>
            <button type="button" @click="setPctOfCash(0.25)">25%</button>
            <button type="button" @click="setPctOfCash(0.5)">50%</button>
          </div>
          <label>
            <span>Order Type</span>
            <select v-model="ticket.orderType">
              <option value="market">Market</option>
              <option value="limit">Limit</option>
            </select>
          </label>
          <label v-if="ticket.orderType === 'limit'">
            <span>Limit Price ($)</span>
            <input v-model.number="ticket.limitPrice" type="number" step="any" required>
          </label>
          <div class="bracket-row">
            <label><span>Stop Loss ($)</span><input v-model.number="ticket.stopLoss" type="number" step="any" placeholder="Optional"></label>
            <label><span>Take Profit ($)</span><input v-model.number="ticket.takeProfit" type="number" step="any" placeholder="Optional"></label>
          </div>
          <dl class="preview-box">
            <div><dt>Est. Quantity</dt><dd>{{ computedQty.toFixed(6) }} {{ selectedSpec?.base_currency || '' }}</dd></div>
            <div><dt>Est. Value</dt><dd>{{ formatUsd(estNotional) }}</dd></div>
            <div><dt>Est. Fee ({{ selectedSpec?.fee_bps || 10 }} bps) <ExplainButton term="maker/taker fee" section="Crypto" /></dt><dd>{{ formatUsd(estFee) }}</dd></div>
            <div v-if="accountState"><dt>Cash Available</dt><dd>{{ formatUsd(accountState.account.cash) }}</dd></div>
          </dl>
          <button type="submit" class="primary-action" :disabled="ordering || !selectedAccountId">
            {{ ordering ? 'Submitting…' : `Paper ${ticket.side.toUpperCase()} ${selectedSymbol}` }}
          </button>
        </form>
      </section>
    </div>

    <MaAutomationPanel asset-class="crypto" :account-id="selectedAccountId" :strategies="strategies"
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
.status-pill { padding: 4px 10px; border-radius: 99px; font-size: 12px; font-weight: 700; background: #e2e8f0; color: #334155; }
.status-pill.open { background: #dcfce7; color: #166534; }
.ma-err { margin: 0; padding: 8px 12px; border-radius: 6px; background: #fef2f2; color: #b91c1c; font-size: 13px; }
.ma-ok { margin: 0; padding: 8px 12px; border-radius: 6px; background: #f0fdf4; color: #15803d; font-size: 13px; }
.ma-grid { display: grid; grid-template-columns: 240px minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
@media (max-width: 1080px) { .ma-grid { grid-template-columns: 1fr; } }
.sub-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
.sub-head h2 { margin: 0; font-size: 15px; }
.pair-list { display: grid; gap: 4px; }
.pair-row { display: flex; justify-content: space-between; align-items: center; width: 100%; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; background: transparent; color: inherit; text-align: left; cursor: pointer; }
.pair-row:hover { background: var(--term-accent-soft, #f1f5f9); }
.pair-row.active { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); }
.pair-row small { display: block; font-size: 11px; color: var(--term-text-muted, #64748b); }
.pair-px { text-align: right; }
.int-pills { display: flex; gap: 4px; }
.int-pills button { padding: 3px 8px; font-size: 12px; border: 1px solid var(--term-border, #cbd5e1); border-radius: 4px; background: transparent; cursor: pointer; }
.int-pills button[aria-pressed="true"] { background: var(--term-accent, #1d4ed8); color: #fff; border-color: var(--term-accent, #1d4ed8); }
.side-toggle { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 10px; }
.side-toggle button { padding: 7px; font-weight: 700; border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 5px; background: transparent; cursor: pointer; }
.side-toggle button.buy.active { background: #15803d; color: #fff; border-color: #15803d; }
.side-toggle button.sell.active { background: #dc2626; color: #fff; border-color: #dc2626; }
.mode-toggle { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; }
.mode-toggle button { padding: 4px 6px; font-size: 11.5px; border: 1px solid var(--term-border, #cbd5e1); border-radius: 4px; background: transparent; cursor: pointer; }
.mode-toggle button[aria-pressed="true"] { background: var(--term-accent-soft, #eff6ff); border-color: var(--term-accent, #1d4ed8); font-weight: 700; }
.ticket-form { display: grid; gap: 9px; }
.ticket-form label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.quick-pct { display: flex; gap: 5px; }
.quick-pct button { flex: 1; padding: 3px; font-size: 11px; }
.bracket-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.preview-box { margin: 2px 0; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; display: grid; gap: 4px; font-size: 12px; }
.preview-box > div { display: flex; justify-content: space-between; gap: 8px; }
.preview-box dt { color: var(--term-text-muted, #64748b); }
.preview-box dd { margin: 0; font-weight: 700; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12px; margin: 0; }
</style>
