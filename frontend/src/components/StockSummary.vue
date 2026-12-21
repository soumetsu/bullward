<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { loadDetails, sessionSummary } from '../quoteView'
import { normalizeStockSummary } from '../orderTicket'
import StockIcon from './StockIcon.vue'

const props = defineProps({ symbol: String, paper: Boolean, market: String })
const details = ref(null)
const summary = computed(() => normalizeStockSummary(details.value?.quote, { paper: props.paper }))
const extended = computed(() => sessionSummary(details.value?.quote?.extended, props.market))
const controller = new AbortController()
let timer
async function refresh() {
  try {
    details.value = await loadDetails(props.symbol, props.paper, props.market, controller.signal)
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
    <template v-if="summary">
      <div class="last">{{ summary.priceText }}</div>
      <strong v-if="summary.hasPrevious" :class="{ gain: summary.changeTone === 'positive', loss: summary.changeTone === 'negative' }">{{ summary.changeText }}</strong>
      <small v-if="summary.hasPrevious">Day change from {{ summary.previousText }} previous close</small>
      <small v-else>Day change unavailable</small>
      <small>{{ summary.sourceLabel }}<template v-if="summary.delayed"> · Delayed</template><template v-if="summary.timeText"> · {{ summary.timeText }}</template></small>
      <div v-if="extended" class="extended-quote">
        <small><b aria-hidden="true">{{ extended.icon }}</b> {{ extended.label }} · {{ extended.timeText }}</small>
        <div>{{ extended.priceText }} <strong :class="extended.changeTone">{{ extended.changeText }}</strong></div>
        <small v-if="extended.delayed">Delayed</small>
      </div>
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
.extended-quote { margin-top:12px; padding-top:6px; border-top:1px solid var(--term-border); font-size:15px; }
.extended-quote div { display:flex; flex-wrap:wrap; gap:4px 8px; margin-top:4px; align-items:baseline; font-weight:600; }
.extended-quote strong { font-size:13px; }
.extended-quote b { color:var(--term-accent); font-size:15px; }
#app .extended-quote .positive { color:var(--term-pos); }
#app .extended-quote .negative { color:var(--term-neg); }
</style>
