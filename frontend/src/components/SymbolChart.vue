<script setup>
// A self-loading Bullward chart for one ticker that any page can embed (Automation desk, Trade Analyzer, ...).
// It reads saved candles, and with a portfolio it shows that portfolio's position, orders, fills and automation levels.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { requestJson } from '../api'
import { chartHref } from '../routes'
import TradingChart from './TradingChart.vue'
import { historyRows } from '../chartHistory'

const props = defineProps({
  symbol: { type: String, required: true },
  book: { type: String, default: null },
  bookName: { type: String, default: '' },
  automationBook: { type: String, default: null },
  details: { type: Array, default: () => [] },
  levels: { type: Object, default: null },
  interval: { type: String, default: '5m' },
  session: { type: String, default: 'RTH' },
  height: { type: String, default: '300px' },
  title: { type: String, default: '' },
  market: { type: String, default: '' },
})
const INTERVALS = { '1m': '1m', '5m': '5m', '15m': '15m', '1h': '1h', '1d': 'D' }
const LOOKBACK = { '1m': 3 * 3600, '5m': 2 * 86400, '15m': 5 * 86400, '1h': 21 * 86400, '1d': 365 * 86400 }
const current = ref(INTERVALS[props.interval] ? props.interval : '5m')
const rows = ref([])
const loading = ref(false)
const error = ref('')
const ticker = computed(() => String(props.symbol || '').toUpperCase())
const href = computed(() => chartHref({ symbol: ticker.value }))
let controller = null
let timer = null

async function load() {
  if (!ticker.value || document.hidden) return
  controller?.abort()
  const request = new AbortController()
  controller = request
  loading.value = !rows.value.length
  try {
    const query = new URLSearchParams({ symbol: ticker.value, interval: current.value, session: props.session })
    const data = await requestJson('/api/history?' + query, { signal: request.signal })
    if (request.signal.aborted) return
    rows.value = historyRows(data)
    error.value = ''
  } catch (cause) {
    if (!request.signal.aborted) error.value = cause.message
  } finally {
    if (controller === request) loading.value = false
  }
}
function restart() {
  clearInterval(timer)
  rows.value = []
  error.value = ''
  load()
  timer = setInterval(load, current.value === '1d' ? 60000 : 15000)
}
watch([ticker, current, () => props.session], restart, { immediate: true })
onBeforeUnmount(() => {
  clearInterval(timer)
  controller?.abort()
})
</script>

<template>
  <section class="symbol-chart" :aria-label="(title || ticker) + ' chart'" data-testid="symbol-chart">
    <header>
      <strong>{{ title || ticker }}</strong>
      <span class="symbol-intervals" role="group" aria-label="Candle interval">
        <button v-for="(label, id) in INTERVALS" :key="id" type="button" :aria-pressed="current === id" @click="current = id">{{ label }}</button>
      </span>
      <a :href="href" target="_blank" rel="noopener">Open full chart ↗</a>
    </header>
    <p v-if="error && !rows.length" class="symbol-note" role="alert">{{ error }}</p>
    <p v-else-if="loading" class="symbol-note" role="status">Loading candles…</p>
    <p v-else-if="!rows.length" class="symbol-note">No saved {{ current }} candles for {{ ticker }} yet.</p>
    <TradingChart v-else engine="bullward" :rows="rows" :symbol="ticker" :book="book" :book-name="bookName" :automation-book="automationBook ?? book"
                  :details="details" :levels="levels" :market="market" :tools="false" :height="height" :conflate="true"
                  :lookback="LOOKBACK[current]" :drawing-key="ticker" />
  </section>
</template>

<style scoped>
.symbol-chart { border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff); overflow: hidden; }
.symbol-chart header { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 5px 8px; border-bottom: 1px solid var(--term-border, #d5dce2); font-size: 12px; }
.symbol-chart header a { margin-left: auto; font-size: 11px; }
.symbol-intervals { display: inline-flex; gap: 2px; }
.symbol-intervals button { padding: 1px 6px; border: 1px solid transparent; border-radius: var(--term-radius, 3px); background: transparent;
  color: var(--term-text-muted, #52606d); font-size: 11px; font-weight: 600; }
.symbol-intervals button[aria-pressed='true'] { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); color: var(--term-accent, #1d4ed8); }
.symbol-note { margin: 0; padding: 16px 10px; color: var(--term-text-muted, #52606d); font-size: 12px; }
</style>
