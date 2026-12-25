<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { contractParts } from '../contractLabel'
import { formatMoney, formatPercent, parseFiniteNumber } from '../orderTicket'
import { loadQuotes, positionRow, sparkline } from '../quoteView'
import { routeHref } from '../routes'
import { onWatchlists } from '../watchlists'
import StockIcon from './StockIcon.vue'

const props = defineProps({ profile: Object, portfolio: Object, symbol: String, market: String, disabled: Boolean,
  popped: Boolean, start: String, list: String })
defineEmits(['select', 'pop'])
const lists = ref([])
const listId = ref('')
const watching = ref(props.start === 'watchlists')
const range = ref('Day')
const quotes = ref({})
const page = ref(0)
const pageSize = 12
const loading = ref(false)
const failed = ref(false)
const listError = ref(false)
const listsLoading = ref(true)
const listRequest = new AbortController()
const selectedList = computed(() => lists.value.find(list => list.id === listId.value))
const positions = computed(() => watching.value ? selectedList.value?.rows ?? [] : props.portfolio.position_details ?? [])
const ranges = computed(() => {
  const options = ['Day', '1W', '1M']
  if (props.market !== 'RTH') options.splice(1, 0, 'Extended')
  if (!watching.value && positions.value.some(row => parseFiniteNumber(row.gain) != null)) options.push('Total P&L')
  return options
})
const pageCount = computed(() => Math.max(1, Math.ceil(positions.value.length / pageSize)))
const visible = computed(() => positions.value.slice(page.value * pageSize, (page.value + 1) * pageSize).map(row => {
  const option = contractParts(row.symbol)
  return { ...row, option, code: row.symbol.replace(/\s/g, ''), ticker: option?.symbol ?? row.symbol }
}))
const rows = computed(() => visible.value.map(row => {
  const item = positionRow(row, quotes.value[row.code], range.value, props.market)
  const chart = item.points && item.regular.hasPrevious ? sparkline(item.points, item.regular.previous) : null
  return { ...item, chart }
}))
const tone = n => n > 0 ? 'positive' : n < 0 ? 'negative' : 'neutral'
const signed = n => formatMoney(n, { signed: true })
function tooltip(row) {
  const quote = range.value === 'Extended' ? row.extended : row.regular
  const lines = [row.option ? 'Chart ' + row.ticker : row.name]
  if (row.total || !quote) lines.push(row.source || (watching.value ? 'Watchlist snapshot' : 'Portfolio mark'))
  else lines.push([quote.sourceLabel, quote.timeText, quote.changeText].filter(Boolean).join(' · '))
  if (row.extended) lines.push([row.extended.label, row.extended.priceText, row.extended.changeText, row.extended.timeText].join(' · '))
  return lines.filter(Boolean).join('\n')
}
async function loadLists() {
  listsLoading.value = !lists.value.length
  listError.value = false
  try {
    lists.value = await requestJson('/api/profiles/' + props.profile.id + '/watchlists', { signal: listRequest.signal })
    listId.value = lists.value.find(list => list.id === listId.value)?.id ?? lists.value.find(list => list.id === props.list)?.id ?? lists.value.find(list => list.tag === props.portfolio.id)?.id ?? lists.value[0]?.id
  } catch { listError.value = true } finally { listsLoading.value = false }
}
watch([watching, listId, () => props.portfolio.id], () => { page.value = 0 })
watch(pageCount, count => { page.value = Math.min(page.value, count - 1) })
watch(ranges, options => { if (!options.includes(range.value)) range.value = 'Day' })
watch([() => visible.value.map(row => row.code).join(','), () => props.market], ([codes], _, onCleanup) => {
  quotes.value = {}
  failed.value = false
  loading.value = false
  if (!codes) return
  const controller = new AbortController()
  let timer
  async function refresh() {
    try {
      if (document.hidden) return
      loading.value = true
      const items = await loadQuotes(visible.value, props.market, controller.signal)
      if (!controller.signal.aborted) {
        quotes.value = Object.fromEntries(items.map(item => [item.symbol, item]))
        failed.value = false
      }
    } catch {
      if (!controller.signal.aborted) { failed.value = true; quotes.value = {} }
    } finally {
      if (!controller.signal.aborted) {
        loading.value = false
        timer = setTimeout(refresh, 30000)
      }
    }
  }
  refresh()
  onCleanup(() => { controller.abort(); clearTimeout(timer) })
}, { immediate: true })
let stop
onMounted(() => { loadLists(); stop = onWatchlists(loadLists) })
onBeforeUnmount(() => { stop(); listRequest.abort() })
</script>

<template>
  <aside class="panel chart-positions" :class="{ popped }" aria-label="Holdings and watchlists">
    <div class="viewer-tabs">
      <button :aria-pressed="!watching" @click="watching = false">Holdings</button>
      <button :aria-pressed="watching" @click="watching = true">Watchlists</button>
      <button v-if="!popped" class="viewer-pop" :aria-label="watching ? 'Pop out watchlists' : 'Pop out holdings'" :title="watching ? 'Pop out watchlists' : 'Pop out holdings'"
              @click="$emit('pop', watching ? { panel: 'watchlists', list: listId } : { panel: 'holdings' })">↗</button>
    </div>
    <div class="viewer-context">
      <select v-if="watching && lists.length" v-model="listId" aria-label="Choose watchlist">
        <option v-for="list in lists" :key="list.id" :value="list.id">{{ list.name }}</option>
      </select>
      <a v-if="watching" :href="routeHref('watchlists')" :target="popped ? '_blank' : undefined">Manage</a>
      <template v-else>
        <strong :title="portfolio.name">{{ portfolio.name }}</strong>
        <small>{{ positions.length }} open</small>
      </template>
    </div>
    <div v-if="positions.length" class="viewer-ranges" role="group" aria-label="Price change range">
      <button v-for="item in ranges" :key="item" :aria-pressed="range === item" @click="range = item">{{ item }}</button>
    </div>
    <div v-if="range === 'Total P&L' && portfolio.gain_loss != null" class="viewer-context">
      <small>{{ portfolio.webull ? 'Portfolio open P&L' : 'Portfolio total P&L' }}</small>
      <b :class="tone(portfolio.gain_loss)">{{ signed(portfolio.gain_loss) }}</b>
    </div>
    <p v-if="watching && listsLoading">Loading watchlists…</p>
    <p v-else-if="watching && listError">Watchlists unavailable. <button @click="loadLists">Retry</button></p>
    <p v-else-if="!positions.length">{{ watching ? (lists.length ? 'No tickers in this list.' : 'No saved watchlists.') : 'No open positions.' }}
      <button v-if="!watching" @click="watching = true">View watchlists</button></p>
    <div v-else class="viewer-body" :aria-busy="loading">
      <button v-for="(row, index) in rows" :key="row.code" class="viewer-row" :title="tooltip(row)"
              :aria-current="row.ticker === symbol ? 'true' : undefined" :disabled="disabled" @click="$emit('select', row.ticker)">
        <StockIcon :symbol="row.ticker" />
        <span class="viewer-name">
          <strong>{{ row.ticker }}</strong>
          <template v-if="row.option">
            <span>{{ row.option.date }} · ${{ row.option.strike }} {{ row.option.type }}</span>
            <small>{{ row.option.days < 0 ? 'Expired' : row.option.days + ' DTE' }}</small>
          </template>
          <small v-else>{{ row.name || (row.shares ? row.shares + ' shares' : row.source) }}</small>
          <small v-if="row.regular?.delayed || row.extended?.delayed">Delayed</small>
          <small v-else-if="!row.regular && row.price != null && !row.total">Snapshot</small>
        </span>
        <svg v-if="row.chart" viewBox="-2 -1 72 32" aria-hidden="true" :class="tone(row.percent)">
          <defs>
            <linearGradient :id="'viewer-line-' + index" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="0" y2="30">
              <stop :offset="row.chart.baseline / 30" stop-color="var(--term-pos)" />
              <stop :offset="row.chart.baseline / 30" stop-color="var(--term-neg)" />
            </linearGradient>
          </defs>
          <polygon :points="'0,' + row.chart.baseline + ' ' + row.chart.line + ' 66,' + row.chart.baseline"
                   :fill="'url(#viewer-line-' + index + ')'" opacity=".12"/>
          <path :d="'M0 ' + row.chart.baseline + ' H66'" stroke="currentColor" stroke-dasharray="2 3" opacity=".55"/>
          <polyline :points="row.chart.line" fill="none" :stroke="'url(#viewer-line-' + index + ')'" stroke-width="1.7"/>
          <circle cx="66" :cy="row.chart.last" r="2.4" fill="currentColor"/>
        </svg>
        <span class="viewer-price">
          <strong>{{ row.total ? signed(row.price) : formatMoney(row.price) }}</strong>
          <b v-if="!row.total || row.percent != null" :class="tone(row.percent)">{{ formatPercent(row.percent) }}</b>
          <span v-if="row.extended && !row.total" :class="tone(row.extended.change)">
            <i :aria-label="row.extended.label">{{ row.extended.icon }}</i>
            {{ range === 'Extended' ? row.extended.label : formatPercent(row.extended.changePercent) }}
          </span>
        </span>
      </button>
    </div>
    <small v-if="failed" role="status">Quotes unavailable · retrying</small>
    <div v-if="pageCount > 1" class="viewer-context">
      <button :disabled="page === 0" @click="page--">Previous</button>
      {{ page + 1 }} / {{ pageCount }}
      <button :disabled="page + 1 === pageCount" @click="page++">Next</button>
    </div>
  </aside>
</template>

<style scoped>
.chart-positions { display:flex; flex-direction:column; min-width:0; font-size:13px; color:var(--term-text); font-variant-numeric:tabular-nums; }
.viewer-tabs, .viewer-ranges, .viewer-context { display:flex; align-items:center; justify-content:space-between; gap:4px; }
.viewer-tabs { gap:0; border-bottom:1px solid var(--term-border); }
.viewer-tabs button { flex:1; padding:13px 4px; font-size:14px; }
#app .viewer-tabs button { border:0; border-radius:0; background:transparent; color:var(--term-text-muted); }
.viewer-tabs .viewer-pop { flex:0 0 38px; padding:13px 0; }
#app .viewer-tabs .viewer-pop:hover { color:var(--term-text); background:var(--term-hover); }
#app .viewer-tabs button[aria-pressed=true] { color:var(--term-text); box-shadow:inset 0 -3px var(--term-accent); }
.viewer-context { padding:10px 12px; gap:10px; }
.viewer-context strong, .viewer-name small { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.viewer-context small { flex-shrink:0; }
.viewer-context select { min-width:0; padding:5px; }
.viewer-ranges { padding:0 9px 10px; gap:2px; }
.viewer-ranges button, .viewer-context button, p button { padding:5px 4px; font-size:11.5px; white-space:nowrap; border-radius:4px; }
.viewer-ranges button { flex:auto; }
#app .viewer-ranges button[aria-pressed=true] { background:var(--term-accent-soft); border-color:var(--term-accent); color:var(--term-accent-hover); }
.viewer-body { overflow:auto; min-height:0; }
#app .viewer-row { display:flex; width:100%; align-items:center; gap:8px; min-height:72px; text-align:left; padding:10px; border:0; border-top:1px solid var(--term-border); border-radius:0; background:transparent; color:var(--term-text); }
#app .viewer-row:hover { background:var(--term-hover); }
#app .viewer-row[aria-current] { background:var(--term-accent-soft); box-shadow:inset 3px 0 var(--term-accent); }
#app .viewer-row:focus-visible { outline-offset:-3px; }
.viewer-row .stock-icon { width:28px; height:28px; }
.viewer-row svg { width:22%; max-width:80px; flex-shrink:0; }
.viewer-name, .viewer-price { display:grid; gap:4px; }
.viewer-name { flex:1; min-width:0; overflow-wrap:anywhere; }
.viewer-name span { font-size:12px; line-height:1.4; }
.viewer-price { justify-items:end; white-space:nowrap; font-size:14px; }
.viewer-price b { padding:3px 6px; border-radius:4px; font-size:12px; }
.viewer-price span { font-size:12px; }
.viewer-price i { font:normal 15px/1 system-ui; color:var(--term-accent); }
#app .positive { color:var(--term-pos); }
#app .negative { color:var(--term-neg); }
#app .viewer-price b { color:white; background:#52606d; }
#app .viewer-price b.positive { background:#087960; color:white; }
#app .viewer-price b.negative { background:#bf283c; color:white; }
.chart-positions p, .chart-positions > small { margin:12px; color:var(--term-text-muted); }
@media (min-width:951px) { .chart-positions:not(.popped) { contain:size; min-height:300px; } }
@media (max-width:950px) { .chart-positions:not(.popped) { max-height:340px; grid-column:1/-1; } }
.popped { max-height:calc(100vh - 28px); }
</style>
