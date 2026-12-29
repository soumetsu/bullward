<script setup>
// Prompt 96: one share trade of an automation run on Bullward's chart — the saved candles around it (a bounded server
// read, never the symbol's whole history), its entry, stop, target and exit, the held period shaded, and buy/exit
// markers. Option trades have no replay: no option-premium candles are saved, and the underlying's candles would not
// match the option's prices. Read-only: nothing here places or changes an order.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { historyRows } from '../chartHistory'
import { candleAt, exitLabel, minutes, money, replayInterval, rMultiple, tone, tradeOverlays } from '../performance'
import BullChart from './BullChart.vue'

const props = defineProps({ trade: { type: Object, required: true }, run: { type: String, required: true } })
defineEmits(['close'])
const INTERVALS = { '1m': '1m', '5m': '5m', '15m': '15m', '1h': '1h', '1d': 'D' }
const option = computed(() => props.trade.instrument === 'option')
const interval = ref(replayInterval(props.trade) ?? '5m')
const rows = ref([])
const error = ref('')
const loading = ref(false)
let controller = null
const overlays = computed(() => tradeOverlays(props.trade))
const selected = computed(() => candleAt(rows.value, props.trade.opened_at))

async function load() {
  controller?.abort()
  rows.value = []
  error.value = ''
  if (option.value) return
  const request = new AbortController()
  controller = request
  loading.value = true
  try {
    const path = `/api/performance/runs/${encodeURIComponent(props.run)}/replay/${encodeURIComponent(props.trade.id)}`
    const data = await requestJson(path + '?' + new URLSearchParams({ interval: interval.value }), { signal: request.signal })
    if (controller === request) rows.value = historyRows(data, Infinity)
  } catch (cause) {
    if (controller === request && cause?.name !== 'AbortError') error.value = cause.message
  } finally {
    if (controller === request) loading.value = false
  }
}

watch(() => props.trade.id, () => {
  const next = replayInterval(props.trade) ?? '5m'
  if (next !== interval.value) interval.value = next
  else load()
})
watch(interval, load)
onMounted(load)
onBeforeUnmount(() => controller?.abort())
</script>

<template>
  <section class="trade-replay" :aria-label="`Replay of the ${trade.symbol} trade`" data-testid="trade-replay">
    <header>
      <strong>{{ trade.symbol }}</strong>
      <span>{{ trade.playbook || 'Automation' }}</span>
      <span :class="tone(trade.realized)">{{ money(trade.realized, true) }} · {{ rMultiple(trade.r) }}</span>
      <span>{{ exitLabel(trade.exit_reason) }} · held {{ minutes(trade.hold_minutes) }}</span>
      <span v-if="!option" class="replay-intervals" role="group" aria-label="Candle interval">
        <button v-for="(label, id) in INTERVALS" :key="id" type="button" :aria-pressed="interval === id" @click="interval = id">{{ label }}</button>
      </span>
      <button type="button" class="replay-close" @click="$emit('close')">Close replay</button>
    </header>
    <p v-if="option" class="replay-note">Option trades have no replay: the app saves no option-premium candles, and the
      underlying's candles would not match the option's prices.</p>
    <p v-else-if="error" class="replay-note" role="alert">{{ error }}</p>
    <p v-else-if="loading && !rows.length" class="replay-note" role="status">Loading candles…</p>
    <p v-else-if="!rows.length" class="replay-note">No saved {{ interval }} candles of {{ trade.symbol }} around this trade. Try a larger candle size.</p>
    <BullChart v-else :rows="rows" :overlays="overlays" :selected="selected" :tools="false" :show-sma-markers="false" height="320px"
               :drawing-key="'replay-' + trade.id" :label="`${trade.symbol} candles around the trade, with entry, stop, target and exit`" />
  </section>
</template>

<style scoped>
.trade-replay { border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff); overflow: hidden; margin-top: 10px; }
.trade-replay header { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; padding: 6px 8px; border-bottom: 1px solid var(--term-border, #d5dce2);
  font-size: 12px; font-variant-numeric: tabular-nums; }
.trade-replay header span { color: var(--term-text-muted, #52606d); }
.trade-replay header span.positive-change, .trade-replay header span.negative-change { font-weight: 600; }
.replay-intervals { display: inline-flex; gap: 2px; margin-left: auto; }
.replay-intervals button { padding: 1px 6px; border: 1px solid transparent; border-radius: var(--term-radius, 3px); background: transparent;
  color: var(--term-text-muted, #52606d); font-size: 11px; font-weight: 600; }
.replay-intervals button[aria-pressed='true'] { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); color: var(--term-accent, #1d4ed8); }
.replay-close { font-size: 11px; padding: 2px 8px; }
.replay-note { margin: 0; padding: 16px 10px; color: var(--term-text-muted, #52606d); font-size: 12px; }
</style>
