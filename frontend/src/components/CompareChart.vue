<script setup>
// Percent-change lines on one axis, all starting at 0.
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { LineSeries, LineStyle, createChart } from 'lightweight-charts'
import { lineData, momentText, percent, splitAssumed, tickText } from '../compare.js'

const props = defineProps({
  // [{ key, label, color, points: [[ms, percent]], assumed }], the main line first. Dashed until `assumed` (ms), if any.
  lines: { type: Array, required: true },
  cost: { type: Number, default: null },        // the level at which the holdings would be worth what they cost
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
  drawn = [...props.lines].reverse().flatMap(item => {
    const parts = splitAssumed(item.points, item.assumed)
    return parts.map((points, index) => ({ points, dashed: index === 0 })).filter(part => part.points.length).map(({ points, dashed }) => {
      const named = !dashed || !parts[1].length       // one name and one value label for each line
      const line = chart.addSeries(LineSeries, {
        color: item.color, lineWidth: 2, lineStyle: dashed ? LineStyle.Dashed : LineStyle.Solid, title: names && named ? item.label : '',
        lastValueVisible: named, priceLineVisible: false, crosshairMarkerRadius: 4,
        priceFormat: { type: 'custom', minMove: 0.01, formatter: percent },
      })
      line.setData(lineData(points))
      return line
    })
  })
  if (Number.isFinite(props.cost)) drawn.at(-1)?.createPriceLine({ price: props.cost, color: props.dark ? '#8a8a8a' : '#66736e', lineWidth: 1,
    lineStyle: LineStyle.Dotted, axisLabelVisible: names, title: names ? 'Your cost' : '' })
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
watch(() => [props.lines, props.dark, props.cost], draw)
onBeforeUnmount(() => { chart?.remove(); chart = undefined })
</script>

<template>
  <div ref="host" class="compare-canvas" role="img" :aria-label="label"></div>
</template>

<style scoped>
.compare-canvas { width:100%; height:300px; }
@media (max-width:650px) { .compare-canvas { height:240px; } }
</style>
