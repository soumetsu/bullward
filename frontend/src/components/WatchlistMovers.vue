<script setup>
// Prompt 90: the largest rises and falls of the day among the tickers of the profile's watchlists.
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { requestJson } from '../api'
import { dayChange, money } from '../portfolioFormatting'
import { chartHref, routeHref } from '../routes'
import { chunkSymbols, dayMovers, onWatchlists } from '../watchlists'
import StockIcon from './StockIcon.vue'

const props = defineProps({ profile: { type: Object, required: true } })
const LIMIT = 120, READ_MS = 60_000        // three quote requests a minute at most
const symbols = ref(null)
const quotes = ref([])
const error = ref('')
const read = ref(null)
const checked = computed(() => (symbols.value ?? []).slice(0, LIMIT))
const movers = computed(() => dayMovers(quotes.value))
const sides = computed(() => [['Rising', movers.value.rises], ['Falling', movers.value.falls]])
const stamp = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' })
const dayName = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', weekday: 'short', month: 'short', day: 'numeric' })
let request, timer, stop

async function load() {
  clearTimeout(timer)
  request?.abort()
  const pending = request = new AbortController()
  const get = url => requestJson(url, { signal: pending.signal })
  try {
    const lists = await get('/api/profiles/' + props.profile.id + '/watchlists')
    const wanted = chunkSymbols(lists.flatMap(list => list.rows.map(row => row.symbol)), Infinity).flat()
    const answers = await Promise.allSettled(chunkSymbols(wanted.slice(0, LIMIT)).map(some =>
      get('/api/stocks/tape?' + new URLSearchParams({ symbols: some.join(',') }))))
    if (pending.signal.aborted) return
    symbols.value = wanted
    const known = new Set(wanted.slice(0, LIMIT)), found = answers.flatMap(answer => answer.value?.items ?? [])
    const fresh = new Set(found.map(item => item.symbol))
    // A quote that is missing this time keeps its last value.
    quotes.value = [...found, ...quotes.value.filter(item => known.has(item.symbol) && !fresh.has(item.symbol))]
    error.value = answers.some(answer => answer.status === 'rejected') ? 'Some quotes could not refresh.' : ''
    if (found.length) read.value = Date.now()
  } catch (cause) {
    if (pending.signal.aborted) return
    error.value = cause.message
  }
  schedule()
}
function schedule() { timer = setTimeout(() => document.hidden ? schedule() : load(), READ_MS) }
onMounted(() => { load(); stop = onWatchlists(load) })
onBeforeUnmount(() => { stop(); clearTimeout(timer); request?.abort() })
</script>

<template>
  <section class="panel movers" aria-labelledby="movers-heading" data-testid="watchlist-movers">
    <header><h2 id="movers-heading">Watchlist movers</h2>
      <small v-if="movers.date">{{ dayName.format(new Date(movers.date)) }} · {{ movers.traded }} of {{ checked.length }} {{ checked.length === 1 ? 'ticker' : 'tickers' }} traded<template v-if="read"> · updated {{ stamp.format(read) }} ET</template></small></header>
    <p v-if="error" role="alert">{{ error }} <button type="button" @click="load">Retry</button></p>
    <p v-if="!symbols && !error" role="status">Loading watchlist quotes…</p>
    <p v-else-if="symbols && !symbols.length">Your watchlists have no tickers yet. <a :href="routeHref('watchlists')">Create a watchlist</a>, or press ☆ Watch on the chart page.</p>
    <p v-else-if="symbols && !movers.rises.length && !movers.falls.length && !error">No price changes yet.</p>
    <div v-else-if="symbols" class="sides">
      <div v-for="[name, rows] in sides" :key="name">
        <h3>{{ name }}</h3>
        <ol v-if="rows.length">
          <li v-for="item in rows" :key="item.symbol"><a :href="chartHref({ symbol: item.symbol })"><StockIcon :symbol="item.symbol" />
            <strong>{{ item.symbol }}</strong><span>{{ money(item.last) }}</span>
            <b :class="item.percent > 0 ? 'gain' : 'loss'">{{ dayChange(item.percent) }}</b></a></li>
        </ol>
        <p v-else>None</p>
      </div>
    </div>
    <p v-if="symbols?.length" class="notes">Change since the previous close, as in the ticker tape.<template v-if="symbols.length > LIMIT"> The first {{ LIMIT }} of {{ symbols.length }} tickers are checked.</template></p>
  </section>
</template>

<style scoped>
.movers { padding:24px; margin-bottom:22px; font-variant-numeric:tabular-nums; }
header { display:flex; align-items:baseline; justify-content:space-between; flex-wrap:wrap; gap:4px 14px; }
h2 { margin:0; font-size:19px; }
h3 { margin:14px 0 4px; font-size:13px; }
.sides { display:grid; grid-template-columns:1fr 1fr; gap:0 34px; }
ol { margin:0; padding:0; list-style:none; }
li { border-top:1px solid var(--term-border); }
li a { display:grid; grid-template-columns:24px minmax(0,1fr) auto 78px; align-items:center; gap:10px; min-height:42px; color:inherit; text-decoration:none; font-size:14px; }
li a:hover strong { text-decoration:underline; }
li .stock-icon { width:24px; height:24px; }
li b { text-align:right; font-weight:600; }
.sides p { margin:6px 0; }
.notes { margin:12px 0 0; font-size:12px; }
#app .movers .gain { color:var(--term-pos); }
#app .movers .loss { color:var(--term-neg); }
#app .movers small, #app .movers .notes, #app .movers h3, #app .movers li span { color:var(--term-text-muted); }
@media (max-width:650px) { .movers { padding:16px; } .sides { grid-template-columns:1fr; } }
</style>
