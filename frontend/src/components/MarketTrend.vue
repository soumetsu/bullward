<script setup>
import { computed } from 'vue'

const props = defineProps({ name: String, history: Array })
const trend = computed(() => {
  const rows = props.history?.filter(row => Number.isFinite(row.price))
  if (!rows || rows.length < 2) return null
  const first = rows[0], last = rows.at(-1)
  const prices = rows.map(row => row.price)
  const low = Math.min(...prices), span = Math.max(...prices) - low
  const points = prices.map((price, i) => [
    3 + 234 * i / (prices.length - 1),
    span ? 44 - 38 * (price - low) / span : 25,
  ])
  return {
    line: points.join(' '), end: points.at(-1)[1],
    direction: last.price > first.price ? 'up' : last.price < first.price ? 'down' : '',
    label: `${props.name}, FRED daily. ${first.day}: ${first.price} to ${last.day}: ${last.price}.`,
  }
})
</script>

<template>
  <svg v-if="trend" viewBox="0 0 240 50" preserveAspectRatio="none" role="img"
       :aria-label="trend.label" :class="trend.direction">
    <title>{{ trend.label }}</title>
    <polygon :points="'3,49 ' + trend.line + ' 237,49'" fill="currentColor" opacity=".09" />
    <polyline :points="trend.line" fill="none" stroke="currentColor" stroke-width="1.9"
              stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" />
    <circle cx="237" :cy="trend.end" r="2.6" fill="currentColor" />
  </svg>
  <small v-else>Daily history unavailable</small>
</template>

<style scoped>
svg { display:block; width:100%; height:50px; margin:6px 0 10px; }
.up { color:#148058; }
.down { color:#c34442; }
[data-theme=dark] .up { color:#67d7a8; }
[data-theme=dark] .down { color:#ff9089; }
</style>
