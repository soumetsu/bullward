<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { CandlestickSeries, HistogramSeries, LineSeries, LineStyle, TickMarkType, createChart, createSeriesMarkers } from 'lightweight-charts'
import { DOWN_COLOR, UP_COLOR, candleIndex, indicatorColor, recentLogicalRange, toChartData, utcTime } from '../chartData'
import { filterLayers, readLayers } from '../chartOverlays'
import { floorIndex, typicalStep } from '../chart/scale.js'

const props = defineProps({
  rows: { type: Array, required: true },
  selected: { type: String, default: '' },
  indicators: { type: Object, required: true },
  labels: { type: Array, default: () => [] },
  showSmaMarkers: { type: Boolean, default: true },
  flatColor: { type: String, default: '' },
  showPriceLine: { type: Boolean, default: true },
  lookback: { type: Number, default: null },
  conflate: Boolean,
  hasOlder: Boolean,
  overlays: { type: Object, default: null },
})
const emit = defineEmits(['select', 'hover', 'older'])
const host = ref(null)
let chart, priceSeries, volumeSeries
let markers
let priceLines = []
const LINE_STYLES = { solid: LineStyle.Solid, dashed: LineStyle.Dashed, dotted: LineStyle.Dotted }
const lines = new Map()
const linePoints = new Map()
const oscillatorTypes = computed(() => new Set(props.indicators.series
  .map(item => item.type).filter(type => type === 'macd' || type === 'rsi')))
let byTime = new Map()
let times = []
let followingPreset = true
let hoverFrame, olderFrame, hovered, lastHover
let hoverBlockedUntil = 0
let loadingSeries = false
function showSelection(timestamp) {
  const row = byTime.get(Date.parse(timestamp) / 1000)
  if (!row || !chart) return
  const scale = chart.timeScale()
  const visible = scale.getVisibleRange()
  if (visible && (row.time < visible.from || row.time > visible.to)) {
    const view = scale.getVisibleLogicalRange()
    const index = times.indexOf(row.time)
    const span = view.to - view.from
    stopFollowingPreset()
    scale.setVisibleLogicalRange({ from: index - span / 2, to: index + span / 2 })
  }
  chart.setCrosshairPosition(row.close, row.time, priceSeries)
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
function navigateChart() {
  stopFollowingPreset()
  hoverBlockedUntil = performance.now() + 120
}
function onPointerMove(event) {
  if ((event.buttons & 1) && (event.movementX || event.movementY)) navigateChart()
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
      linePoints.delete(id)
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
    const first = renderedRows[0]?.timestamp
    const last = renderedRows.at(-1)?.timestamp
    const end = last ? candleIndex(item.points, last) : 0
    const afterLast = end + Number(item.points[end]?.timestamp === last)
    const points = first ? item.points.slice(candleIndex(item.points, first), afterLast) : []
    const previous = linePoints.get(item.id)
    const pointData = ({ timestamp, value }) => ({
      time: Date.parse(timestamp) / 1000, ...(value === null ? {} : { value }),
    })
    const line = lines.get(item.id)
    if (previous && points.length >= previous.length && previous.every((point, index) =>
      point.timestamp === points[index].timestamp && point.value === points[index].value)) {
      for (let index = previous.length; index < points.length; index++) line.update(pointData(points[index]))
    } else {
      line.setData(points.map(pointData))
    }
    linePoints.set(item.id, points)
  }
}
function showMarkers() {
  if (!chart) return
  const first = renderedRows[0]?.timestamp
  const crossovers = props.showSmaMarkers && first ? props.indicators.crossovers.slice(candleIndex(props.indicators.crossovers, first)) : []
  // Fills from the trading overlays sit on the candle that contains them (read-only here; Bullward's chart can trade).
  const fills = filterLayers(props.overlays, readLayers(globalThis.localStorage)).markers.flatMap((marker) => {
    const index = floorIndex(times, marker.time)
    // Only on the candle that contains it (an after-hours fill on a regular-hours chart has none).
    if (index < 0 || marker.time >= times[index] + typicalStep(times)) return []
    return [{ time: times[index], position: marker.position === 'below' ? 'belowBar' : 'aboveBar',
      shape: marker.shape === 'arrowUp' || marker.shape === 'arrowDown' ? marker.shape : 'circle', color: marker.color, text: marker.text }]
  })
  markers.setMarkers([...fills, ...crossovers.filter(({ timestamp }) => byTime.has(Date.parse(timestamp) / 1000)).map(({ timestamp, direction }) => ({
    time: Date.parse(timestamp) / 1000,
    position: direction === 'up' ? 'belowBar' : 'aboveBar',
    shape: direction === 'up' ? 'arrowUp' : 'arrowDown',
    color: direction === 'up' ? UP_COLOR : DOWN_COLOR,
    text: direction === 'up' ? 'SMA up' : 'SMA down',
  })), ...props.labels.filter((label) => byTime.has(Date.parse(label.timestamp) / 1000)).map((label) => ({
    time: Date.parse(label.timestamp) / 1000, position: 'aboveBar', shape: 'circle', color: '#182b42', text: label.text,
  }))].sort((a, b) => a.time - b.time))
}
function showOverlays() {
  if (!priceSeries) return
  for (const line of priceLines) priceSeries.removePriceLine(line)
  priceLines = filterLayers(props.overlays, readLayers(globalThis.localStorage)).lines.filter(line => Number.isFinite(line.price)).map(line =>
    priceSeries.createPriceLine({ price: line.price, color: line.color, lineWidth: 1, lineStyle: LINE_STYLES[line.style] ?? LineStyle.Solid,
      axisLabelVisible: true, title: String(line.title ?? '').slice(0, 28) }))
}
let renderedRows = []
function load(newRows, oldRows) {
  if (!chart) return
  const oldFirst = times[0]
  const oldCount = times.length
  const oldLast = times.at(-1)
  const oldView = !followingPreset && chart.timeScale().getVisibleLogicalRange()
  const tail = oldRows ? oldRows.length - 1 : -1
  const canUpdate = tail >= 0 && newRows.length >= oldRows.length &&
    newRows[tail].timestamp === oldRows[tail].timestamp &&
    oldRows.every((row, index) => index === tail || row === newRows[index])
  const { candles, prices, volumes } = toChartData(canUpdate ? newRows.slice(tail) : newRows)
  if (props.flatColor) {
    for (const price of prices) {
      if (price.open === price.close) price.color = props.flatColor
    }
  }
  renderedRows = newRows
  loadingSeries = true
  try {
    if (canUpdate) {
      for (let index = 0; index < prices.length; index++) {
        const { time } = prices[index]
        times[tail + index] = time
        byTime.set(time, candles[index])
        priceSeries.update(prices[index])
        volumeSeries.update(volumes[index])
      }
    } else {
      times = prices.map(({ time }) => time)
      byTime = new Map(candles.map(row => [row.time, row]))
      priceSeries.setData(prices)
      volumeSeries.setData(volumes)
      if (oldFirst !== times[0] || oldCount !== times.length) {
        showIndicators()
        showMarkers()
      }
    }
    if (!oldCount || (followingPreset && (times.length !== oldCount ||
        times[0] !== oldFirst || times.at(-1) !== oldLast))) {
      resetView()
    } else if (oldView && !canUpdate && oldFirst !== times[0]) {
      const shift = times.indexOf(oldFirst)
      if (shift > 0) chart.timeScale().setVisibleLogicalRange({
        from: oldView.from + shift, to: oldView.to + shift,
      })
    }
  } finally {
    loadingSeries = false
  }
}
function applyTheme() {
  const dark = document.documentElement.dataset.theme === 'dark'
  const grid = { color: dark ? '#1c1c1c' : '#eef2ef' }
  const border = dark ? '#262626' : '#e3e9e5'
  chart.applyOptions({
    layout: {
      background: { type: 'solid', color: dark ? '#000000' : '#ffffff' },
      textColor: dark ? '#b8b8b8' : '#66736e',
      panes: { separatorColor: border, separatorHoverColor: dark ? '#404040' : '#c7d9d0' },
    },
    grid: { vertLines: grid, horzLines: grid },
    rightPriceScale: { borderColor: border },
    timeScale: { borderColor: border },
  })
}
const themeObserver = new MutationObserver(applyTheme)
onMounted(() => {
  chart = createChart(host.value, {
    autoSize: true,
    layout: { background: { type: 'solid', color: '#ffffff' }, textColor: '#66736e', fontFamily: 'Segoe UI, sans-serif', fontSize: 12, attributionLogo: true,
      panes: { separatorColor: '#e3e9e5', separatorHoverColor: '#c7d9d0' } },
    grid: { vertLines: { color: '#f0f3f1' }, horzLines: { color: '#eef2ef' } },
    rightPriceScale: { borderColor: '#e3e9e5' },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: '#e3e9e5', enableConflation: props.conflate,
      ...(props.conflate ? { minBarSpacing: 0.05 } : {}),
      tickMarkFormatter: (time, type) => type === TickMarkType.Time ? utcTime(time * 1000) : null },
    localization: { locale: 'en-US', timeFormatter: (time) => new Date(time * 1000).toISOString().replace('T', ' ').replace('.000Z', ' UTC') },
  })
  applyTheme()
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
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
  chart.subscribeCrosshairMove(({ time }) => {
    if (loadingSeries || props.selected || performance.now() < hoverBlockedUntil) return
    hovered = byTime.get(time)?.timestamp
    if (hoverFrame !== undefined) return
    hoverFrame = requestAnimationFrame(() => {
      hoverFrame = undefined
      if (!props.selected && hovered && hovered !== lastHover && performance.now() >= hoverBlockedUntil) {
        lastHover = hovered
        emit('hover', hovered)
      }
    })
  })
  chart.subscribeClick((point) => inspect('select', point))
  chart.timeScale().subscribeVisibleLogicalRangeChange(range => {
    if (followingPreset || loadingSeries || !props.hasOlder || !range || range.from > 50 || olderFrame !== undefined) return
    olderFrame = requestAnimationFrame(() => {
      olderFrame = undefined
      if (!followingPreset && props.hasOlder && chart.timeScale().getVisibleLogicalRange()?.from <= 50) emit('older')
    })
  })
  load(props.rows)
  showOverlays()
  showSelection(props.selected)
})
watch(() => props.overlays, () => { showOverlays(); showMarkers() })
watch(() => props.rows, load)
watch(() => props.lookback, resetView)
watch(() => props.selected, showSelection)
watch(() => props.indicators, showIndicators)
watch([() => props.indicators, () => props.showSmaMarkers, () => props.labels], showMarkers)
onBeforeUnmount(() => {
  cancelAnimationFrame(hoverFrame)
  cancelAnimationFrame(olderFrame)
  themeObserver.disconnect()
  chart?.remove()
})
defineExpose({ resetView, visibleRange, screenshot })
</script>

<template>
  <div ref="host" class="chart-canvas" :style="{ '--oscillator-height': oscillatorTypes.size * 100 + 'px' }"
       @wheel.passive="navigateChart" @pointermove.capture="onPointerMove" @touchmove.passive="navigateChart"
       role="img" aria-label="Candlesticks with volume and active indicators. Use the candle inspector for exact values."></div>
</template>
<style scoped>
.chart-canvas { width: 100%; height: calc(440px + var(--oscillator-height)); }
@media (max-width: 650px) { .chart-canvas { height: calc(360px + var(--oscillator-height)); } }
</style>
