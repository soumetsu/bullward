<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../../api'
import { durationImpact, formatPriceByAsset, formatUsd } from '../../markets'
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
const yieldCurve = ref(null)
const hoveredTenor = ref(null)
const activeTab = ref('fixed_income')
const accounts = ref([])
const selectedAccountId = ref('')
const accountState = ref(null)
const selectedSymbol = ref('TLT')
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
  quantity: 10,
  orderType: 'market',
  limitPrice: null,
  stopLoss: null,
  takeProfit: null,
})

const quoteMap = computed(() => Object.fromEntries(quotes.value.map(q => [q.symbol, q])))
const catalogMap = computed(() => Object.fromEntries(catalog.value.map(c => [c.symbol, c])))
const filteredCatalog = computed(() => catalog.value.filter(item => item.group === activeTab.value))
const selectedQuote = computed(() => quoteMap.value[selectedSymbol.value] ?? null)
const selectedSpec = computed(() => catalogMap.value[selectedSymbol.value] ?? null)
const availableSymbols = computed(() => catalog.value.map(c => c.symbol))
const activePrice = computed(() => {
  const q = selectedQuote.value
  if (!q) return null
  if (ticket.orderType === 'limit' && Number(ticket.limitPrice) > 0) return Number(ticket.limitPrice)
  return Number(q.mark || q.last || q.ask || q.bid) || null
})
const estValue = computed(() => (activePrice.value && Number(ticket.quantity) > 0) ? activePrice.value * Number(ticket.quantity) : 0)
const durImpact = computed(() => {
  const d = Number(selectedSpec.value?.duration || 0)
  return d > 0 ? durationImpact(estValue.value, d) : null
})
const priceFmt = value => formatPriceByAsset('fixed_income', value)

// Build responsive SVG coordinates for the US Treasury yield curve (Today vs 1M vs 1Y).
const curveSvg = computed(() => {
  const today = yieldCurve.value?.curve_today ?? []
  if (!today.length) return null
  const m1 = Object.fromEntries((yieldCurve.value?.curve_1m ?? []).map(p => [p.tenor, p.yield]))
  const y1 = Object.fromEntries((yieldCurve.value?.curve_1y ?? []).map(p => [p.tenor, p.yield]))
  const allVals = [
    ...today.map(p => p.yield),
    ...Object.values(m1),
    ...Object.values(y1),
  ].filter(Number.isFinite)
  const minY = Math.floor((Math.min(...allVals) - 0.25) * 4) / 4
  const maxY = Math.ceil((Math.max(...allVals) + 0.25) * 4) / 4
  const span = Math.max(0.5, maxY - minY)
  const W = 720, H = 210, padL = 44, padR = 18, padT = 16, padB = 30
  const xAt = i => padL + (today.length === 1 ? (W - padL - padR) / 2 : (i / (today.length - 1)) * (W - padL - padR))
  const yAt = v => padT + ((maxY - v) / span) * (H - padT - padB)
  const pts = today.map((p, i) => ({
    ...p, x: xAt(i), y: yAt(p.yield),
    y1m: m1[p.tenor] != null ? yAt(m1[p.tenor]) : null,
    val1m: m1[p.tenor] ?? null,
    y1y: y1[p.tenor] != null ? yAt(y1[p.tenor]) : null,
    val1y: y1[p.tenor] ?? null,
  }))
  const poly = key => pts.filter(p => p[key] != null).map(p => `${p.x.toFixed(1)},${p[key].toFixed(1)}`).join(' ')
  const ticks = [0, 0.25, 0.5, 0.75, 1].map(f => ({ val: (minY + span * f).toFixed(2) + '%', y: yAt(minY + span * f) }))
  return { W, H, pts, ticks, todayLine: poly('y'), m1Line: poly('y1m'), y1Line: poly('y1y') }
})

async function loadAllMarketData() {
  try {
    const [m, q, yc] = await Promise.all([
      requestJson('/api/markets/fixed_income/meta'),
      requestJson('/api/markets/fixed_income/quotes'),
      requestJson('/api/markets/fixed_income/yield-curve'),
    ])
    marketStatus.value = q.status || m.status
    strategies.value = m.strategies ?? []
    catalog.value = m.catalog ?? []
    quotes.value = q.quotes ?? []
    yieldCurve.value = yc
  } catch (err) {
    error.value = err.message
  }
}

async function loadAccounts(preferredId = '') {
  if (!props.profile?.id) return
  try {
    const res = await requestJson('/api/markets/fixed_income/accounts?profile_id=' + encodeURIComponent(props.profile.id))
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
    const res = await requestJson(`/api/markets/fixed_income/bars?symbol=${encodeURIComponent(sym)}&interval=1d`)
    if (!alive || ticket !== barsTicket || sym !== selectedSymbol.value) return
    bars.value = (res.bars ?? []).map(b => ({ ...b, ended: true }))
  } catch {
    if (alive && ticket === barsTicket) bars.value = []
  }
}

async function placeOrder() {
  orderMsg.value = ''
  error.value = ''
  if (!selectedAccountId.value) { error.value = 'Create or select a Fixed Income & Commodities paper account first.'; return }
  ordering.value = true
  try {
    const res = await postJson(`/api/markets/accounts/${encodeURIComponent(selectedAccountId.value)}/orders`, {
      symbol: selectedSymbol.value,
      side: ticket.side,
      quantity: Number(ticket.quantity),
      order_type: ticket.orderType,
      limit_price: ticket.orderType === 'limit' ? Number(ticket.limitPrice) : null,
      stop_loss: ticket.stopLoss ? Number(ticket.stopLoss) : null,
      take_profit: ticket.takeProfit ? Number(ticket.takeProfit) : null,
      request_id: crypto.randomUUID(),
    })
    orderMsg.value = `Paper ${ticket.side.toUpperCase()} ${res.quantity || ticket.quantity} ${res.symbol || selectedSymbol.value} (${res.status || 'submitted'})`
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
  await Promise.all([loadAllMarketData(), loadAccounts(selectedAccountId.value), loadBars()])
  loading.value = false
}

watch(activeTab, tab => {
  const first = catalog.value.find(c => c.group === tab)
  if (first && selectedSpec.value?.group !== tab) selectedSymbol.value = first.symbol
})
watch(selectedSymbol, loadBars)
watch(selectedAccountId, loadAccountState)
watch(() => props.profile?.id, () => { selectedAccountId.value = ''; refreshAll() })

onMounted(async () => {
  alive = true
  await refreshAll()
  if (!alive) return
  pollTimer = setInterval(() => {
    if (!document.hidden && alive && selectedAccountId.value) loadAccountState()
  }, 30000)
})
onBeforeUnmount(() => { alive = false; clearInterval(pollTimer) })
</script>

<template>
  <div class="ma-workspace numeric" data-testid="fixed-income-workspace">
    <div class="ma-head">
      <div>
        <span class="eyebrow">PAPER MONEY · US TREASURIES, RATES &amp; SPOT COMMODITIES</span>
        <h1>⚖ Fixed Income &amp; Spot Commodities</h1>
      </div>
      <div class="ma-head-meta">
        <span class="status-pill" :class="{ open: marketStatus?.is_open }">● {{ marketStatus?.label || 'US Exchange' }}</span>
        <button type="button" @click="refreshAll">Refresh</button>
      </div>
    </div>

    <MarketPrimer asset-class="fixed_income" />
    <MaAccountBar asset-class="fixed_income" asset-label="Fixed Income & Commodities" :profile="profile"
                  :accounts="accounts" :selected-id="selectedAccountId"
                  @select="selectedAccountId = $event" @changed="id => { loadAccounts(id); emit('changed') }" />

    <section class="panel yc-panel" data-testid="yield-curve-panel">
      <div class="sub-head">
        <div class="yc-title">
          <h2>US Treasury Yield Curve</h2>
          <ExplainButton term="yield curve" section="Fixed Income & Commodities" />
          <span v-if="yieldCurve?.spread_2s10s != null" class="curve-badge" :class="{ inverted: yieldCurve.inverted }">
            2s10s: {{ yieldCurve.spread_2s10s >= 0 ? '+' : '' }}{{ yieldCurve.spread_2s10s.toFixed(2) }}% · {{ yieldCurve.inverted ? 'Inverted' : 'Normal' }}
          </span>
        </div>
        <small class="muted">{{ yieldCurve?.source || 'FRED' }} · <span class="leg-today">━ Today</span> · <span class="leg-1m">╌ 1M ago</span> · <span class="leg-1y">╌ 1Y ago</span></small>
      </div>

      <div v-if="curveSvg" class="yc-svg-wrap">
        <svg :viewBox="`0 0 ${curveSvg.W} ${curveSvg.H}`" class="yc-svg" role="img" aria-label="US Treasury Yield Curve from 1 Month to 30 Year">
          <g v-for="t in curveSvg.ticks" :key="t.val">
            <line x1="44" :x2="curveSvg.W - 18" :y1="t.y" :y2="t.y" class="grid-line" />
            <text x="40" :y="t.y + 4" text-anchor="end" class="axis-txt">{{ t.val }}</text>
          </g>
          <polyline v-if="curveSvg.y1Line" :points="curveSvg.y1Line" fill="none" stroke="#9ca3af" stroke-width="1.6" stroke-dasharray="4 4" />
          <polyline v-if="curveSvg.m1Line" :points="curveSvg.m1Line" fill="none" stroke="#10b981" stroke-width="1.8" stroke-dasharray="5 3" />
          <polyline :points="curveSvg.todayLine" fill="none" stroke="#2563eb" stroke-width="2.6" />
          <g v-for="p in curveSvg.pts" :key="p.tenor">
            <circle :cx="p.x" :cy="p.y" r="4.5" fill="#2563eb" class="yc-dot"
                    @mouseenter="hoveredTenor = p" @mouseleave="hoveredTenor = null" />
            <text :x="p.x" :y="curveSvg.H - 8" text-anchor="middle" class="axis-txt">{{ p.tenor }}</text>
          </g>
        </svg>
        <p v-if="hoveredTenor" class="yc-hover">
          <strong>{{ hoveredTenor.tenor }} Treasury:</strong> {{ hoveredTenor.yield.toFixed(2) }}%
          <template v-if="hoveredTenor.val1m != null"> · 1M ago {{ hoveredTenor.val1m.toFixed(2) }}%</template>
          <template v-if="hoveredTenor.val1y != null"> · 1Y ago {{ hoveredTenor.val1y.toFixed(2) }}%</template>
          ({{ hoveredTenor.date }})
        </p>
      </div>
      <p v-else class="muted">Loading Treasury yields from FRED…</p>

      <div v-if="yieldCurve?.macro?.length" class="macro-grid">
        <div v-for="m in yieldCurve.macro" :key="m.series" class="macro-kpi">
          <small>{{ m.label }}</small>
          <strong>{{ m.value.toFixed(2) }}{{ m.unit === '%' ? '%' : ' ' + m.unit }}</strong>
          <small v-if="m.change != null" :class="m.change > 0 ? 'gain' : m.change < 0 ? 'loss' : 'muted'">
            {{ m.change >= 0 ? '+' : '' }}{{ m.change.toFixed(2) }} · {{ m.date }}
          </small>
        </div>
      </div>
    </section>

    <p v-if="error" class="ma-err" role="alert">{{ error }}</p>
    <p v-if="orderMsg" class="ma-ok" role="status">{{ orderMsg }}</p>

    <div class="ma-grid">
      <section class="panel ma-list" aria-label="Bond and commodity instruments">
        <div class="tab-bar">
          <button type="button" :aria-pressed="activeTab === 'fixed_income'" @click="activeTab = 'fixed_income'">Bond Ladder</button>
          <button type="button" :aria-pressed="activeTab === 'commodities'" @click="activeTab = 'commodities'">Spot Commodities</button>
        </div>
        <div class="pair-list">
          <button v-for="item in filteredCatalog" :key="item.symbol" type="button"
                  class="pair-row" :class="{ active: selectedSymbol === item.symbol }"
                  @click="selectedSymbol = item.symbol">
            <span>
              <strong>{{ item.symbol }}</strong>
              <small>{{ item.category }}<template v-if="item.duration > 0"> · Dur {{ item.duration }}y</template></small>
            </span>
            <span class="pair-px">
              <strong>{{ formatPriceByAsset('fixed_income', quoteMap[item.symbol]?.mark) }}</strong>
              <small>{{ quoteMap[item.symbol]?.source || '—' }}</small>
            </span>
          </button>
        </div>
      </section>

      <section class="panel ma-chart" aria-label="Instrument chart">
        <div class="sub-head">
          <div>
            <h2>{{ selectedSymbol }} · {{ selectedSpec?.display_name || '' }}</h2>
            <small class="muted" v-if="selectedSpec">
              {{ selectedSpec.category }}
              <template v-if="selectedSpec.duration > 0"> · Modified Duration {{ selectedSpec.duration }} yrs</template>
              <template v-if="selectedQuote?.mark"> · Mark {{ priceFmt(selectedQuote.mark) }}</template>
            </small>
          </div>
          <ExplainButton v-if="selectedSpec?.duration > 0" term="modified duration" section="Fixed Income & Commodities" />
          <ExplainButton v-else term="spot commodities" section="Fixed Income & Commodities" />
        </div>
        <BullChart v-if="bars.length >= 2" :rows="bars" :price-format="priceFmt" :watermark="selectedSymbol" :tools="false" height="340px"
                   :label="selectedSymbol + ' daily chart'" />
        <p v-else class="muted">Daily candle history loads from cached Schwab bars when available; live quote is ready for paper orders.</p>
      </section>

      <section class="panel ma-ticket" aria-label="Fixed income and commodities order ticket">
        <div class="sub-head"><h2>Paper Order Ticket</h2></div>
        <div class="side-toggle">
          <button type="button" :class="{ active: ticket.side === 'buy', buy: true }" @click="ticket.side = 'buy'">Buy</button>
          <button type="button" :class="{ active: ticket.side === 'sell', sell: true }" @click="ticket.side = 'sell'">Sell</button>
        </div>
        <form class="ticket-form" @submit.prevent="placeOrder">
          <label>
            <span>Shares (fractional allowed)</span>
            <input v-model.number="ticket.quantity" type="number" min="0.01" step="any" required>
          </label>
          <label>
            <span>Order Type</span>
            <select v-model="ticket.orderType">
              <option value="market">Market</option>
              <option value="limit">Limit</option>
            </select>
          </label>
          <label v-if="ticket.orderType === 'limit'">
            <span>Limit Price ($)</span>
            <input v-model.number="ticket.limitPrice" type="number" step="0.01" required>
          </label>
          <div class="bracket-row">
            <label><span>Stop Loss ($)</span><input v-model.number="ticket.stopLoss" type="number" step="0.01" placeholder="Optional"></label>
            <label><span>Take Profit ($)</span><input v-model.number="ticket.takeProfit" type="number" step="0.01" placeholder="Optional"></label>
          </div>
          <dl class="preview-box" data-testid="fi-duration-preview">
            <div><dt>Est. Position Value</dt><dd>{{ formatUsd(estValue) }}</dd></div>
            <template v-if="durImpact">
              <div><dt>If Rates +1.00% (Duration {{ durImpact.pctMove }}y)</dt><dd class="loss">{{ formatUsd(durImpact.up1PctImpact, true) }}</dd></div>
              <div><dt>If Rates -1.00%</dt><dd class="gain">{{ formatUsd(durImpact.down1PctImpact, true) }}</dd></div>
            </template>
            <div v-if="accountState"><dt>Cash Available</dt><dd>{{ formatUsd(accountState.account.cash) }}</dd></div>
          </dl>
          <button type="submit" class="primary-action" :disabled="ordering || !selectedAccountId">
            {{ ordering ? 'Submitting…' : `Paper ${ticket.side.toUpperCase()} ${selectedSymbol}` }}
          </button>
        </form>
      </section>
    </div>

    <MaAutomationPanel asset-class="fixed_income" :account-id="selectedAccountId" :strategies="strategies"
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
.yc-panel { display: grid; gap: 10px; }
.yc-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.curve-badge { padding: 2px 8px; border-radius: 99px; font-size: 11.5px; font-weight: 700; background: #dcfce7; color: #166534; }
.curve-badge.inverted { background: #fee2e2; color: #991b1b; }
.leg-today { color: #2563eb; font-weight: 700; }
.leg-1m { color: #10b981; font-weight: 700; }
.leg-1y { color: #6b7280; font-weight: 700; }
.yc-svg-wrap { width: 100%; }
.yc-svg { width: 100%; height: auto; max-height: 220px; display: block; }
.grid-line { stroke: var(--term-border, #e2e8f0); stroke-width: 1; }
.axis-txt { font-size: 11px; fill: var(--term-text-muted, #64748b); }
.yc-dot { cursor: pointer; }
.yc-hover { margin: 4px 0 0; font-size: 12.5px; }
.macro-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; }
.macro-kpi { padding: 8px 10px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; display: grid; gap: 2px; }
.macro-kpi small { font-size: 11px; color: var(--term-text-muted, #64748b); }
.macro-kpi strong { font-size: 15px; }
.ma-err { margin: 0; padding: 8px 12px; border-radius: 6px; background: #fef2f2; color: #b91c1c; font-size: 13px; }
.ma-ok { margin: 0; padding: 8px 12px; border-radius: 6px; background: #f0fdf4; color: #15803d; font-size: 13px; }
.ma-grid { display: grid; grid-template-columns: 265px minmax(0, 1fr) 310px; gap: 14px; align-items: start; }
@media (max-width: 1100px) { .ma-grid { grid-template-columns: 1fr; } }
.sub-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
.sub-head h2 { margin: 0; font-size: 15px; }
.tab-bar { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; margin-bottom: 8px; }
.tab-bar button { padding: 6px; font-size: 12px; font-weight: 700; border: 1px solid var(--term-border, #cbd5e1); border-radius: 5px; background: transparent; cursor: pointer; }
.tab-bar button[aria-pressed="true"] { background: var(--term-accent, #1d4ed8); color: #fff; border-color: var(--term-accent, #1d4ed8); }
.pair-list { display: grid; gap: 4px; }
.pair-row { display: flex; justify-content: space-between; align-items: center; width: 100%; padding: 8px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; background: transparent; color: inherit; text-align: left; cursor: pointer; }
.pair-row:hover { background: var(--term-accent-soft, #f1f5f9); }
.pair-row.active { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); }
.pair-row small { display: block; font-size: 11px; color: var(--term-text-muted, #64748b); }
.pair-px { text-align: right; }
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
.loss { color: #dc2626; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12px; margin: 0; }
</style>
