<script setup>
// Bullward's own chart. Same props, events and methods as CandleChart.vue (TradingView), plus trading overlays,
// drawing tools, a layers menu and a right-click menu. The canvas engine lives outside Vue reactivity.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { BullChart as Engine } from '../chart/engine.js'
import { DRAWING_TOOLS, loadDrawings, saveDrawings } from '../chart/drawings.js'
import { floorIndex, formatPrice } from '../chart/scale.js'
import { DOWN_COLOR, UP_COLOR, indicatorColor, recentLogicalRange, toChartData } from '../chartData'
import { OVERLAY_LAYERS, contextOrders, filterLayers, readLayers, saveLayers } from '../chartOverlays'

const props = defineProps({
  rows: { type: Array, default: () => [] },
  selected: { type: String, default: '' },
  indicators: { type: Object, default: () => ({ series: [], crossovers: [] }) },
  labels: { type: Array, default: () => [] },
  showSmaMarkers: { type: Boolean, default: true },
  flatColor: { type: String, default: '' },
  showPriceLine: { type: Boolean, default: true },
  lookback: { type: Number, default: null },
  conflate: Boolean,
  hasOlder: Boolean,
  overlays: { type: Object, default: null },
  trading: Boolean,
  drawingKey: { type: String, default: '' },
  tools: { type: Boolean, default: true },
  height: { type: String, default: '' },
  watermark: { type: String, default: '' },
  lines: { type: Array, default: null },
  priceFormat: { type: Function, default: null },
  markers: { type: Array, default: () => [] },
  wheel: { type: Boolean, default: true },
  label: { type: String, default: 'Candlesticks with volume and active indicators. Use the candle inspector for exact values.' },
})
const emit = defineEmits(['select', 'hover', 'older', 'order-intent', 'order-move', 'line-action', 'crosshair'])
const host = ref(null)
const tool = ref('cursor')
const layers = ref(readLayers(globalThis.localStorage))
const savedOptions = (() => { try { return JSON.parse(localStorage.getItem('bullward-chart-options') || '{}') } catch { return {} } })()
const magnet = ref(savedOptions.magnet === true)
const log = ref(savedOptions.log === true)
const autoScale = ref(true)
const drawingCount = ref(0)
const menu = ref(null)
const lineMode = computed(() => Array.isArray(props.lines))
const oscillators = computed(() => new Set(props.indicators.series.map(item => item.type).filter(type => type === 'macd' || type === 'rsi')).size)
const canvasStyle = computed(() => ({ '--oscillator-height': oscillators.value * 100 + 'px', ...(props.height ? { height: props.height } : {}) }))
const hint = computed(() => tool.value === 'hline' ? 'Click a price · Esc cancels'
  : DRAWING_TOOLS[tool.value] ? 'Click two points (or drag) · Esc cancels' : '')

let engine = null
let candles = []
const candleCount = ref(0)   // shown as data-candles, so checks can see what was drawn
let times = []
let followingPreset = true
let hoverFrame, olderFrame, hovered, lastHover
let hoverBlockedUntil = 0
const secondsCache = new Map()
function toSeconds(timestamp) {
  let value = secondsCache.get(timestamp)
  if (value === undefined) {
    value = Date.parse(timestamp) / 1000
    if (secondsCache.size > 200000) secondsCache.clear()
    secondsCache.set(timestamp, value)
  }
  return value
}

function resetView() {
  followingPreset = true
  if (!engine) return
  engine.setAutoScale('main', true)
  autoScale.value = true
  if (!engine.count) return
  if (props.lookback === null || lineMode.value) engine.fitContent()
  else engine.setView(recentLogicalRange(times, props.lookback))
}
function visibleRange() { return engine?.visibleTimeRange() ?? null }
function screenshot() { return engine.screenshot() }
function clearGhost() { engine?.clearGhost() }
function cancelInteraction() { closeMenu(); engine?.cancelGesture() }

function load() {
  if (!engine || lineMode.value) return
  const oldFirst = times[0], oldCount = times.length, oldLast = times.at(-1)
  const oldView = !followingPreset && engine.getView()
  candles = props.rows.length ? toChartData(props.rows).candles : []
  candleCount.value = candles.length
  times = candles.map(row => row.time)
  engine.setCandles(candles)
  if (!oldCount || (followingPreset && (times.length !== oldCount || times[0] !== oldFirst || times.at(-1) !== oldLast))) {
    resetView()
  } else if (oldView && oldFirst !== times[0]) {
    const shift = times.indexOf(oldFirst)
    if (shift > 0) engine.setView({ from: oldView.from + shift, to: oldView.to + shift })
  }
  // Indexes move when older candles are prepended; find the selected candle again by its time.
  if (oldCount && oldFirst !== times[0]) showSelection(props.selected)
}

function loadLines(next, previous) {
  if (!engine || !lineMode.value) return
  const before = engine.count
  engine.setCandles([])
  engine.setSeries(props.lines)
  times = Array.from(engine.times)
  if (!before || followingPreset || (previous && previous.map(l => l.id).join() !== next.map(l => l.id).join())) resetView()
}

function pushSeries() {
  if (!engine || lineMode.value) return
  engine.setSeries(props.indicators.series.filter(item => item.type !== 'range').map(item => ({
    id: item.id, name: item.name,
    pane: item.type === 'rsi' || item.type === 'macd' ? item.type : 'main',
    kind: item.component === 'Histogram' ? 'histogram' : 'line',
    color: indicatorColor(item), width: item.type === 'rsi' || item.type === 'macd' ? 1.5 : 2,
    points: item.points.map(point => ({ time: toSeconds(point.timestamp), value: point.value })),
  })))
}

function pushMarkers() {
  if (!engine) return
  const crossovers = props.showSmaMarkers && !lineMode.value ? props.indicators.crossovers.map(({ timestamp, direction }) => ({
    time: toSeconds(timestamp), position: direction === 'up' ? 'below' : 'above',
    shape: direction === 'up' ? 'arrowUp' : 'arrowDown', color: direction === 'up' ? UP_COLOR : DOWN_COLOR,
    text: direction === 'up' ? 'SMA up' : 'SMA down',
  })) : []
  const labels = props.labels.map(label => ({ time: toSeconds(label.timestamp), position: 'above', shape: 'circle', color: '#2f7de1', text: label.text, tooltip: label.text }))
  engine.setMarkers([...crossovers, ...labels, ...props.markers])
}

function pushOverlays() { engine?.setOverlays(filterLayers(props.overlays, layers.value)) }

function showSelection(timestamp) {
  if (!engine) return
  if (!timestamp) { engine.setSelection(-1); return }
  const time = toSeconds(timestamp)
  const index = floorIndex(times, time)
  engine.setSelection(index >= 0 && times[index] === time ? index : -1)
}

function loadDrawingsFor(key) {
  if (!engine) return
  const list = loadDrawings(globalThis.localStorage, key)
  engine.setDrawings(list)
  drawingCount.value = list.length
}

function chooseTool(name) {
  tool.value = name
  engine?.setTool(name)
  engine?.top.focus({ preventScroll: true })
}
function clearDrawings() {
  if (!engine || !window.confirm('Remove all drawings on this chart?')) return
  engine.setDrawings([])
  saveDrawings(globalThis.localStorage, props.drawingKey, [])
  drawingCount.value = 0
}
function saveOptions() {
  try { localStorage.setItem('bullward-chart-options', JSON.stringify({ magnet: magnet.value, log: log.value })) } catch { /* private mode */ }
}
function toggle(name) {
  if (name === 'magnet') magnet.value = !magnet.value
  if (name === 'log') log.value = !log.value
  engine?.setOptions({ magnet: magnet.value, log: log.value })
  saveOptions()
}
function zoom(factor) { engine?.zoom(factor) }
function autoFit() {
  engine?.setAutoScale('main', true)
  autoScale.value = true
}
function setLayer(id, on) {
  layers.value = { ...layers.value, [id]: on }
  saveLayers(globalThis.localStorage, layers.value)
  if (id === 'sessions') engine?.setOptions({ sessions: on })
  pushOverlays()
}

function closeMenu() {
  menu.value = null
  document.removeEventListener('pointerdown', outsideMenu, true)
  window.removeEventListener('scroll', closeMenu, true)
}
function outsideMenu(event) { if (!event.target.closest?.('.bull-menu')) closeMenu() }
function openMenu(event) {
  const items = []
  const price = formatPrice(event.price)
  if (props.trading && !lineMode.value) {
    for (const order of contextOrders(event.price, event.last)) {
      items.push({ id: order.side + order.orderType, tone: order.side, label: `${order.side === 'buy' ? 'Buy' : 'Sell'} ${order.orderType} @ ${formatPrice(order.price)}…`,
        run: () => emit('order-intent', order) })
    }
  }
  if (event.hit?.type === 'drawing') {
    items.push({ id: 'delete', label: 'Delete drawing', run: () => { engine.selectedDrawing = event.hit.drawing.id; engine.removeSelectedDrawing() } })
  }
  if (!lineMode.value && props.tools) {
    items.push({ id: 'hline', label: `Horizontal line @ ${price}`, run: () => engine.addDrawing({ type: 'hline', points: [{ time: event.time ?? 0, price: event.price }] }) })
  }
  items.push({ id: 'copy', label: `Copy price ${price}`, run: () => navigator.clipboard?.writeText(price.replace(/,/g, '')).catch(() => {}) })
  items.push({ id: 'reset', label: 'Reset view', run: resetView })
  const width = 230, height = items.length * 28 + 8
  menu.value = {
    items,
    left: Math.min(event.clientX, innerWidth - width - 8),
    top: Math.min(event.clientY, innerHeight - height - 8),
  }
  document.addEventListener('pointerdown', outsideMenu, true)
  window.addEventListener('scroll', closeMenu, true)
}
function pick(item) {
  closeMenu()
  item.run()
}

onMounted(() => {
  engine = new Engine(host.value, {
    conflate: props.conflate, showPriceLine: props.showPriceLine, flatColor: props.flatColor, upColor: UP_COLOR, downColor: DOWN_COLOR,
    log: log.value, magnet: magnet.value, sessions: layers.value.sessions && !lineMode.value, watermark: props.watermark, priceFormat: props.priceFormat, wheelZoom: props.wheel,
  })
  engine.on('navigate', () => {
    followingPreset = false
    hoverBlockedUntil = performance.now() + 120
    autoScale.value = engine.isAutoScale('main')
  })
  engine.on('range', view => {
    if (followingPreset || !props.hasOlder || view.from > 50 || olderFrame !== undefined) return
    olderFrame = requestAnimationFrame(() => {
      olderFrame = undefined
      if (!followingPreset && props.hasOlder && engine?.getView().from <= 50) emit('older')
    })
  })
  engine.on('crosshair', info => {
    emit('crosshair', info ? info.time : null)
    if (!info || props.selected || lineMode.value || performance.now() < hoverBlockedUntil) return
    hovered = candles[info.index]?.timestamp
    if (hoverFrame !== undefined) return
    hoverFrame = requestAnimationFrame(() => {
      hoverFrame = undefined
      if (!props.selected && hovered && hovered !== lastHover && performance.now() >= hoverBlockedUntil) {
        lastHover = hovered
        emit('hover', hovered)
      }
    })
  })
  engine.on('click', ({ index }) => { if (!lineMode.value && candles[index]) emit('select', candles[index].timestamp) })
  engine.on('reset', resetView)
  engine.on('tool', name => { tool.value = name })
  engine.on('drawings', list => {
    drawingCount.value = list.length
    saveDrawings(globalThis.localStorage, props.drawingKey, list)
  })
  engine.on('context', openMenu)
  engine.on('escape', closeMenu)
  engine.on('line-move', event => emit('order-move', event))
  engine.on('line-action', event => emit('line-action', event))
  pushSeries()
  if (lineMode.value) loadLines(props.lines)
  else load()
  pushMarkers()
  pushOverlays()
  loadDrawingsFor(props.drawingKey)
  showSelection(props.selected)
})
watch(() => props.rows, load)
watch(() => props.lines, loadLines)
watch(() => props.lookback, resetView)
watch(() => props.selected, showSelection)
watch(() => props.indicators, pushSeries)
watch([() => props.indicators, () => props.showSmaMarkers, () => props.labels, () => props.markers], pushMarkers)
watch(() => props.overlays, pushOverlays)
watch(() => props.drawingKey, loadDrawingsFor)
watch(() => [props.flatColor, props.showPriceLine, props.watermark, props.conflate],
  ([flatColor, showPriceLine, watermark, conflate]) => engine?.setOptions({ flatColor, showPriceLine, watermark, conflate }))
onBeforeUnmount(() => {
  cancelAnimationFrame(hoverFrame)
  cancelAnimationFrame(olderFrame)
  closeMenu()
  engine?.destroy()
  engine = null
})
defineExpose({ resetView, visibleRange, screenshot, clearGhost, closeMenu, cancelInteraction })
</script>

<template>
  <div class="bull-chart" :class="{ 'bull-compact': !tools }">
    <div class="bull-toolbar" role="toolbar" aria-label="Chart tools">
      <template v-if="tools && !lineMode">
        <button type="button" :aria-pressed="tool === 'cursor'" title="Pointer: drag to pan, wheel to zoom, click a candle to inspect it (Esc)"
                @click="chooseTool('cursor')">Pointer</button>
        <button v-for="(spec, id) in DRAWING_TOOLS" :key="id" type="button" :aria-pressed="tool === id" :title="spec.title"
                :data-testid="'chart-tool-' + id" @click="chooseTool(id)">{{ spec.label }}</button>
        <button type="button" :disabled="!drawingCount" title="Remove all drawings on this ticker" @click="clearDrawings">Clear</button>
        <span class="bull-sep" aria-hidden="true"></span>
        <button type="button" :aria-pressed="magnet" title="Snap the crosshair and drawings to open, high, low and close" @click="toggle('magnet')">Magnet</button>
        <button type="button" :aria-pressed="log" title="Logarithmic price scale" @click="toggle('log')">Log</button>
      </template>
      <button type="button" :aria-pressed="autoScale" title="Fit prices to the visible bars (or double-click the price axis)" @click="autoFit">Auto</button>
      <span class="bull-sep" aria-hidden="true"></span>
      <button type="button" aria-label="Zoom out" title="Zoom out (−)" @click="zoom(1.25)">−</button>
      <button type="button" aria-label="Zoom in" title="Zoom in (+)" @click="zoom(0.8)">+</button>
      <button type="button" title="Reset the view (Home, or double-click the time axis)" @click="resetView">Fit</button>
      <details v-if="!lineMode" class="bull-layers">
        <summary title="Choose what the chart shows">Layers</summary>
        <div class="bull-layer-list" role="group" aria-label="Chart layers">
          <label v-for="(spec, id) in OVERLAY_LAYERS" :key="id" :title="spec.title">
            <input type="checkbox" :checked="layers[id]" @change="setLayer(id, $event.target.checked)"> {{ spec.label }}
          </label>
        </div>
      </details>
      <span v-if="hint" class="bull-hint" role="status">{{ hint }}</span>
      <slot name="toolbar"></slot>
    </div>
    <div ref="host" class="bull-canvas" :data-candles="candleCount" :class="{ 'chart-canvas': !lineMode }" :style="canvasStyle" role="img" :aria-label="label" data-testid="bull-chart"></div>
    <ul v-if="menu" class="bull-menu" role="menu" aria-label="Chart actions" :style="{ left: menu.left + 'px', top: menu.top + 'px' }"
        @keydown.escape="closeMenu">
      <li v-for="item in menu.items" :key="item.id" role="none">
        <button type="button" role="menuitem" :class="item.tone" @click="pick(item)">{{ item.label }}</button>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.bull-chart { position: relative; width: 100%; }
.bull-canvas { position: relative; width: 100%; height: calc(440px + var(--oscillator-height)); overflow: hidden; }
@media (max-width: 650px) { .bull-canvas { height: calc(360px + var(--oscillator-height)); } }
.bull-compact .bull-canvas { height: calc(300px + var(--oscillator-height)); }
.bull-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 2px; padding: 3px 4px; border-bottom: 1px solid var(--term-border, #d5dce2);
  background: var(--term-surface, #fff); font-size: 11px; }
.bull-toolbar button, .bull-layers summary { padding: 2px 7px; min-height: 22px; border: 1px solid transparent; border-radius: var(--term-radius, 3px);
  background: transparent; color: var(--term-text-muted, #52606d); font-size: 11px; font-weight: 600; line-height: 16px; cursor: pointer; }
.bull-toolbar button:hover:not(:disabled), .bull-layers summary:hover { background: var(--term-hover, #edf1f5); border-color: var(--term-border, #d5dce2); }
.bull-toolbar button[aria-pressed='true'] { background: var(--term-accent-soft, #eff6ff); border-color: var(--term-accent, #1d4ed8); color: var(--term-accent, #1d4ed8); }
.bull-toolbar button:disabled { opacity: 0.45; cursor: default; }
.bull-sep { width: 1px; height: 16px; margin: 0 4px; background: var(--term-border, #d5dce2); }
.bull-hint { margin-left: 6px; color: var(--term-text-dim, #6b7280); }
.bull-layers { position: relative; }
.bull-layers summary { display: inline-block; list-style: none; }
.bull-layers summary::-webkit-details-marker { display: none; }
.bull-layers[open] summary { border-color: var(--term-border, #d5dce2); }
.bull-layer-list { position: absolute; z-index: 30; top: calc(100% + 3px); left: 0; display: grid; gap: 2px; min-width: 150px; padding: 6px 8px;
  border: 1px solid var(--term-border-strong, #b4c0ca); border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.12); }
.bull-layer-list label { display: flex; align-items: center; gap: 6px; padding: 2px 0; color: var(--term-text, #111827); font-weight: 500; white-space: nowrap; }
.bull-menu { position: fixed; z-index: 1000; min-width: 210px; margin: 0; padding: 4px 0; list-style: none; border: 1px solid var(--term-border-strong, #b4c0ca);
  border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff); box-shadow: 0 6px 18px rgba(0, 0, 0, 0.18); font-size: 12px; }
.bull-menu button { display: block; width: 100%; padding: 5px 12px; border: 0; border-radius: 0; background: transparent; color: var(--term-text, #111827);
  text-align: left; font-weight: 500; font-variant-numeric: tabular-nums; }
.bull-menu button:hover, .bull-menu button:focus-visible { background: var(--term-hover, #edf1f5); }
.bull-menu button.buy { color: var(--term-buy, #15803d); font-weight: 600; }
.bull-menu button.sell { color: var(--term-sell, #c62828); font-weight: 600; }
</style>
