<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { CandlestickSeries, HistogramSeries, LineSeries, TickMarkType, createChart, createSeriesMarkers } from 'lightweight-charts'
import { DOWN_COLOR, UP_COLOR, indicatorColor, recentLogicalRange, toChartData, utcTime } from '../chartData'

const props = defineProps({
  rows: { type: Array, required: true },
  selected: { type: String, default: '' },
  indicators: { type: Object, required: true },
  labels: { type: Array, default: () => [] },
  showSmaMarkers: { type: Boolean, default: true },
  flatColor: { type: String, default: '' },
  showPriceLine: { type: Boolean, default: true },
  lookback: { type: Number, default: null },
})
const emit = defineEmits(['select', 'hover'])
const host = ref(null)
let chart, priceSeries, volumeSeries
let markers
const lines = new Map()
const oscillatorTypes = computed(() => new Set(props.indicators.series
  .map(item => item.type).filter(type => type === 'macd' || type === 'rsi')))
let byTime = new Map()
let times = []
let followingPreset = true
function showSelection(timestamp) {
  const row = byTime.get(Date.parse(timestamp) / 1000)
  if (row) chart?.setCrosshairPosition(row.close, row.time, priceSeries)
}
function resetView() {
  followingPreset = true
  if (!chart || !times.length) return
  priceSeries.priceScale().applyOptions({ autoScale: true })
  const timeScale = chart.timeScale()
  if (props.lookback === null) {
    timeScale.fitContent()
    return
  }

  timeScale.setVisibleLogicalRange(recentLogicalRange(times, props.lookback))
}

function stopFollowingPreset() { followingPreset = false }
function onPointerMove(event) {
  if ((event.buttons & 1) && (event.movementX || event.movementY)) stopFollowingPreset()
}
function visibleRange() { return chart?.timeScale().getVisibleRange() }
function screenshot() { return chart.takeScreenshot(true, false) }
function showIndicators() {
  if (!chart) return
  const active = new Set(props.indicators.series.map(item => item.id))
  for (const [id, line] of lines) {
    if (!active.has(id)) {
      chart.removeSeries(line)
      lines.delete(id)
    }
  }
  const oscillatorPanes = new Map()
  for (const item of props.indicators.series) {
    if (oscillatorTypes.value.has(item.type) && lines.has(item.id)) {
      oscillatorPanes.set(item.type, lines.get(item.id).getPane())
    }
  }
  for (const item of props.indicators.series) {
    if (item.type === 'range') continue
    if (!lines.has(item.id)) {
      if (oscillatorTypes.value.has(item.type) && !oscillatorPanes.has(item.type)) {
        oscillatorPanes.set(item.type, chart.addPane())
      }
      const paneIndex = oscillatorPanes.get(item.type)?.paneIndex() ?? 0
      const seriesType = item.component === 'Histogram' ? HistogramSeries : LineSeries
      lines.set(item.id, chart.addSeries(seriesType, {
        color: indicatorColor(item), lineWidth: 2, priceLineVisible: false, lastValueVisible: false,
        ...(item.type === 'rsi' ? { autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }) } : {}),
      }, paneIndex))
    }
    lines.get(item.id).setData(item.points.map(({ timestamp, value }) => ({
      time: Date.parse(timestamp) / 1000, ...(value === null ? {} : { value }),
    })))
  }
}
function showMarkers() {
  if (!chart) return
  markers.setMarkers([...(props.showSmaMarkers ? props.indicators.crossovers : []).map(({ timestamp, direction }) => ({
    time: Date.parse(timestamp) / 1000,
    position: direction === 'up' ? 'belowBar' : 'aboveBar',
    shape: direction === 'up' ? 'arrowUp' : 'arrowDown',
    color: direction === 'up' ? UP_COLOR : DOWN_COLOR,
    text: direction === 'up' ? 'SMA up' : 'SMA down',
  })), ...props.labels.filter((label) => byTime.has(Date.parse(label.timestamp) / 1000)).map((label) => ({
    time: Date.parse(label.timestamp) / 1000, position: 'aboveBar', shape: 'circle', color: '#182b42', text: label.text,
  }))].sort((a, b) => a.time - b.time))
}
function load(newRows, oldRows) {
  if (!chart) return
  const { candles, prices, volumes } = toChartData(newRows)
  if (props.flatColor) {
    for (const price of prices) {
      if (price.open === price.close) price.color = props.flatColor
    }
  }
  const oldTimes = times
  times = prices.map(({ time }) => time)
  byTime = new Map(candles.map((row) => [row.time, row]))
  // A change at the latest timestamp can be applied without resetting the viewport.
  const tail = oldRows ? oldRows.length - 1 : -1
  const canUpdate = tail >= 0 && newRows.length >= oldRows.length &&
    newRows[tail].timestamp === oldRows[tail].timestamp &&
    oldRows.slice(0, tail).every((row, index) => row === newRows[index])
  if (canUpdate) {
    for (let index = tail; index < prices.length; index++) {
      priceSeries.update(prices[index])
      volumeSeries.update(volumes[index])
    }
  } else {
    priceSeries.setData(prices)
    volumeSeries.setData(volumes)
  }
  if (!oldTimes.length || (followingPreset && (times.length !== oldTimes.length ||
      times[0] !== oldTimes[0] || times.at(-1) !== oldTimes.at(-1)))) resetView()
  showSelection(props.selected)
}
onMounted(() => {
  chart = createChart(host.value, {
    autoSize: true,
    layout: { background: { type: 'solid', color: '#ffffff' }, textColor: '#66736e', fontFamily: 'Segoe UI, sans-serif', fontSize: 12, attributionLogo: true,
      panes: { separatorColor: '#e3e9e5', separatorHoverColor: '#c7d9d0' } },
    grid: { vertLines: { color: '#f0f3f1' }, horzLines: { color: '#eef2ef' } },
    rightPriceScale: { borderColor: '#e3e9e5' },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: '#e3e9e5',
      tickMarkFormatter: (time, type) => type === TickMarkType.Time ? utcTime(time * 1000) : null },
    localization: { locale: 'en-US', timeFormatter: (time) => new Date(time * 1000).toISOString().replace('T', ' ').replace('.000Z', ' UTC') },
  })
  priceSeries = chart.addSeries(CandlestickSeries, { upColor: UP_COLOR, downColor: DOWN_COLOR, borderVisible: false, wickUpColor: UP_COLOR, wickDownColor: DOWN_COLOR,
    priceLineVisible: props.showPriceLine,
    priceFormat: { type: 'price', precision: 2, minMove: 0.01 } }, 0)
  markers = createSeriesMarkers(priceSeries)
  volumeSeries = chart.addSeries(HistogramSeries, { priceFormat: { type: 'volume' }, lastValueVisible: false, priceLineVisible: false }, 1)
  chart.panes()[0].setStretchFactor(3)
  chart.panes()[1].setStretchFactor(1)
  function inspect(event, { time }) {
    const row = byTime.get(time)
    if (row) emit(event, row.timestamp)
  }
  chart.subscribeCrosshairMove((point) => inspect('hover', point))
  chart.subscribeClick((point) => inspect('select', point))
  load(props.rows)
  showIndicators()
  showMarkers()
})
watch(() => props.rows, load)
watch(() => props.lookback, resetView)
watch(() => props.selected, showSelection)
watch(() => props.indicators, showIndicators)
watch([() => props.indicators, () => props.showSmaMarkers, () => props.labels], showMarkers)
onBeforeUnmount(() => chart?.remove())
defineExpose({ resetView, visibleRange, screenshot })
</script>

<template>
  <div ref="host" class="chart-canvas" :style="{ '--oscillator-height': oscillatorTypes.size * 100 + 'px' }"
       @wheel.passive="stopFollowingPreset" @pointermove="onPointerMove" @touchmove.passive="stopFollowingPreset"
       role="img" aria-label="Candlesticks with volume and active indicators. Use the candle inspector for exact values."></div>
</template>
<style scoped>
.chart-canvas { width: 100%; height: calc(440px + var(--oscillator-height)); }
@media (max-width: 650px) { .chart-canvas { height: calc(360px + var(--oscillator-height)); } }
</style>
