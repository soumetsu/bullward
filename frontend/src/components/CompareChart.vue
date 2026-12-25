<script setup>
// Percent-change lines on one axis, all starting at 0.
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { LineSeries, LineStyle, createChart } from 'lightweight-charts'
import { lineData, momentText, percent, tickText } from '../compare.js'

const props = defineProps({
  lines: { type: Array, required: true },       // [{ key, label, color, points: [[ms, percent]] }], the main line first
  interval: String,
  dark: Boolean,
  label: String,
})
const emit = defineEmits(['hover'])
const host = ref(null)
let chart, drawn = []

function draw() {
  if (!chart) return
  const grid = { color: props.dark ? '#161616' : '#f0f3f1' }, border = props.dark ? '#262626' : '#e3e9e5'
  chart.applyOptions({
    layout: { background: { type: 'solid', color: props.dark ? '#000000' : '#ffffff' }, textColor: props.dark ? '#b8b8b8' : '#66736e' },
    grid: { vertLines: grid, horzLines: grid },
    rightPriceScale: { borderColor: border },
    timeScale: { borderColor: border, timeVisible: props.interval !== '1d' },
    localization: { locale: 'en-US', timeFormatter: time => momentText(time * 1000, props.interval) },
  })
  for (const line of drawn) chart.removeSeries(line)
  const names = host.value.clientWidth > 500      // on a phone the names would cover the lines: the table has them
  // The main line is drawn last, so it lies on top.
  drawn = [...props.lines].reverse().map(item => {
    const line = chart.addSeries(LineSeries, {
      color: item.color, lineWidth: 2, title: names ? item.label : '', priceLineVisible: false, crosshairMarkerRadius: 4,
      priceFormat: { type: 'custom', minMove: 0.01, formatter: percent },
    })
    line.setData(lineData(item.points))
    return line
  })
  drawn[0]?.createPriceLine({ price: 0, color: props.dark ? '#5c5c5c' : '#9aa7a0', lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: false })
  chart.timeScale().fitContent()
}

onMounted(() => {
  chart = createChart(host.value, {
    autoSize: true,
    layout: { fontFamily: 'Segoe UI, sans-serif', fontSize: 12, attributionLogo: true },
    rightPriceScale: { scaleMargins: { top: 0.12, bottom: 0.1 } },
    timeScale: { secondsVisible: false, fixLeftEdge: true, fixRightEdge: true, lockVisibleTimeRangeOnResize: true, tickMarkFormatter: tickText },
    handleScroll: { mouseWheel: false, vertTouchDrag: false },
    handleScale: { mouseWheel: false },
  })
  chart.subscribeCrosshairMove(({ time }) => emit('hover', typeof time === 'number' ? time * 1000 : null))
  draw()
})
watch(() => [props.lines, props.dark], draw)
onBeforeUnmount(() => { chart?.remove(); chart = undefined })
</script>

<template>
  <div ref="host" class="compare-canvas" role="img" :aria-label="label"></div>
</template>

<style scoped>
.compare-canvas { width:100%; height:300px; }
@media (max-width:650px) { .compare-canvas { height:240px; } }
</style>
