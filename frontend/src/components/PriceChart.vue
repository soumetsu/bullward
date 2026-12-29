<script>
export default { inheritAttrs: false }
</script>

<script setup>
// Draws a price chart with the engine chosen in the chart-engine switch: Bullward's own or TradingView's.
// Props and events pass straight through; the TradingView chart ignores the Bullward-only ones.
import { computed, ref, useAttrs } from 'vue'
import BullChart from './BullChart.vue'
import CandleChart from './CandleChart.vue'
import { chartEngine } from '../chartPreference'

const props = defineProps({ engine: { type: String, default: '' } })
const attrs = useAttrs()
const BULLWARD_ONLY = new Set(['trading', 'drawingKey', 'drawing-key', 'tools', 'watermark', 'height', 'lines', 'priceFormat', 'price-format',
  'markers', 'label', 'wheel', 'onOrderIntent', 'onOrderMove', 'onLineAction', 'onCrosshair'])
const active = computed(() => props.engine || chartEngine.value)
const tradingViewAttrs = computed(() => Object.fromEntries(Object.entries(attrs).filter(([name]) => !BULLWARD_ONLY.has(name))))
const inner = ref(null)
defineExpose({
  resetView: () => inner.value?.resetView(),
  visibleRange: () => inner.value?.visibleRange() ?? null,
  screenshot: () => inner.value?.screenshot(),
  clearGhost: () => inner.value?.clearGhost?.(),
  closeMenu: () => inner.value?.closeMenu?.(),
  cancelInteraction: () => inner.value?.cancelInteraction?.(),
  engine: active,
})
</script>

<template>
  <BullChart v-if="active === 'bullward'" ref="inner" v-bind="attrs" />
  <CandleChart v-else ref="inner" v-bind="tradingViewAttrs" />
</template>
