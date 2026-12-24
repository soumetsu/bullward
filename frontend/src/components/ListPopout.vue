<script setup>
// The holdings and watchlists of the chart page in a window of their own.
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { CHART_SYMBOL_KEY, chartAnswer, openerChart, showInChart } from '../chartLink'
import ChartPositions from './ChartPositions.vue'

const props = defineProps({ panel: String, list: String, profile: Object, portfolio: Object, market: String })
const shown = ref(''), notice = ref('')
let asked = ''
function readChart() { shown.value = openerChart()?.symbol ?? '' }
function select(symbol) {
  notice.value = ''
  asked = symbol
  if (!showInChart(symbol)) notice.value = symbol + ' opened in a separate chart tab.'
}
function onMessage(event) {
  const symbol = chartAnswer(event)
  if (!symbol) return
  shown.value = symbol
  notice.value = asked && symbol !== asked ? `The chart stays on ${symbol} while an order, an AI decision or automation is running there.` : ''
}
function onStorage(event) { if (event.key === CHART_SYMBOL_KEY) readChart() }

onMounted(() => {
  document.title = (props.panel === 'watchlists' ? 'Watchlists' : 'Holdings') + ' · Bullward'
  readChart()
  window.addEventListener('message', onMessage)
  window.addEventListener('storage', onStorage)
  window.addEventListener('focus', readChart)
})
onBeforeUnmount(() => {
  window.removeEventListener('message', onMessage)
  window.removeEventListener('storage', onStorage)
  window.removeEventListener('focus', readChart)
})
</script>

<template>
  <ChartPositions popped :start="panel" :list="list" :profile="profile" :portfolio="portfolio" :symbol="shown" :market="market" @select="select" />
  <p v-if="notice" class="list-notice" role="status">{{ notice }}</p>
</template>

<style scoped>
.list-notice { margin:10px 2px 0; font-size:12px; color:var(--term-text-muted); }
</style>
