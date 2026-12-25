<script setup>
// Prompt 89: the chart's stock, or a paper portfolio when `portfolios` is given, against the market indexes.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import {
  INDEXES, RANGES, compareSymbols, dayText, isIndex, lead, lineColor, momentText, percent, points, readChoices, ticker, tone, valueAt,
} from '../compare.js'
import CompareChart from './CompareChart.vue'
import SymbolSuggestInput from './SymbolSuggestInput.vue'

const props = defineProps({ symbol: String, profile: Object, portfolios: Array })
const emit = defineEmits(['close'])
const ofPortfolio = computed(() => Boolean(props.portfolios))
const main = computed(() => ofPortfolio.value ? 'portfolio' : ticker(props.symbol))
const storageKey = computed(() => `bullward-compare:${ofPortfolio.value ? 'portfolio' : 'chart'}:${props.profile?.id ?? ''}`)
const choices = ref(readChoices(globalThis.localStorage, storageKey.value))
const draft = ref(choices.value.extra)
const book = computed(() => props.portfolios?.some(item => item.id === choices.value.book) ? choices.value.book : 'all')
const bookName = computed(() => props.portfolios?.find(item => item.id === book.value)?.name ?? 'All local portfolios')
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
    return props.profile?.id ? '/api/compare/portfolio?' + new URLSearchParams({ book: book.value, profile: props.profile.id,
      range: choices.value.range, benchmarks: compareSymbols('', indexes.value).join(',') }) : ''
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
  key: line.key, label: line.key === 'portfolio' ? 'Portfolio' : line.key, points: line.points,
  color: lineColor(line.key, main.value, dark.value),
})))
const summary = computed(() => result.value?.lines?.find(line => line.key === 'portfolio'))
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
    error.value = cause.message
    if (shown !== asked) result.value = null       // never the old lines under the new choice
  }
  loading.value = false
  schedule()
}
function schedule() {
  const wait = ['1D', '5D'].includes(choices.value.range) ? 60_000 : 600_000
  timer = setTimeout(() => document.hidden || hover.value ? schedule() : load(), wait)
}
watch(storageKey, key => { choices.value = readChoices(globalThis.localStorage, key); draft.value = choices.value.extra })
watch(subject, () => { result.value = null; error.value = '' })
watch(url, load, { immediate: true })
onBeforeUnmount(() => { request?.abort(); clearTimeout(timer); themes.disconnect() })
</script>

<template>
  <section class="compare-panel" :class="{ panel: ofPortfolio, inside: !ofPortfolio }" aria-labelledby="compare-title" data-testid="compare-panel" :aria-busy="loading">
    <header>
      <h2 id="compare-title">{{ ofPortfolio ? 'Portfolio against the market' : `${main} against the market` }}</h2>
      <label v-if="ofPortfolio" class="book">Portfolio
        <select :value="book" data-testid="compare-book" @change="save({ book: $event.target.value })">
          <option value="all">All local portfolios</option>
          <option v-for="item in portfolios" :key="item.id" :value="item.id">{{ item.name }}{{ item.webull ? ' (Webull paper)' : '' }}</option>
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
    <p v-if="result?.message" role="status" data-testid="compare-message">{{ result.message }}</p>
    <div v-if="lines.length" :class="{ stale: loading && result }">
      <CompareChart :lines="lines" :interval="result.interval" :dark="dark" :label="chartLabel" @hover="hover = $event" />
    </div>
    <div v-if="rows.length" class="table-scroll">
      <table data-testid="compare-table">
        <thead><tr><th scope="col">Line</th>
          <th scope="col">{{ hover ? momentText(hover, result.interval) : 'Change' }}</th>
          <th scope="col" title="Difference in percentage points over the same days">{{ ofPortfolio ? 'Portfolio vs index' : 'vs S&P 500' }}</th>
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
    <p v-if="result" class="notes"><template v-for="note in result.notes" :key="note">{{ note + ' ' }}</template>
      <template v-if="ofPortfolio">Deposits and imports are not counted as gains. Stock splits are not adjusted. </template>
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
