<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { loadDetails, rangeBars, sessionSummary } from '../quoteView'
import { normalizeStockSummary } from '../orderTicket'
import StockIcon from './StockIcon.vue'

const props = defineProps({ symbol: String, paper: Boolean, market: String })
const details = ref(null)
const summary = computed(() => normalizeStockSummary(details.value?.quote, { paper: props.paper }))
const extended = computed(() => sessionSummary(details.value?.quote?.extended, props.market))
const bars = computed(() => rangeBars(details.value?.quote, summary.value?.price))
const amount = value => value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: value < 1 ? 4 : 2 })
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
      <dl v-if="bars.length" class="range-bars" data-testid="range-bars">
        <div v-for="bar in bars" :key="bar.key" :data-range="bar.key">
          <dt>{{ bar.label }}</dt>
          <dd role="img" :aria-label="`${bar.label}: ${amount(bar.low)} to ${amount(bar.high)}. The price of ${amount(summary.price)} is ${Math.round(bar.at)} percent of the way up.`">
            <span>{{ amount(bar.low) }}</span><i><b :style="{ left: bar.at + '%' }"></b></i><span>{{ amount(bar.high) }}</span></dd>
        </div>
      </dl>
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
.range-bars { display:grid; gap:9px; margin:14px 0 0; }
.range-bars dt { font-size:12px; text-transform:none; }
.range-bars dd { display:flex; align-items:center; gap:9px; margin:3px 0 0; font-size:13px; }
#app .range-bars dt { color:var(--term-text-muted); }
.range-bars i { position:relative; flex:1; min-width:40px; height:4px; border-radius:2px; background:var(--term-border-strong); }
.range-bars b { position:absolute; top:-4px; width:3px; height:12px; margin-left:-1.5px; border-radius:1px; background:var(--term-text); }
.gain { color:#087247; }
.loss { color:#ab3434; }
.extended-quote { margin-top:12px; padding-top:6px; border-top:1px solid var(--term-border); font-size:15px; }
.extended-quote div { display:flex; flex-wrap:wrap; gap:4px 8px; margin-top:4px; align-items:baseline; font-weight:600; }
.extended-quote strong { font-size:13px; }
.extended-quote b { color:var(--term-accent); font-size:15px; }
#app .extended-quote .positive { color:var(--term-pos); }
#app .extended-quote .negative { color:var(--term-neg); }
</style>
