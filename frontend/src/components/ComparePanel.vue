<script setup>
// Prompt 89: the chart's stock, a paper portfolio when `portfolios` is given, or a LIVE account when `accounts` is, against
// the market indexes.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import {
  INDEXES, RANGES, compareSymbols, dayText, gainText, isIndex, lead, lineColor, momentText, percent, points, readChoices, ticker, tone, valueAt,
} from '../compare.js'
import { contractLabel } from '../contractLabel.js'
import { money } from '../portfolioFormatting.js'
import CompareChart from './CompareChart.vue'
import BullCompareChart from './BullCompareChart.vue'
import { chartEngine } from '../chartPreference'
import ShowMore from './ShowMore.vue'
import SymbolSuggestInput from './SymbolSuggestInput.vue'

const props = defineProps({ symbol: String, profile: Object, portfolios: Array, accounts: Array, version: String })      // a new version: the accounts changed
const emit = defineEmits(['close', 'session-lost'])
const ofLive = computed(() => Boolean(props.accounts))
const books = computed(() => props.accounts ?? props.portfolios)
const ofPortfolio = computed(() => Boolean(books.value))
const everything = computed(() => ofLive.value ? 'All LIVE accounts' : 'All local portfolios')
const main = computed(() => ofPortfolio.value ? 'portfolio' : ticker(props.symbol))
const storageKey = computed(() => `bullward-compare:${ofLive.value ? 'live' : ofPortfolio.value ? 'portfolio' : 'chart'}:${props.profile?.id ?? ''}`)
const choices = ref(readChoices(globalThis.localStorage, storageKey.value))
const draft = ref(choices.value.extra)
const book = computed(() => books.value?.some(item => item.id === choices.value.book) ? choices.value.book : 'all')
const bookName = computed(() => books.value?.find(item => item.id === book.value)?.name ?? everything.value)
const result = ref(null)
const error = ref('')
const loading = ref(false)
const hover = ref(null)
const dark = ref(document.documentElement.dataset.theme === 'dark')
const themes = new MutationObserver(() => { dark.value = document.documentElement.dataset.theme === 'dark' })
onMounted(() => themes.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] }))

// A portfolio is always compared with something, so its last index cannot be switched off.
const indexes = computed(() => ofPortfolio.value && !choices.value.indexes.length ? ['SPY'] : choices.value.indexes)
const url = computed(() => {
  if (ofPortfolio.value) {
    const shared = { range: choices.value.range, benchmarks: compareSymbols('', indexes.value).join(',') }
    if (ofLive.value) return props.accounts.length ? '/api/live/compare?' + new URLSearchParams({ account: book.value, ...shared }) : ''
    return props.profile?.id ? '/api/compare/portfolio?' + new URLSearchParams({ book: book.value, profile: props.profile.id, ...shared }) : ''
  }
  return main.value ? '/api/compare?' + new URLSearchParams({ range: choices.value.range,
    symbols: compareSymbols(main.value, indexes.value, choices.value.extra).join(',') }) : ''
})
const subject = computed(() => main.value + '|' + book.value + '|' + props.profile?.id)
const rows = computed(() => (result.value?.lines ?? []).map(line => ({
  ...line, label: line.key === 'portfolio' ? bookName.value : line.key,
  color: lineColor(line.key, main.value, dark.value),
  shown: hover.value ? valueAt(line.points, hover.value) : line.change,
})))
// Not taken from `rows`: moving the pointer must not redraw the chart.
const lines = computed(() => (result.value?.lines ?? []).filter(line => line.points.length).map(line => ({
  key: line.key, label: line.key !== 'portfolio' ? line.key : ofLive.value ? 'Account' : 'Portfolio', points: line.points,
  color: lineColor(line.key, main.value, dark.value), assumed: line.key === 'portfolio' ? result.value.assumed : null,
})))
const summary = computed(() => result.value?.lines?.find(line => line.key === 'portfolio'))
const gain = computed(() => result.value?.gain)
const dashed = computed(() => !summary.value || !result.value.assumed ? ''
  : (result.value.assumed >= summary.value.through ? 'Dashed line: ' : `Dashed until ${dayText(result.value.assumed)}: `) + 'as if you had held these shares all along')
const holdings = computed(() => (result.value?.holdings ?? []).map(row => ({ ...row, name: row.kind === 'option' ? contractLabel(row.symbol) : row.symbol })))
const chartLabel = computed(() => `Percent change of ${lines.value.map(line => line.label).join(', ')}. The table below lists the values.`)
let request, timer, shown

function save(change) {
  choices.value = { ...choices.value, ...change }
  try { localStorage.setItem(storageKey.value, JSON.stringify(choices.value)) } catch { /* storage may be unavailable */ }
}
function toggle(symbol) {
  const on = indexes.value.includes(symbol)
  if (on && ofPortfolio.value && indexes.value.length === 1) return
  save({ indexes: on ? indexes.value.filter(item => item !== symbol) : [...indexes.value, symbol] })
}
function add(value = draft.value) {
  const symbol = ticker(value)
  if (!symbol || symbol === main.value) return
  if (isIndex(symbol)) { draft.value = choices.value.extra; if (!indexes.value.includes(symbol)) toggle(symbol); return }
  draft.value = symbol
  save({ extra: symbol })
}
function removeExtra() { draft.value = ''; save({ extra: '' }) }

async function load() {
  clearTimeout(timer)
  request?.abort()
  if (!url.value) { loading.value = false; return }
  const pending = request = new AbortController()
  const asked = url.value
  loading.value = true
  hover.value = null
  try {
    const found = await requestJson(asked, { signal: pending.signal })
    if (pending.signal.aborted) return
    result.value = found
    shown = asked
    error.value = ''
  } catch (cause) {
    if (pending.signal.aborted) return
    if (cause.status === 401 && ofLive.value) emit('session-lost')
    error.value = cause.message
    if (shown !== asked) result.value = null       // never the old lines under the new choice
  }
  loading.value = false
  schedule()
}
function schedule() {
  // A LIVE refresh reads the broker, so it is asked less often.
  const wait = !['1D', '5D'].includes(choices.value.range) ? 600_000 : ofLive.value ? 300_000 : 60_000
  timer = setTimeout(() => document.hidden || hover.value ? schedule() : load(), wait)
}
watch(storageKey, key => { choices.value = readChoices(globalThis.localStorage, key); draft.value = choices.value.extra })
watch(subject, () => { result.value = null; error.value = '' })
watch([url, () => props.version], load, { immediate: true })
onBeforeUnmount(() => { request?.abort(); clearTimeout(timer); themes.disconnect() })
</script>

<template>
  <section class="compare-panel" :class="{ panel: ofPortfolio, inside: !ofPortfolio }" aria-labelledby="compare-title" data-testid="compare-panel" :aria-busy="loading">
    <header>
      <h2 id="compare-title">{{ ofPortfolio ? `${ofLive ? 'Account' : 'Portfolio'} against the market` : `${main} against the market` }}</h2>
      <label v-if="ofPortfolio" class="book">{{ ofLive ? 'Account' : 'Portfolio' }}
        <select :value="book" data-testid="compare-book" @change="save({ book: $event.target.value })">
          <option value="all">{{ everything }}</option>
          <option v-for="item in books" :key="item.id" :value="item.id">{{ item.name }}{{ item.webull ? ' (Webull paper)' : '' }}</option>
        </select>
      </label>
      <button v-else type="button" class="quiet close" aria-label="Close comparison" title="Close comparison" @click="emit('close')">✕</button>
    </header>
    <div class="controls">
      <div class="ranges" role="group" aria-label="Comparison range">
        <button v-for="range in RANGES" :key="range" type="button" :aria-pressed="choices.range === range" @click="save({ range })">{{ range }}</button>
      </div>
      <div class="chips" role="group" aria-label="Indexes">
        <button v-for="item in INDEXES" v-show="item.symbol !== main" :key="item.symbol" type="button" :aria-pressed="indexes.includes(item.symbol)"
                :title="`${item.name}, measured by the fund ${item.symbol}`" @click="toggle(item.symbol)">
          <i :style="{ background: lineColor(item.symbol, main, dark) }" aria-hidden="true"></i>{{ item.name }}</button>
      </div>
      <form v-if="!ofPortfolio" class="extra" @submit.prevent="add()">
        <label>Also compare <SymbolSuggestInput v-model="draft" placeholder="Ticker" maxlength="12" @pick="add" /></label>
        <button type="submit" :disabled="!ticker(draft) || ticker(draft) === choices.extra || ticker(draft) === main">Add</button>
        <button v-if="choices.extra" type="button" class="quiet" :aria-label="'Remove ' + choices.extra" @click="removeExtra">✕ {{ choices.extra }}</button>
      </form>
    </div>
    <p v-if="error" role="alert">The comparison could not load. {{ error }} <button type="button" @click="load">Retry</button></p>
    <p v-if="loading && !result" role="status">Loading comparison…</p>
    <p v-if="summary" class="lead" data-testid="compare-lead"><strong :class="tone(summary.change)">{{ percent(summary.change) }}</strong>
      <span>{{ lead(result.lines) }}</span>
      <small v-if="result.estimated" class="estimated" :title="`${result.estimated} of ${summary.points.length} values use a fill, import or older price`">Estimated</small></p>
    <p v-if="gain && result.lines.length" class="gain-line" data-testid="compare-gain">Gain since purchase <strong :class="tone(gain.percent)">{{ gainText(gain) }}</strong>{{ ' ' }}<small>from the average prices{{ gain.counted < gain.holdings ? ` of ${gain.counted} of ${gain.holdings} holdings` : '' }}</small></p>
    <p v-if="result?.message" role="status" data-testid="compare-message">{{ result.message }}</p>
    <div v-if="lines.length" :class="{ stale: loading && result }">
      <BullCompareChart v-if="chartEngine === 'bullward'" :lines="lines" :interval="result.interval" :dark="dark" :label="chartLabel" :cost="result.cost_level" @hover="hover = $event" />
      <CompareChart v-else :lines="lines" :interval="result.interval" :dark="dark" :label="chartLabel" :cost="result.cost_level" @hover="hover = $event" />
      <p v-if="dashed" class="assumed" data-testid="compare-assumed"><i aria-hidden="true"></i>{{ dashed }}</p>
    </div>
    <div v-if="rows.length" class="table-scroll">
      <table data-testid="compare-table">
        <thead><tr><th scope="col">Line</th>
          <th scope="col">{{ hover ? momentText(hover, result.interval) : 'Change' }}</th>
          <th scope="col" title="Difference in percentage points over the same days">{{ ofPortfolio ? (ofLive ? 'Account vs index' : 'Portfolio vs index') : 'vs S&P 500' }}</th>
          <th scope="col" title="The largest fall from a high to a later low">Max drawdown</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="row.key" :data-line="row.key">
          <th scope="row"><i :style="{ background: row.color }" aria-hidden="true"></i><strong>{{ row.label }}</strong>{{ ' ' }}<small v-if="row.name">{{ row.name }}</small>
            <small v-if="row.since" class="info">since {{ dayText(row.since) }}</small>
            <small v-if="row.through && row.through < result.through" class="info">to {{ dayText(row.through) }}</small>
            <small v-if="row.message" class="info">{{ row.message }}</small></th>
          <td :class="tone(row.shown)">{{ percent(row.shown) }}</td><td :class="tone(row.versus)">{{ points(row.versus) }}</td><td>{{ percent(row.drawdown) }}</td>
        </tr></tbody>
      </table>
    </div>
    <ShowMore v-if="holdings.length && result.lines.length" :storage-key="'compare-holdings' + (ofLive ? '-live' : '')" :label="`Holdings (${holdings.length})`">
      <div class="table-scroll">
        <table class="held" data-testid="compare-holdings">
          <thead><tr><th scope="col">Holding</th><th scope="col">Quantity</th><th scope="col">Average price</th><th scope="col">Price</th>
            <th scope="col" title="Change of the price since your average purchase price">Since purchase</th>
            <th scope="col" title="Change of the price over the chosen range">{{ choices.range }}</th>
            <th scope="col" title="Difference in percentage points over the chosen range">vs S&amp;P 500</th></tr></thead>
          <tbody><tr v-for="row in holdings" :key="row.kind + row.symbol" :data-holding="row.symbol">
            <th scope="row">{{ row.name }}{{ ' ' }}<small v-if="row.since" class="info">since {{ dayText(row.since) }}</small></th>
            <td>{{ row.quantity }}</td><td>{{ row.average == null ? '—' : money(row.average) }}</td><td>{{ row.price == null ? '—' : money(row.price) }}</td>
            <td :class="tone(row.gain)">{{ percent(row.gain) }}</td><td :class="tone(row.change)">{{ percent(row.change) }}</td><td :class="tone(row.versus)">{{ points(row.versus) }}</td>
          </tr></tbody>
        </table>
      </div>
    </ShowMore>
    <p v-if="result" class="notes"><template v-for="note in result.notes" :key="note">{{ note + ' ' }}</template>
      <template v-if="ofPortfolio && !ofLive">Deposits and imports are not counted as gains. Stock splits are not adjusted. </template>
      Indexes are measured by the funds SPY, QQQ, DIA and IWM, without dividends.</p>
  </section>
</template>

<style scoped>
.compare-panel { font-variant-numeric:tabular-nums; }
.compare-panel.panel { padding:24px; margin-bottom:22px; }
.compare-panel.inside { padding:14px 18px; border-bottom:1px solid #e3e9e5; }
header, .controls, .extra, .lead { display:flex; align-items:center; flex-wrap:wrap; gap:8px 14px; }
h2 { margin:0; font-size:19px; }
.inside h2 { font-size:15px; }
.close, .book { margin-left:auto; }
.book { display:flex; align-items:center; gap:8px; min-width:0; }
.book select { max-width:240px; }
.controls { margin:14px 0 10px; }
.ranges, .chips { display:flex; flex-wrap:wrap; gap:4px; }
.controls button { min-height:30px; padding:4px 10px; font-size:12px; }
.ranges button[aria-pressed=true] { background:#1f3a2f; border-color:#1f3a2f; color:#fff; }
.chips button { display:inline-flex; align-items:center; gap:6px; }
.chips button[aria-pressed=false] { opacity:.65; }
.chips button[aria-pressed=false] i { background:transparent !important; box-shadow:inset 0 0 0 1px currentColor; }
i { display:inline-block; flex:none; width:14px; height:4px; border-radius:2px; vertical-align:middle; }
th i { margin-right:8px; }
.extra label { display:flex; align-items:center; gap:8px; font-size:12px; }
.extra :deep(input) { width:130px; min-height:30px; padding:4px 8px; }
.lead { margin:4px 0 10px; }
.lead strong { font-size:25px; font-weight:500; }
.gain-line { margin:0 0 10px; font-size:14px; }
.gain-line strong { font-weight:600; }
.gain-line small { margin-left:6px; }
.assumed { display:flex; align-items:center; gap:8px; margin:6px 0 0; font-size:12px; }
.assumed i { width:22px; height:0; border-top:2px dashed currentColor; border-radius:0; }
.held :is(th, td) { padding-block:5px; }
.estimated { padding:2px 7px; border:1px solid currentColor; border-radius:5px; }
.stale { opacity:.55; }
table { width:100%; margin-top:8px; border-collapse:collapse; font-size:13px; }
th, td { padding:7px 8px; text-align:right; white-space:nowrap; }
th:first-child { text-align:left; font-weight:400; white-space:normal; }
.info { margin-left:6px; }
.notes { margin:10px 0 0; font-size:12px; }
.gain { color:#087247; }
.loss { color:#ab3434; }
@media (max-width:650px) { .compare-panel.panel { padding:16px; } .book { margin-left:0; } th, td { padding:7px 5px; } }
:global([data-theme=dark] #app .compare-panel.inside) { border-color:#262626; }
:global([data-theme=dark] #app .compare-panel .ranges button[aria-pressed=true]) { background:#e8e8e8; border-color:#e8e8e8; color:#000; }
:global([data-theme=dark] #app .compare-panel .gain) { color:#4ade80; }
:global([data-theme=dark] #app .compare-panel .loss) { color:#f87171; }
</style>
