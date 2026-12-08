<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { requestJson } from '../api'
import { dayChange, money } from '../portfolioFormatting'
import StockIcon from './StockIcon.vue'

const props = defineProps({ symbol: String, paper: Boolean })
const details = ref(null)
const quote = computed(() => details.value?.quote)
const change = computed(() => quote.value ? quote.value.price - quote.value.previous : null)
const controller = new AbortController()
let timer
async function refresh() {
  try {
    const query = new URLSearchParams({ symbol: props.symbol, paper: props.paper })
    details.value = await requestJson('/api/stocks/details?' + query, { signal: controller.signal })
  } catch {
    details.value = null
  } finally {
    if (!controller.signal.aborted) timer = setTimeout(refresh, 30000)
  }
}
onMounted(refresh)
onBeforeUnmount(() => { clearTimeout(timer); controller.abort() })
</script>

<template>
  <section class="stock-summary" aria-label="Stock summary">
    <div class="identity">
      <StockIcon :symbol="symbol"/>
      <div class="company">
        <div class="symbol-row"><strong>{{ symbol }}</strong><slot /></div>
        <div>{{ details?.name }}</div>
      </div>
    </div>
    <template v-if="quote">
      <div class="last">{{ money(quote.price) }}</div>
      <strong :class="{ gain: change > 0, loss: change < 0 }">{{ change > 0 ? '+' : '' }}{{ money(change) }} ({{ dayChange(100 * change / quote.previous) }})</strong>
      <small>Day change from {{ money(quote.previous) }} previous close</small>
      <small>{{ paper ? 'Webull PaperTrade' : 'Webull' }} · {{ new Date(quote.time).toLocaleString('en-US', { timeZone: 'America/New_York', timeZoneName: 'short' }) }}</small>
    </template>
    <small v-else>Day change unavailable</small>
  </section>
</template>

<style scoped>
.stock-summary { padding-bottom:15px; margin-bottom:18px; border-bottom:1px solid #dfe6df; font-variant-numeric:tabular-nums; }
.identity { display:flex; align-items:center; gap:10px; overflow-wrap:anywhere; }
.company { flex:1; min-width:0; }
.symbol-row { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.last { font-size:26px; margin:12px 0 3px; }
small { display:block; margin-top:5px; line-height:1.4; }
.gain { color:#087247; }
.loss { color:#ab3434; }
</style>
