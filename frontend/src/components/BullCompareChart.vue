<script setup>
// Compare with the S&P 500 and other indexes, drawn by Bullward's engine: percent-change lines from 0,
// dashed while only today's holdings are assumed, with "Your cost" and the zero line.
import { computed } from 'vue'
import BullChart from './BullChart.vue'
import { lineData, percent, splitAssumed } from '../compare.js'

const props = defineProps({
  lines: { type: Array, required: true },
  cost: { type: Number, default: null },
  interval: String,
  dark: Boolean,
  label: String,
})
const emit = defineEmits(['hover'])
const series = computed(() => [...props.lines].reverse().flatMap(item => {
  const parts = splitAssumed(item.points, item.assumed)
  return parts.map((points, index) => ({
    id: `${item.key}:${index}`, name: index === 0 && parts[1].length ? `${item.label} (assumed)` : item.label,
    color: item.color, width: 2, style: index === 0 ? 'dashed' : 'solid', points: lineData(points),
  })).filter(part => part.points.length)
}))
const overlays = computed(() => ({
  lines: [
    { id: 'zero', price: 0, color: props.dark ? '#5c5c5c' : '#9aa7a0', style: 'dashed', axisLabel: '0%' },
    ...(Number.isFinite(props.cost) ? [{ id: 'cost', price: props.cost, color: props.dark ? '#8a8a8a' : '#66736e', style: 'dotted',
      title: 'Your cost', axisLabel: percent(props.cost), tooltip: 'The level at which the holdings would be worth what they cost' }] : []),
  ],
}))
</script>

<template>
  <BullChart class="compare-bull compare-canvas" :lines="series" :overlays="overlays" :price-format="percent" :tools="false" :wheel="false"
             height="300px" :label="label" @crosshair="emit('hover', $event === null ? null : $event * 1000)" />
</template>

<style scoped>
@media (max-width: 650px) { .compare-bull :deep(.bull-canvas) { height: 240px !important; } }
</style>
