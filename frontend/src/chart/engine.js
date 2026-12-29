// Bullward's chart engine: a dependency-free Canvas 2D renderer that lives outside Vue reactivity.
// Two canvases: the base layer (grid, candles, indicators, overlays, drawings, axes) redraws only when data or the
// view changes; the top layer (crosshair, legend, drag previews, tooltips) redraws on every pointer move.
import {
  clampView, floorIndex, formatDuration, formatPrice, formatUtc, formatVolume, indexAt, layoutTags, linearTicks,
  logTicks, logicalToTime, padRange, panView, pickTicks, priceMapper, pricePrecision, tickLabel, timeToLogical, timeWeights,
  typicalStep, visibleIndices, xOf, zoomView,
} from './scale.js'
import { OVERNIGHT, sessionFlags } from './sessions.js'
import { DRAWING_COLORS, DRAWING_TOOLS, fibLevels, hitDrawing, measureText } from './drawings.js'

const FONT_FAMILY = '-apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif'
const FONT = '11px ' + FONT_FAMILY
const FONT_BOLD = '600 11px ' + FONT_FAMILY
const TIME_AXIS = 24
const DASH = { solid: [], dashed: [6, 4], dotted: [1.5, 3], sparse: [2, 6] }

export const THEMES = {
  light: {
    bg: '#ffffff', text: '#66736e', strong: '#1d2a25', grid: '#f0f3f1', gridStrong: '#dfe7e2', border: '#e3e9e5',
    crosshair: '#86948e', label: '#33403b', labelText: '#ffffff', pre: 'rgba(214, 138, 28, 0.06)',
    post: 'rgba(47, 125, 225, 0.06)', overnight: 'rgba(90, 100, 120, 0.08)', watermark: 'rgba(29, 42, 37, 0.06)',
    selection: '#2f7de1', panel: 'rgba(255, 255, 255, 0.92)', separator: '#e3e9e5',
  },
  dark: {
    bg: '#000000', text: '#b8b8b8', strong: '#ececec', grid: '#151515', gridStrong: '#262626', border: '#262626',
    crosshair: '#8c8c8c', label: '#3a3a3a', labelText: '#ffffff', pre: 'rgba(214, 138, 28, 0.08)',
    post: 'rgba(76, 143, 232, 0.08)', overnight: 'rgba(140, 150, 170, 0.07)', watermark: 'rgba(255, 255, 255, 0.05)',
    selection: '#4c8fe8', panel: 'rgba(0, 0, 0, 0.85)', separator: '#262626',
  },
}

const DEFAULTS = {
  conflate: false, showPriceLine: true, flatColor: '', volume: true, sessions: true, log: false, magnet: false,
  watermark: '', legend: true, priceFormat: null, wheelZoom: true, upColor: '#148574', downColor: '#c85b4f', mode: 'candles',
}

export class BullChart {
  constructor(host, options = {}) {
    this.host = host
    this.opts = { ...DEFAULTS, ...options }
    this.handlers = new Map()
    this.base = document.createElement('canvas')
    this.top = document.createElement('canvas')
    for (const canvas of [this.base, this.top]) {
      Object.assign(canvas.style, { position: 'absolute', left: '0', top: '0', width: '100%', height: '100%', display: 'block' })
      host.appendChild(canvas)
    }
    this.top.tabIndex = 0
    this.top.style.touchAction = 'pan-y'
    this.top.style.outline = 'none'
    this.top.setAttribute('aria-hidden', 'true')
    this.bctx = this.base.getContext('2d')
    this.tctx = this.top.getContext('2d')
    this.width = 0; this.height = 0; this.dpr = 1
    this.candles = null
    this.lineSeries = []
    this.times = new Float64Array(0)
    this.count = 0
    this.step = 60
    this.series = []
    this.markers = []
    this.overlays = { lines: [], zones: [], vlines: [], markers: [] }
    this.drawings = []
    this.selectedDrawing = null
    this.tool = 'cursor'
    this.pending = null
    this.measure = null
    this.view = { from: -0.5, to: 60 }
    this.scales = { main: { auto: true } }
    this.crosshair = null
    this.selection = -1
    this.drag = null
    this.ghost = null
    this.inertia = null
    this.hover = null
    this.hitBoxes = []
    this.markerBoxes = []
    this.axisWidth = 56
    this.geo = null
    this.frame = 0
    this.dirtyBase = true
    this.dirtyTop = true
    this.rebuild()
    this.readTheme()
    this.measureSize()
    this.resizeObserver = new ResizeObserver(() => { if (this.measureSize()) this.renderNow() })
    this.resizeObserver.observe(host)
    this.themeObserver = new MutationObserver(() => { this.readTheme(); this.invalidate() })
    this.themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    this.listen()
  }

  // --- events ------------------------------------------------------------------------------------
  on(name, handler) { this.handlers.set(name, [...(this.handlers.get(name) ?? []), handler]); return this }
  emit(name, payload) { for (const handler of this.handlers.get(name) ?? []) handler(payload) }

  destroy() {
    cancelAnimationFrame(this.frame)
    this.resizeObserver.disconnect()
    this.themeObserver.disconnect()
    this.unlisten?.()
    this.base.remove()
    this.top.remove()
    this.handlers.clear()
  }

  // --- data --------------------------------------------------------------------------------------
  /** Candles sorted by time, each { time (UTC seconds), open, high, low, close, volume }. */
  setCandles(candles) {
    const oldCount = this.count, oldFirst = this.times[0], wasAtEnd = this.view.to >= oldCount - 1.5
    this.candles = candles
    this.rebuild()
    if (oldCount && this.count > oldCount && this.times[0] === oldFirst && wasAtEnd && !this.drag) {
      const added = this.count - oldCount
      this.view = { from: this.view.from + added, to: this.view.to + added }
    }
    this.invalidate()
  }

  /** Line or histogram series: { id, name, pane ('main' or an oscillator id), kind, color, width, style, points: [{ time, value }] }. */
  setSeries(series) {
    this.lineSeries = series ?? []
    this.rebuild()
    this.invalidate()
  }

  rebuild() {
    const candles = this.candles?.length ? this.candles : null
    let times
    if (candles) {
      times = new Float64Array(candles.length)
      for (let i = 0; i < candles.length; i++) times[i] = candles[i].time
    } else {
      const all = new Set()
      for (const s of this.lineSeries) for (const p of s.points) all.add(p.time)
      times = Float64Array.from([...all].sort((a, b) => a - b))
    }
    const n = times.length
    const at = new Map()
    for (let i = 0; i < n; i++) at.set(times[i], i)
    this.times = times
    this.count = n
    this.step = typicalStep(times)
    this.weights = timeWeights(times)
    this.sessions = this.opts.sessions ? sessionFlags(times, this.step) : null
    if (candles) {
      this.o = new Float64Array(n); this.h = new Float64Array(n); this.l = new Float64Array(n)
      this.c = new Float64Array(n); this.v = new Float64Array(n)
      let anyVolume = false
      for (let i = 0; i < n; i++) {
        const row = candles[i]
        this.o[i] = row.open; this.h[i] = row.high; this.l[i] = row.low; this.c[i] = row.close
        this.v[i] = Number.isFinite(row.volume) ? row.volume : NaN
        if (Number.isFinite(row.volume)) anyVolume = true
      }
      this.hasVolume = anyVolume
    } else {
      this.o = this.h = this.l = this.c = this.v = null
      this.hasVolume = false
    }
    this.series = this.lineSeries.map(s => {
      const values = new Float64Array(n).fill(NaN)
      for (const p of s.points) {
        const i = at.get(p.time)
        if (i !== undefined && p.value !== null && p.value !== undefined && Number.isFinite(p.value)) values[i] = p.value
      }
      return { ...s, pane: s.pane || 'main', kind: s.kind || 'line', values }
    })
    const panes = [{ id: 'main', kind: 'main' }]
    if (candles && this.opts.volume && this.hasVolume) panes.push({ id: 'volume', kind: 'volume' })
    for (const s of this.series) {
      if (s.pane !== 'main' && !panes.some(p => p.id === s.pane)) {
        panes.push({ id: s.pane, kind: 'osc', fixed: s.pane === 'rsi' ? [0, 100] : null, guides: s.pane === 'rsi' ? [30, 70] : [], zero: s.pane !== 'rsi' })
      }
    }
    this.panes = panes
    if (this.selection >= n) this.selection = -1
  }

  /** Markers: { time, position ('above' | 'below' | 'at'), shape, color, text, price, tooltip }. */
  setMarkers(markers) { this.markers = markers ?? []; this.invalidate() }

  /** Trading overlays: horizontal lines, price zones, vertical time lines and extra markers. */
  setOverlays(overlays) {
    this.overlays = { lines: [], zones: [], vlines: [], markers: [], ...(overlays ?? {}) }
    // A move preview stays while its order is unchanged (the confirmation is open); it goes once the order moved or left.
    if (this.ghost && !this.overlays.lines.some(line => line.id === this.ghost.line.id && line.price === this.ghost.line.price)) this.ghost = null
    this.invalidate()
  }

  setDrawings(list) { this.drawings = list ?? []; this.selectedDrawing = null; this.invalidate() }
  getDrawings() { return this.drawings.map(d => ({ ...d, points: d.points.map(p => ({ ...p })) })) }

  setOptions(partial) {
    const resession = 'sessions' in partial && partial.sessions !== this.opts.sessions
    Object.assign(this.opts, partial)
    if (resession) this.sessions = this.opts.sessions ? sessionFlags(this.times, this.step) : null
    this.invalidate()
  }

  setTool(tool) {
    this.tool = DRAWING_TOOLS[tool] ? tool : 'cursor'
    this.pending = null
    if (this.tool !== 'measure') this.measure = null
    this.top.style.cursor = this.tool === 'cursor' ? '' : 'crosshair'
    this.invalidate(false)
  }

  clearGhost() { this.ghost = null; this.invalidate(false) }

  /** Drop any gesture in progress (a held line, drawing or pan) so its release does nothing: the chart's portfolio or
   * ticker changed under the pointer. */
  cancelGesture() {
    this.drag = null
    this.down = null
    this.ghost = null
    this.stopInertia?.()
    this.invalidate(false)
  }

  // --- view --------------------------------------------------------------------------------------
  limits() {
    const width = this.plotWidth()
    return { minBars: Math.max(3, width / 80), maxBars: Math.max(50, width / (this.opts.conflate ? 0.05 : 0.5)) }
  }

  plotWidth() { return Math.max(10, this.width - this.axisWidth) }
  getView() { return { ...this.view } }

  setView(view) {
    this.stopInertia()
    this.view = clampView(view, this.count, this.limits())
    this.emit('range', this.getView())
    this.invalidate()
  }

  fitContent() {
    // Right-anchored: when there are more bars than the plot can show, keep the newest ones in view.
    const to = Math.max(this.count - 0.5, 1) + 2
    this.setView({ from: Math.max(-0.5, to - this.limits().maxBars), to })
  }

  setAutoScale(pane = 'main', auto = true) {
    this.scales[pane] = { ...(this.scales[pane] ?? {}), auto }
    this.invalidate()
  }

  isAutoScale(pane = 'main') { return this.scales[pane]?.auto !== false }

  setSelection(index) {
    this.selection = Number.isInteger(index) && index >= 0 && index < this.count ? index : -1
    if (this.selection >= 0 && (this.selection < this.view.from || this.selection > this.view.to)) {
      const span = this.view.to - this.view.from
      this.setView({ from: this.selection - span / 2, to: this.selection + span / 2 })
      this.emit('navigate')
    }
    this.invalidate(false)
  }

  /** Times (UTC seconds) of the first and last visible bars, like lightweight-charts' getVisibleRange. */
  visibleTimeRange() {
    if (!this.count) return null
    const { first, last } = visibleIndices(this.view, this.count)
    if (first > last) return null
    return { from: this.times[first], to: this.times[last] }
  }

  zoom(factor) {
    this.stopInertia()
    const anchor = Math.min(this.view.to, this.count - 0.5)
    this.view = zoomView(this.view, factor, anchor, this.count, this.limits())
    this.emit('navigate')
    this.emit('range', this.getView())
    this.invalidate()
  }

  // --- rendering ---------------------------------------------------------------------------------
  readTheme() { this.theme = document.documentElement.dataset.theme === 'dark' ? THEMES.dark : THEMES.light }

  measureSize() {
    const rect = this.host.getBoundingClientRect()
    const width = Math.max(0, Math.floor(rect.width)), height = Math.max(0, Math.floor(rect.height))
    const dpr = window.devicePixelRatio || 1
    if (width === this.width && height === this.height && dpr === this.dpr) return false
    this.width = width; this.height = height; this.dpr = dpr
    for (const canvas of [this.base, this.top]) {
      canvas.width = Math.max(1, Math.round(width * dpr))
      canvas.height = Math.max(1, Math.round(height * dpr))
    }
    return true
  }

  invalidate(base = true) {
    if (base) this.dirtyBase = true
    this.dirtyTop = true
    if (!this.frame) this.frame = requestAnimationFrame(() => this.draw())
  }

  draw() {
    this.frame = 0
    if (this.inertia) this.stepInertia()
    if (this.dirtyBase) { this.dirtyBase = false; this.renderBase() }
    if (this.dirtyTop) { this.dirtyTop = false; this.renderTop() }
    if (this.inertia) this.invalidate()
  }

  renderNow() {
    this.measureSize()
    cancelAnimationFrame(this.frame)
    this.frame = 0
    this.dirtyBase = this.dirtyTop = false
    this.renderBase()
    this.renderTop()
  }

  format(value, pane) {
    if (pane?.kind === 'volume') return formatVolume(value)
    if (this.opts.priceFormat) return this.opts.priceFormat(value)
    return formatPrice(value)
  }

  /** A price change, with the decimals of the price it changes (a 0.12 move on a $500 stock is 0.12, not 0.1200). */
  formatDelta(value, reference, pane) {
    if (this.opts.priceFormat || pane?.kind === 'volume') return this.format(value, pane)
    return formatPrice(value, pricePrecision(reference))
  }

  paneRange(pane, first, last) {
    const state = this.scales[pane.id]
    if (state && state.auto === false && Number.isFinite(state.min) && Number.isFinite(state.max)) return { min: state.min, max: state.max }
    let lo = Infinity, hi = -Infinity
    if (pane.kind === 'volume') {
      for (let i = first; i <= last; i++) if (this.v[i] > hi) hi = this.v[i]
      return { min: 0, max: Number.isFinite(hi) && hi > 0 ? hi * 1.15 : 1 }
    }
    if (pane.kind === 'main' && this.o) {
      for (let i = first; i <= last; i++) {
        if (this.l[i] < lo) lo = this.l[i]
        if (this.h[i] > hi) hi = this.h[i]
      }
    }
    for (const s of this.series) {
      if (s.pane !== pane.id) continue
      for (let i = first; i <= last; i++) {
        const value = s.values[i]
        if (value < lo) lo = value
        if (value > hi) hi = value
      }
    }
    if (pane.fixed) return padRange(pane.fixed[0], pane.fixed[1], { top: 0.08, bottom: 0.08 })
    if (pane.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0) }
    if (!Number.isFinite(lo) || !Number.isFinite(hi)) { lo = 0; hi = 1 }
    return padRange(lo, hi, { top: 0.1, bottom: pane.kind === 'main' ? 0.08 : 0.1, log: pane.kind === 'main' && this.opts.log })
  }

  /** Geometry shared by both layers for one frame: visible bars, pane rectangles and price mappers, time ticks. */
  prepare() {
    const ctx = this.bctx
    ctx.font = FONT
    const { first, last } = this.count ? visibleIndices(this.view, this.count) : { first: 0, last: -1 }
    const ranges = this.panes.map(pane => last >= first ? this.paneRange(pane, first, last) : { min: 0, max: 1 })
    let widest = 0
    this.panes.forEach((pane, index) => {
      for (const value of [ranges[index].min, ranges[index].max]) widest = Math.max(widest, ctx.measureText(this.format(value, pane)).width)
    })
    const wanted = Math.max(56, Math.ceil((widest + 18) / 4) * 4)
    if (wanted > this.axisWidth || wanted < this.axisWidth - 16) this.axisWidth = wanted
    const plotW = this.plotWidth()
    const available = Math.max(60, this.height - TIME_AXIS)
    const oscillators = this.panes.filter(p => p.kind === 'osc').length
    const oscH = oscillators ? Math.min(100, Math.floor(available * 0.24)) : 0
    const rest = available - oscH * oscillators
    const hasVolume = this.panes.some(p => p.kind === 'volume')
    const mainH = hasVolume ? Math.round(rest * 0.76) : rest
    let y = 0
    const panes = this.panes.map((pane, index) => {
      const height = pane.kind === 'main' ? mainH : pane.kind === 'volume' ? rest - mainH : oscH
      const top = y
      y += height
      const range = ranges[index]
      const inner = pane.kind === 'volume' ? { top: top + 4, height: height - 4 } : { top: top + 2, height: height - 4 }
      const map = priceMapper({ ...range, top: inner.top, height: Math.max(1, inner.height), log: pane.kind === 'main' && this.opts.log })
      return { ...pane, top, height, range, map }
    })
    if (!this.scales.main) this.scales.main = { auto: true }
    const barW = plotW / (this.view.to - this.view.from)
    const candidates = []
    if (last >= first) {
      const skipMinor = last - first > 3000
      for (let i = first; i <= last; i++) {
        const weight = this.weights[i]
        if (skipMinor && weight <= 20) continue
        candidates.push({ index: i, weight, x: xOf(i, this.view, plotW) })
      }
    }
    const ticks = pickTicks(candidates, 78)
    this.geo = { first, last, plotW, barW, panes, ticks, bottom: available }
    return this.geo
  }

  paneAt(y) { return this.geo?.panes.find(p => y >= p.top && y < p.top + p.height) ?? null }
  mainPane() { return this.geo?.panes[0] }
  x(index) { return xOf(index, this.view, this.geo.plotW) }
  timeX(time) { return this.x(timeToLogical(this.times, time, this.step)) }

  renderBase() {
    const ctx = this.bctx, t = this.theme, dpr = this.dpr
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.fillStyle = t.bg
    ctx.fillRect(0, 0, this.width, this.height)
    if (!this.width || !this.height) return
    const geo = this.prepare()
    const { panes, plotW, ticks } = geo
    this.hitBoxes = []
    this.markerBoxes = []
    const main = panes[0]
    if (this.opts.watermark) {
      ctx.save()
      ctx.font = `600 ${Math.max(18, Math.min(56, Math.round(plotW / 14)))}px ${FONT_FAMILY}`
      ctx.fillStyle = t.watermark
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'
      ctx.fillText(this.opts.watermark, plotW / 2, main.top + main.height / 2)
      ctx.restore()
    }
    for (const pane of panes) {
      ctx.save()
      ctx.beginPath()
      ctx.rect(0, pane.top, plotW, pane.height)
      ctx.clip()
      this.drawGrid(ctx, pane, ticks)
      if (pane.kind === 'main') {
        this.drawSessions(ctx, pane)
        this.drawZones(ctx, pane)
        this.drawVlines(ctx, pane)
        if (this.o) this.drawCandles(ctx, pane)
      }
      if (pane.kind === 'volume') this.drawVolume(ctx, pane)
      if (pane.guides?.length) this.drawGuides(ctx, pane)
      for (const s of this.series) if (s.pane === pane.id) this.drawSeries(ctx, pane, s)
      if (pane.kind === 'main') {
        if (this.opts.showPriceLine && this.o && this.count) this.drawLastLine(ctx, pane)
        this.drawDrawings(ctx, pane)
        this.drawMarkers(ctx, pane)
        this.drawOverlayLines(ctx, pane)
      }
      ctx.restore()
      ctx.fillStyle = t.separator
      if (pane !== panes.at(-1)) ctx.fillRect(0, pane.top + pane.height - 0.5, this.width, 1)
    }
    this.drawPriceAxes(ctx, panes)
    this.drawTimeAxis(ctx, ticks)
  }

  drawGrid(ctx, pane, ticks) {
    const t = this.theme, plotW = this.geo.plotW
    ctx.fillStyle = t.grid
    for (const value of this.priceTicks(pane)) ctx.fillRect(0, this.snap(pane.map.toY(value)), plotW, 1)
    for (const tick of ticks) {
      ctx.fillStyle = tick.weight >= 40 && this.step < 86400 ? t.gridStrong : t.grid
      ctx.fillRect(this.snap(tick.x), pane.top, 1, pane.height)
    }
  }

  priceTicks(pane) {
    const count = Math.max(2, Math.floor(pane.height / (pane.kind === 'main' ? 44 : 30)))
    if (pane.guides?.length) return [...pane.guides, 50]
    const ticks = pane.map.log ? logTicks(pane.range.min, pane.range.max, count) : linearTicks(pane.range.min, pane.range.max, count)
    return pane.kind === 'volume' ? ticks.filter(v => v > 0) : ticks
  }

  snap(value) { return Math.round(value * this.dpr) / this.dpr }

  drawSessions(ctx, pane) {
    const flags = this.sessions
    if (!flags) return
    const { first, last, barW } = this.geo
    let start = -1
    const color = flag => flag === OVERNIGHT ? this.theme.overnight : flag === 1 ? this.theme.pre : this.theme.post
    for (let i = first; i <= last + 1; i++) {
      const flag = i <= last ? flags[i] : 0
      if (start >= 0 && flag !== flags[start]) {
        const x0 = this.x(start) - barW / 2, x1 = this.x(i - 1) + barW / 2
        ctx.fillStyle = color(flags[start])
        ctx.fillRect(x0, pane.top, x1 - x0, pane.height)
        start = -1
      }
      if (start < 0 && flag) start = i
    }
  }

  drawZones(ctx, pane) {
    const plotW = this.geo.plotW
    for (const zone of this.overlays.zones) {
      if (!Number.isFinite(zone.from) || !Number.isFinite(zone.to)) continue
      const y0 = pane.map.toY(Math.max(zone.from, zone.to)), y1 = pane.map.toY(Math.min(zone.from, zone.to))
      const x0 = zone.fromTime != null ? Math.max(0, this.timeX(zone.fromTime)) : 0
      const x1 = zone.toTime != null ? Math.min(plotW, this.timeX(zone.toTime)) : plotW
      if (x1 <= x0) continue
      ctx.fillStyle = zone.color
      ctx.fillRect(x0, y0, x1 - x0, Math.max(1, y1 - y0))
      if (zone.label && x1 - x0 > 60 && y1 - y0 > 14) {
        ctx.font = FONT
        ctx.fillStyle = zone.textColor || this.theme.text
        ctx.textBaseline = 'top'
        ctx.textAlign = 'left'
        ctx.fillText(zone.label, x0 + 6, y0 + 3)
      }
    }
  }

  drawVlines(ctx, pane) {
    for (const line of this.overlays.vlines) {
      if (!Number.isFinite(line.time) || !this.count) continue
      const x = this.timeX(line.time)
      if (x < 0 || x > this.geo.plotW) continue
      ctx.strokeStyle = line.color
      ctx.lineWidth = 1
      ctx.setLineDash(DASH[line.style ?? 'dashed'])
      ctx.beginPath()
      ctx.moveTo(this.snap(x) + 0.5, pane.top)
      ctx.lineTo(this.snap(x) + 0.5, pane.top + pane.height)
      ctx.stroke()
      ctx.setLineDash([])
      if (line.label) {
        ctx.font = FONT
        const w = ctx.measureText(line.label).width + 8
        ctx.fillStyle = line.color
        ctx.fillRect(x - w / 2, pane.top + pane.height - 18, w, 16)
        ctx.fillStyle = '#ffffff'
        ctx.textAlign = 'center'
        ctx.textBaseline = 'middle'
        ctx.fillText(line.label, x, pane.top + pane.height - 10)
      }
    }
  }

  candleColor(i) {
    if (this.opts.flatColor && this.o[i] === this.c[i]) return this.opts.flatColor
    return this.c[i] >= this.o[i] ? this.opts.upColor : this.opts.downColor
  }

  drawCandles(ctx, pane) {
    const { first, last, barW } = this.geo
    const toY = pane.map.toY
    const paths = new Map()
    const path = color => { let p = paths.get(color); if (!p) { p = new Path2D(); paths.set(color, p) } return p }
    const px = 1 / this.dpr
    if (barW < 1.5) {
      // Conflation: one column per pixel, from the lowest low to the highest high of its bars.
      let column = null, lo = 0, hi = 0, open = 0, close = 0
      const flush = () => {
        if (column === null) return
        const yHi = toY(hi), yLo = toY(lo)
        path(close >= open ? this.opts.upColor : this.opts.downColor).rect(column, yHi, Math.max(px, barW < 1 ? 1 : barW * 0.8), Math.max(px, yLo - yHi))
      }
      for (let i = first; i <= last; i++) {
        const col = Math.floor(this.x(i))
        if (col !== column) {
          flush()
          column = col; lo = this.l[i]; hi = this.h[i]; open = this.o[i]
        }
        if (this.l[i] < lo) lo = this.l[i]
        if (this.h[i] > hi) hi = this.h[i]
        close = this.c[i]
      }
      flush()
    } else {
      const body = barW >= 4 ? Math.max(1, Math.round(barW * 0.72 * this.dpr) / this.dpr) : Math.max(px, Math.floor(barW * this.dpr) / this.dpr)
      const wick = Math.max(px, barW > 18 ? 2 * px : px)
      for (let i = first; i <= last; i++) {
        const center = this.snap(this.x(i))
        const p = path(this.candleColor(i))
        const yH = toY(this.h[i]), yL = toY(this.l[i]), yO = toY(this.o[i]), yC = toY(this.c[i])
        p.rect(center - wick / 2, yH, wick, Math.max(px, yL - yH))
        if (barW >= 2) {
          const top = Math.min(yO, yC)
          p.rect(this.snap(center - body / 2), this.snap(top), body, Math.max(px, this.snap(Math.abs(yC - yO))))
        }
      }
    }
    for (const [color, p] of paths) {
      ctx.fillStyle = color
      ctx.fill(p)
    }
  }

  drawVolume(ctx, pane) {
    const { first, last, barW } = this.geo
    const toY = pane.map.toY, base = pane.top + pane.height
    ctx.globalAlpha = 0.55
    const up = new Path2D(), down = new Path2D()
    const width = barW < 1.5 ? Math.max(1 / this.dpr, barW) : Math.max(1, barW * 0.72)
    for (let i = first; i <= last; i++) {
      const value = this.v[i]
      if (!Number.isFinite(value)) continue
      const y = toY(value)
      ;(this.c[i] >= this.o[i] ? up : down).rect(this.x(i) - width / 2, y, width, base - y)
    }
    ctx.fillStyle = this.opts.upColor; ctx.fill(up)
    ctx.fillStyle = this.opts.downColor; ctx.fill(down)
    ctx.globalAlpha = 1
  }

  drawGuides(ctx, pane) {
    ctx.strokeStyle = this.theme.crosshair
    ctx.lineWidth = 1
    ctx.setLineDash(DASH.dashed)
    for (const value of pane.guides) {
      const y = this.snap(pane.map.toY(value)) + 0.5
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(this.geo.plotW, y); ctx.stroke()
    }
    ctx.setLineDash([])
  }

  drawSeries(ctx, pane, s) {
    const { first, last, barW } = this.geo
    const toY = pane.map.toY
    if (s.kind === 'histogram') {
      const zero = toY(0)
      const width = Math.max(1 / this.dpr, barW * 0.6)
      const up = new Path2D(), down = new Path2D()
      for (let i = first; i <= last; i++) {
        const value = s.values[i]
        if (!Number.isFinite(value)) continue
        const y = toY(value)
        ;(value >= 0 ? up : down).rect(this.x(i) - width / 2, Math.min(y, zero), width, Math.max(1 / this.dpr, Math.abs(y - zero)))
      }
      ctx.fillStyle = s.color; ctx.globalAlpha = 0.75; ctx.fill(up)
      ctx.fillStyle = s.negativeColor || this.opts.downColor; ctx.globalAlpha = 0.6; ctx.fill(down)
      ctx.globalAlpha = 1
      return
    }
    ctx.strokeStyle = s.color
    ctx.lineWidth = s.width ?? 1.5
    ctx.lineJoin = 'round'
    ctx.setLineDash(DASH[s.style ?? 'solid'] ?? [])
    ctx.beginPath()
    let pen = false
    for (let i = Math.max(0, first - 1); i <= Math.min(this.count - 1, last + 1); i++) {
      const value = s.values[i]
      if (!Number.isFinite(value)) { pen = false; continue }
      const x = this.x(i), y = toY(value)
      if (pen) ctx.lineTo(x, y)
      else { ctx.moveTo(x, y); pen = true }
    }
    ctx.stroke()
    ctx.setLineDash([])
  }

  drawLastLine(ctx, pane) {
    const i = this.count - 1
    const y = this.snap(pane.map.toY(this.c[i])) + 0.5
    ctx.strokeStyle = this.candleColor(i)
    ctx.lineWidth = 1
    ctx.setLineDash(DASH.dotted)
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(this.geo.plotW, y); ctx.stroke()
    ctx.setLineDash([])
  }

  drawingScreen(d, pane) {
    return d.points.map(p => ({ x: this.timeX(p.time), y: pane.map.toY(p.price) }))
  }

  drawDrawings(ctx, pane) {
    for (const d of this.drawings) this.paintDrawing(ctx, pane, d, d.id === this.selectedDrawing)
  }

  paintDrawing(ctx, pane, d, selected) {
    const plotW = this.geo.plotW
    const pts = this.drawingScreen(d, pane)
    const [a, b] = pts
    ctx.strokeStyle = d.color
    ctx.fillStyle = d.color
    ctx.lineWidth = selected ? 2 : 1.5
    ctx.setLineDash([])
    ctx.font = FONT
    ctx.textBaseline = 'bottom'
    if (d.type === 'hline') {
      const y = this.snap(a.y) + 0.5
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(plotW, y); ctx.stroke()
    } else if (d.type === 'trend') {
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke()
    } else if (d.type === 'rect') {
      ctx.globalAlpha = 0.12
      ctx.fillRect(Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(b.x - a.x), Math.abs(b.y - a.y))
      ctx.globalAlpha = 1
      ctx.strokeRect(Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(b.x - a.x), Math.abs(b.y - a.y))
    } else if (d.type === 'fib') {
      const left = Math.min(a.x, b.x), right = Math.max(a.x, b.x, left + 40)
      const levels = fibLevels(d.points[0].price, d.points[1].price)
      levels.forEach((level, index) => {
        const y = this.snap(pane.map.toY(level.price)) + 0.5
        if (index) {
          const prev = pane.map.toY(levels[index - 1].price)
          ctx.globalAlpha = 0.06 + (index % 2) * 0.04
          ctx.fillRect(left, Math.min(prev, y), right - left, Math.abs(y - prev))
          ctx.globalAlpha = 1
        }
        ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke()
        ctx.textAlign = 'left'
        ctx.fillText(`${level.ratio} (${this.format(level.price, pane)})`, left + 4, y - 2)
      })
    }
    if (selected || d === this.pending) this.handles(ctx, d.type === 'hline' ? [] : pts, d.color)
  }

  handles(ctx, pts, color) {
    for (const p of pts) {
      ctx.beginPath()
      ctx.arc(p.x, p.y, 4, 0, Math.PI * 2)
      ctx.fillStyle = this.theme.bg
      ctx.fill()
      ctx.strokeStyle = color
      ctx.lineWidth = 1.5
      ctx.stroke()
    }
  }

  allMarkers() { return this.overlays.markers?.length ? [...this.markers, ...this.overlays.markers] : this.markers }

  drawMarkers(ctx, pane) {
    const markers = this.allMarkers()
    if (!markers.length || !this.count) return
    const { first, last, barW } = this.geo
    const stacks = new Map()
    const size = Math.max(4, Math.min(7, barW * 0.45 + 2))
    ctx.font = FONT
    for (const marker of markers) {
      if (!Number.isFinite(marker.time) || marker.time < this.times[0]) continue
      const i = floorIndex(this.times, marker.time)
      // Only on the candle that contains it: a fill outside the shown sessions (an after-hours fill on a
      // regular-hours chart) has no candle and is left out instead of landing on an earlier one.
      if (marker.time >= this.times[i] + this.step) continue
      if (i < first - 1 || i > last + 1) continue
      const x = this.x(i)
      const position = this.o ? marker.position ?? 'above' : 'at'
      const key = i + position
      const stack = stacks.get(key) ?? 0
      stacks.set(key, stack + 1)
      let y
      if (position === 'at' || !this.o) {
        const price = Number.isFinite(marker.price) ? marker.price : this.series.find(s => s.pane === 'main')?.values[i]
        if (!Number.isFinite(price)) continue
        y = pane.map.toY(price)
      } else if (position === 'below') y = pane.map.toY(this.l[i]) + size + 6 + stack * (size * 2 + 12)
      else y = pane.map.toY(this.h[i]) - size - 6 - stack * (size * 2 + 12)
      ctx.fillStyle = marker.color
      ctx.strokeStyle = marker.color
      this.shape(ctx, marker.shape ?? 'circle', x, y, size, marker)
      if (marker.text && (barW >= 3 || markers.length < 40)) {
        ctx.fillStyle = marker.color
        ctx.textAlign = 'center'
        ctx.textBaseline = position === 'below' ? 'top' : 'bottom'
        ctx.fillText(marker.text, x, position === 'below' ? y + size + 2 : y - size - 2)
      }
      this.markerBoxes.push({ x, y, r: size + 3, marker })
    }
  }

  shape(ctx, shape, x, y, size, marker) {
    ctx.beginPath()
    if (shape === 'arrowUp') {
      ctx.moveTo(x, y - size); ctx.lineTo(x + size, y + size * 0.6); ctx.lineTo(x - size, y + size * 0.6); ctx.closePath(); ctx.fill()
    } else if (shape === 'arrowDown') {
      ctx.moveTo(x, y + size); ctx.lineTo(x + size, y - size * 0.6); ctx.lineTo(x - size, y - size * 0.6); ctx.closePath(); ctx.fill()
    } else if (shape === 'square') {
      ctx.rect(x - size * 0.8, y - size * 0.8, size * 1.6, size * 1.6); ctx.fill()
    } else if (shape === 'badge') {
      const label = marker.badge ?? ''
      ctx.font = FONT_BOLD
      const w = Math.max(size * 2.4, ctx.measureText(label).width + 8), h = size * 2.4
      ctx.roundRect?.(x - w / 2, y - h / 2, w, h, 2) ?? ctx.rect(x - w / 2, y - h / 2, w, h)
      ctx.fill()
      ctx.fillStyle = '#ffffff'
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'
      ctx.fillText(label, x, y + 0.5)
      ctx.font = FONT
    } else {
      ctx.arc(x, y, size * 0.8, 0, Math.PI * 2); ctx.fill()
    }
  }

  drawOverlayLines(ctx, pane) {
    const plotW = this.geo.plotW
    ctx.font = FONT
    for (const line of this.overlays.lines) {
      if (!Number.isFinite(line.price)) continue
      const y = pane.map.toY(line.price)
      if (y < pane.top || y > pane.top + pane.height) continue
      const x0 = line.fromTime != null && this.count ? Math.max(0, Math.min(plotW, this.timeX(line.fromTime))) : 0
      const yy = this.snap(y) + 0.5
      ctx.strokeStyle = line.color
      ctx.lineWidth = line.width ?? 1
      ctx.setLineDash(DASH[line.style ?? 'solid'] ?? [])
      ctx.globalAlpha = line.faded ? 0.5 : 1
      ctx.beginPath(); ctx.moveTo(x0, yy); ctx.lineTo(plotW, yy); ctx.stroke()
      ctx.setLineDash([])
      if (line.title) this.lineTitle(ctx, line, Math.max(x0, 0) + 6, yy)
      ctx.globalAlpha = 1
    }
  }

  /** The label box on a trading line, with its action buttons (cancel, close), whose rectangles become hit boxes. */
  lineTitle(ctx, line, x, y) {
    const h = 17
    const text = line.title
    const tw = ctx.measureText(text).width + 10
    const actions = line.actions ?? []
    const widths = actions.map(a => ctx.measureText(a.label).width + 10)
    const total = tw + widths.reduce((sum, w) => sum + w, 0)
    const top = Math.round(y - h / 2)
    x = Math.min(x, this.geo.plotW - total - 4)
    ctx.fillStyle = this.theme.bg
    ctx.fillRect(x, top, total, h)
    ctx.strokeStyle = line.color
    ctx.lineWidth = 1
    ctx.strokeRect(x + 0.5, top + 0.5, total - 1, h - 1)
    ctx.fillStyle = line.color
    ctx.textAlign = 'left'
    ctx.textBaseline = 'middle'
    ctx.fillText(text, x + 5, top + h / 2 + 0.5)
    let ax = x + tw
    actions.forEach((action, index) => {
      ctx.fillStyle = line.color
      ctx.fillRect(ax, top, widths[index], h)
      ctx.fillStyle = '#ffffff'
      ctx.textAlign = 'center'
      ctx.fillText(action.label, ax + widths[index] / 2, top + h / 2 + 0.5)
      this.hitBoxes.push({ type: 'line-action', line, action: action.id, x: ax, y: top, w: widths[index], h, title: action.title })
      ax += widths[index]
    })
    if (line.draggable) this.hitBoxes.push({ type: 'line-grip', line, x, y: top, w: tw, h })
  }

  drawPriceAxes(ctx, panes) {
    const t = this.theme, plotW = this.geo.plotW
    ctx.fillStyle = t.bg
    ctx.fillRect(plotW, 0, this.width - plotW, this.height)
    ctx.fillStyle = t.border
    ctx.fillRect(this.snap(plotW), 0, 1, this.geo.bottom)
    ctx.font = FONT
    ctx.textAlign = 'left'
    ctx.textBaseline = 'middle'
    for (const pane of panes) {
      ctx.fillStyle = t.text
      for (const value of this.priceTicks(pane)) {
        const y = pane.map.toY(value)
        if (y < pane.top + 6 || y > pane.top + pane.height - 6) continue
        ctx.fillRect(plotW, this.snap(y), 4, 1)
        ctx.fillText(this.format(value, pane), plotW + 7, y)
      }
      const tags = []
      if (pane.kind === 'main') {
        if (this.o && this.count) {
          const i = this.count - 1
          tags.push({ y: pane.map.toY(this.c[i]), text: this.format(this.c[i], pane), color: this.candleColor(i) })
        }
        for (const line of this.overlays.lines) {
          if (!Number.isFinite(line.price)) continue
          const y = pane.map.toY(line.price)
          const above = y < pane.top + 8, below = y > pane.top + pane.height - 8
          tags.push({
            y: Math.max(pane.top + 8, Math.min(pane.top + pane.height - 8, y)),
            text: (above ? '▲ ' : below ? '▼ ' : '') + (line.axisLabel ?? this.format(line.price, pane)),
            color: line.color, faded: above || below,
          })
        }
        for (const d of this.drawings) {
          if (d.type === 'hline') tags.push({ y: pane.map.toY(d.points[0].price), text: this.format(d.points[0].price, pane), color: d.color })
        }
      } else {
        for (const s of this.series) {
          if (s.pane !== pane.id || s.kind === 'histogram') continue
          for (let i = this.count - 1; i >= Math.max(0, this.count - 3); i--) {
            if (Number.isFinite(s.values[i])) { tags.push({ y: pane.map.toY(s.values[i]), text: this.format(s.values[i], pane), color: s.color }); break }
          }
        }
      }
      const inside = tags.filter(tag => tag.y >= pane.top - 2 && tag.y <= pane.top + pane.height + 2)
      for (const tag of layoutTags(inside, pane.top, pane.top + pane.height, 16)) this.axisTag(ctx, tag.ty, tag.text, tag.color, tag.faded)
    }
  }

  axisTag(ctx, y, text, color, faded) {
    const plotW = this.geo.plotW
    ctx.globalAlpha = faded ? 0.75 : 1
    ctx.fillStyle = color
    ctx.fillRect(plotW + 1, Math.round(y - 8), this.width - plotW - 1, 16)
    ctx.globalAlpha = 1
    ctx.fillStyle = '#ffffff'
    ctx.font = FONT
    ctx.textAlign = 'left'
    ctx.textBaseline = 'middle'
    ctx.fillText(text, plotW + 6, Math.round(y) + 0.5)
  }

  drawTimeAxis(ctx, ticks) {
    const t = this.theme, top = this.geo.bottom
    ctx.fillStyle = t.bg
    ctx.fillRect(0, top, this.width, TIME_AXIS)
    ctx.fillStyle = t.border
    ctx.fillRect(0, this.snap(top), this.width, 1)
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    for (const tick of ticks) {
      if (tick.x < 20 || tick.x > this.geo.plotW - 20) continue
      ctx.font = tick.weight >= 50 ? FONT_BOLD : FONT
      ctx.fillStyle = tick.weight >= 40 ? t.strong : t.text
      ctx.fillText(tickLabel(this.times[tick.index], tick.weight), tick.x, top + TIME_AXIS / 2 + 1)
    }
  }

  // --- top layer ---------------------------------------------------------------------------------
  renderTop() {
    const ctx = this.tctx, dpr = this.dpr
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, this.width, this.height)
    const geo = this.geo
    if (!geo || !this.width) return
    const main = geo.panes[0]
    ctx.save()
    ctx.beginPath(); ctx.rect(0, 0, geo.plotW, geo.bottom); ctx.clip()
    if (this.selection >= 0) {
      const x = this.snap(this.x(this.selection))
      ctx.fillStyle = this.theme.selection
      ctx.globalAlpha = 0.18
      ctx.fillRect(x - Math.max(1, geo.barW / 2), 0, Math.max(2, geo.barW), geo.bottom)
      ctx.globalAlpha = 1
    }
    if (this.pending) this.paintDrawing(ctx, main, this.pending, true)
    if (this.selectedDrawing) {
      const d = this.drawings.find(item => item.id === this.selectedDrawing)
      if (d && d.type !== 'hline') this.handles(ctx, this.drawingScreen(d, main), d.color)
    }
    if (this.measure) this.paintMeasure(ctx, main, this.measure)
    const ghost = this.drag?.type === 'line' && this.drag.moved ? { line: this.drag.line, price: this.drag.price } : this.ghost
    if (ghost) this.paintGhost(ctx, main, ghost)
    ctx.restore()
    if (ghost) this.axisTag(ctx, main.map.toY(ghost.price), this.format(ghost.price, main), ghost.line.color)
    if (this.crosshair && !(this.drag && this.drag.type === 'pan' && this.drag.moved)) this.paintCrosshair(ctx)
    if (this.opts.legend) this.paintLegend(ctx)
    if (this.hover?.tip) this.paintTooltip(ctx, this.hover.tip, this.hover.x, this.hover.y)
  }

  paintGhost(ctx, pane, { line, price }) {
    const y = this.snap(pane.map.toY(price)) + 0.5
    ctx.strokeStyle = line.color
    ctx.setLineDash(DASH.dashed)
    ctx.lineWidth = 1.5
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(this.geo.plotW, y); ctx.stroke()
    ctx.setLineDash([])
    const delta = price - line.price
    const text = `Move to ${this.format(price, pane)} (${delta >= 0 ? '+' : ''}${this.formatDelta(delta, price, pane)})`
    ctx.font = FONT_BOLD
    const w = ctx.measureText(text).width + 12
    const x = this.geo.plotW - w - 8
    ctx.fillStyle = line.color
    ctx.fillRect(x, y - 9, w, 18)
    ctx.fillStyle = '#ffffff'
    ctx.textAlign = 'left'
    ctx.textBaseline = 'middle'
    ctx.fillText(text, x + 6, y + 0.5)
  }

  paintMeasure(ctx, pane, m) {
    const [a, b] = m.points
    const ax = this.timeX(a.time), bx = this.timeX(b.time)
    const ay = pane.map.toY(a.price), by = pane.map.toY(b.price)
    const up = b.price >= a.price
    const color = up ? this.opts.upColor : this.opts.downColor
    ctx.fillStyle = color
    ctx.globalAlpha = 0.14
    ctx.fillRect(Math.min(ax, bx), Math.min(ay, by), Math.abs(bx - ax), Math.abs(by - ay))
    ctx.globalAlpha = 1
    ctx.strokeStyle = color
    ctx.lineWidth = 1
    ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke()
    const bars = Math.round(timeToLogical(this.times, b.time, this.step) - timeToLogical(this.times, a.time, this.step))
    const info = measureText(a, b, { bars, seconds: b.time - a.time })
    const lines = [
      `${info.change >= 0 ? '+' : ''}${this.formatDelta(info.change, a.price, pane)} (${info.percent >= 0 ? '+' : ''}${info.percent.toFixed(2)}%)`,
      `${bars} bars · ${formatDuration(info.seconds)}`,
    ]
    ctx.font = FONT_BOLD
    const w = Math.max(...lines.map(text => ctx.measureText(text).width)) + 14
    const x = Math.min(Math.max(4, (ax + bx) / 2 - w / 2), this.geo.plotW - w - 4)
    const y = up ? Math.min(ay, by) - 40 : Math.max(ay, by) + 6
    ctx.fillStyle = color
    ctx.fillRect(x, Math.max(2, y), w, 34)
    ctx.fillStyle = '#ffffff'
    ctx.textAlign = 'left'
    ctx.textBaseline = 'top'
    lines.forEach((text, index) => ctx.fillText(text, x + 7, Math.max(2, y) + 4 + index * 14))
  }

  crosshairIndex(x) {
    if (!this.count) return -1
    return Math.max(0, Math.min(this.count - 1, Math.round(indexAt(x, this.view, this.geo.plotW))))
  }

  paintCrosshair(ctx) {
    const geo = this.geo, t = this.theme
    const { x, y } = this.crosshair
    const index = this.crosshairIndex(x)
    if (index < 0) return
    const pane = this.paneAt(y)
    const cx = this.snap(this.x(index)) + 0.5
    ctx.strokeStyle = t.crosshair
    ctx.lineWidth = 1
    ctx.setLineDash(DASH.dashed)
    ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, geo.bottom); ctx.stroke()
    let cy = y
    if (pane?.kind === 'main' && this.opts.magnet && this.o) {
      const candidates = [this.o[index], this.h[index], this.l[index], this.c[index]].map(p => pane.map.toY(p))
      cy = candidates.reduce((best, value) => Math.abs(value - y) < Math.abs(best - y) ? value : best, candidates[3])
    }
    if (pane && x <= geo.plotW) {
      ctx.beginPath(); ctx.moveTo(0, this.snap(cy) + 0.5); ctx.lineTo(geo.plotW, this.snap(cy) + 0.5); ctx.stroke()
    }
    ctx.setLineDash([])
    if (pane) {
      const value = pane.map.fromY(cy)
      ctx.fillStyle = t.label
      ctx.fillRect(geo.plotW + 1, Math.round(cy - 9), this.width - geo.plotW - 1, 18)
      ctx.fillStyle = t.labelText
      ctx.font = FONT
      ctx.textAlign = 'left'
      ctx.textBaseline = 'middle'
      ctx.fillText(this.format(value, pane), geo.plotW + 6, Math.round(cy) + 0.5)
    }
    const label = formatUtc(this.times[index])
    ctx.font = FONT
    const w = ctx.measureText(label).width + 14
    const lx = Math.max(0, Math.min(geo.plotW - w, cx - w / 2))
    ctx.fillStyle = t.label
    ctx.fillRect(lx, geo.bottom + 1, w, TIME_AXIS - 2)
    ctx.fillStyle = t.labelText
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText(label, lx + w / 2, geo.bottom + TIME_AXIS / 2 + 0.5)
  }

  legendIndex() {
    if (this.crosshair) return this.crosshairIndex(this.crosshair.x)
    if (this.selection >= 0) return this.selection
    return this.count - 1
  }

  paintLegend(ctx) {
    if (!this.count) return
    const i = this.legendIndex()
    if (i < 0) return
    const t = this.theme
    for (const pane of this.geo.panes) {
      const parts = []
      if (pane.kind === 'main' && this.o) {
        const previous = i ? this.c[i - 1] : this.o[i]
        const change = this.c[i] - previous
        const color = this.candleColor(i)
        parts.push(...[['O', this.o[i]], ['H', this.h[i]], ['L', this.l[i]], ['C', this.c[i]]].flatMap(([k, v]) => [
          { text: k + ' ', color: t.text }, { text: this.format(v, pane) + '  ', color },
        ]))
        parts.push({ text: `${change >= 0 ? '+' : ''}${this.formatDelta(change, this.c[i], pane)} (${previous ? ((change / previous) * 100).toFixed(2) : '0.00'}%)  `, color })
        if (Number.isFinite(this.v[i])) parts.push({ text: 'Vol ', color: t.text }, { text: formatVolume(this.v[i]), color: t.strong })
      }
      const lines = [parts]
      const names = []
      for (const s of this.series) {
        if (s.pane !== pane.id) continue
        const value = s.values[i]
        names.push({ text: (s.name ?? s.id) + ' ', color: s.color }, { text: Number.isFinite(value) ? this.format(value, pane) + '   ' : '—   ', color: s.color })
      }
      if (names.length) lines.push(names)
      ctx.font = FONT
      ctx.textAlign = 'left'
      ctx.textBaseline = 'top'
      lines.filter(row => row.length).forEach((row, index) => {
        let x = 8
        const y = pane.top + 6 + index * 15
        const width = row.reduce((sum, part) => sum + ctx.measureText(part.text).width, 0)
        ctx.fillStyle = t.panel
        ctx.fillRect(4, y - 2, width + 8, 15)
        for (const part of row) {
          ctx.fillStyle = part.color
          ctx.fillText(part.text, x, y)
          x += ctx.measureText(part.text).width
        }
      })
    }
  }

  paintTooltip(ctx, text, x, y) {
    const lines = String(text).split('\n')
    ctx.font = FONT
    const w = Math.max(...lines.map(line => ctx.measureText(line).width)) + 14
    const h = lines.length * 15 + 8
    const left = Math.min(Math.max(4, x + 14), this.geo.plotW - w - 4)
    const top = Math.min(Math.max(4, y + 14), this.geo.bottom - h - 4)
    ctx.fillStyle = this.theme.label
    ctx.fillRect(left, top, w, h)
    ctx.fillStyle = this.theme.labelText
    ctx.textAlign = 'left'
    ctx.textBaseline = 'top'
    lines.forEach((line, index) => ctx.fillText(line, left + 7, top + 5 + index * 15))
  }

  // --- interaction -------------------------------------------------------------------------------
  listen() {
    const el = this.top
    const on = (name, fn, options) => { el.addEventListener(name, fn, options); return () => el.removeEventListener(name, fn, options) }
    const offs = [
      on('pointerdown', e => this.onDown(e)),
      on('pointermove', e => this.onMove(e)),
      on('pointerup', e => this.onUp(e)),
      on('pointercancel', e => this.onUp(e, true)),
      on('pointerleave', () => this.onLeave()),
      on('wheel', e => this.onWheel(e), { passive: false }),
      on('dblclick', e => this.onDouble(e)),
      on('contextmenu', e => this.onContext(e)),
      on('keydown', e => this.onKey(e)),
    ]
    this.unlisten = () => offs.forEach(off => off())
  }

  point(e) {
    const rect = this.top.getBoundingClientRect()
    return { x: e.clientX - rect.left, y: e.clientY - rect.top }
  }

  region(p) {
    if (!this.geo) return { area: 'none' }
    if (p.y >= this.geo.bottom) return { area: 'time' }
    const pane = this.paneAt(p.y)
    if (p.x >= this.geo.plotW) return { area: 'price', pane }
    return { area: 'plot', pane }
  }

  /** A logical index and price under the pointer, snapped to the bar centre (and to OHLC with the magnet on). */
  anchor(p) {
    const main = this.mainPane()
    const logical = Math.round(indexAt(p.x, this.view, this.geo.plotW))
    let price = main.map.fromY(p.y)
    if (this.opts.magnet && this.o && logical >= 0 && logical < this.count) {
      price = [this.o[logical], this.h[logical], this.l[logical], this.c[logical]]
        .reduce((best, v) => Math.abs(v - price) < Math.abs(best - price) ? v : best, this.c[logical])
    }
    return { time: logicalToTime(this.times, logical, this.step), price }
  }

  hitTest(p) {
    for (const box of this.hitBoxes) {
      if (p.x >= box.x && p.x <= box.x + box.w && p.y >= box.y && p.y <= box.y + box.h) return box
    }
    const main = this.mainPane()
    if (!main || p.y < main.top || p.y > main.top + main.height || p.x > this.geo.plotW) return null
    for (const line of this.overlays.lines) {
      if (!line.draggable || !Number.isFinite(line.price)) continue
      if (Math.abs(main.map.toY(line.price) - p.y) <= 5) return { type: 'line-grip', line }
    }
    const ordered = [...this.drawings].sort((a, b) => (b.id === this.selectedDrawing) - (a.id === this.selectedDrawing))
    for (const d of ordered) {
      const part = hitDrawing(d, this.drawingScreen(d, main), p.x, p.y, this.geo.plotW)
      if (part) return { type: 'drawing', drawing: d, part }
    }
    for (const box of this.markerBoxes) {
      if (Math.hypot(p.x - box.x, p.y - box.y) <= box.r) return { type: 'marker', marker: box.marker }
    }
    for (const line of this.overlays.lines) {
      if (line.tooltip && Number.isFinite(line.price) && Math.abs(main.map.toY(line.price) - p.y) <= 4) return { type: 'line', line }
    }
    return null
  }

  onDown(e) {
    if (e.button !== 0 || !this.geo) return
    this.stopInertia()
    this.top.focus({ preventScroll: true })
    const p = this.point(e)
    const where = this.region(p)
    this.down = { ...p, at: performance.now(), moved: false, where }
    try { this.top.setPointerCapture(e.pointerId) } catch { /* synthetic or already released pointer */ }
    if (where.area === 'price' && where.pane) {
      const range = this.scales[where.pane.id]?.auto === false ? { ...this.scales[where.pane.id] } : { ...where.pane.range }
      this.drag = { type: 'price', pane: where.pane, range, y: p.y }
      return
    }
    if (where.area === 'time') { this.drag = { type: 'time', view: this.getView(), x: p.x }; return }
    if (where.area !== 'plot') return
    if (this.tool !== 'cursor' && where.pane?.kind === 'main') { this.drawDown(p); return }
    const hit = this.hitTest(p)
    if (hit?.type === 'line-action') { this.drag = { type: 'action', hit }; return }
    if (hit?.type === 'line-grip' && hit.line.draggable) {
      this.drag = { type: 'line', line: hit.line, price: hit.line.price, moved: false }
      return
    }
    if (hit?.type === 'drawing') {
      this.selectedDrawing = hit.drawing.id
      this.drag = { type: 'drawing', drawing: hit.drawing, part: hit.part, start: this.anchor(p), points: hit.drawing.points.map(q => ({ ...q })) }
      this.invalidate()
      return
    }
    if (this.selectedDrawing) { this.selectedDrawing = null; this.invalidate() }
    if (this.measure && this.tool === 'cursor') { this.measure = null; this.invalidate(false) }
    const main = where.pane?.kind === 'main' && this.scales.main?.auto === false ? { ...this.scales.main } : null
    this.drag = { type: 'pan', view: this.getView(), x: p.x, y: p.y, priceRange: main, samples: [{ t: performance.now(), x: p.x }] }
  }

  drawDown(p) {
    const point = this.anchor(p)
    const spec = DRAWING_TOOLS[this.tool]
    if (spec.points === 1) {
      this.addDrawing({ type: this.tool, points: [point] })
      this.drag = { type: 'none' }
      return
    }
    if (this.pending) {
      this.pending.points[1] = point
      this.finishPending()
      this.drag = { type: 'none' }
      return
    }
    const color = this.tool === 'measure' ? '#2f7de1' : DRAWING_COLORS[this.drawings.length % DRAWING_COLORS.length]
    this.pending = { id: 'pending', type: this.tool, color, points: [point, { ...point }] }
    this.drag = { type: 'create' }
    this.invalidate(false)
  }

  finishPending() {
    const d = this.pending
    this.pending = null
    if (!d) return
    if (d.type === 'measure') {
      this.measure = d
      this.setTool('cursor')
      this.measure = d
      this.emit('tool', 'cursor')
      this.invalidate(false)
      return
    }
    if (d.points[0].time === d.points[1].time && d.points[0].price === d.points[1].price) return
    this.addDrawing({ type: d.type, color: d.color, points: d.points })
  }

  addDrawing(d) {
    const drawing = { id: Math.random().toString(36).slice(2, 10), color: d.color ?? DRAWING_COLORS[this.drawings.length % DRAWING_COLORS.length], ...d }
    this.drawings = [...this.drawings, drawing]
    this.selectedDrawing = drawing.id
    this.setTool('cursor')
    this.emit('tool', 'cursor')
    this.emit('drawings', this.getDrawings())
    this.invalidate()
  }

  removeSelectedDrawing() {
    if (!this.selectedDrawing) return false
    this.drawings = this.drawings.filter(d => d.id !== this.selectedDrawing)
    this.selectedDrawing = null
    this.emit('drawings', this.getDrawings())
    this.invalidate()
    return true
  }

  onMove(e) {
    if (!this.geo) return
    const p = this.point(e)
    const down = this.down
    if (down && !down.moved && Math.abs(p.x - down.x) + Math.abs(p.y - down.y) > 3) down.moved = true
    const drag = this.drag
    if (!drag || !down) {
      this.updateHover(p)
      if (this.pending) {
        this.pending.points[1] = this.anchor(p)
        this.invalidate(false)
      }
      return
    }
    if (!down.moved) return
    this.hover = null
    if (drag.type === 'line' || drag.type === 'drawing' || drag.type === 'create') this.crosshair = p
    if (drag.type === 'pan') {
      const span = drag.view.to - drag.view.from
      this.view = panView(drag.view, -((p.x - drag.x) / this.geo.plotW) * span, this.count, this.limits())
      if (drag.priceRange) {
        const main = this.mainPane()
        const shift = main.map.fromY(drag.y) - main.map.fromY(p.y)
        this.scales.main = { auto: false, min: drag.priceRange.min + shift, max: drag.priceRange.max + shift }
      }
      drag.samples.push({ t: performance.now(), x: p.x })
      if (drag.samples.length > 6) drag.samples.shift()
      drag.moved = true
      this.crosshair = { x: p.x, y: p.y }
      this.emit('navigate')
      this.emit('range', this.getView())
      this.invalidate()
    } else if (drag.type === 'price') {
      const factor = Math.exp((p.y - drag.y) * 0.006)
      const mid = (drag.range.min + drag.range.max) / 2
      const half = ((drag.range.max - drag.range.min) / 2) * factor
      this.scales[drag.pane.id] = { auto: false, min: mid - half, max: mid + half }
      this.emit('navigate')
      this.invalidate()
    } else if (drag.type === 'time') {
      const factor = Math.exp(-(p.x - drag.x) * 0.005)
      const anchor = Math.min(drag.view.to, this.count - 0.5)
      this.view = zoomView(drag.view, factor, anchor, this.count, this.limits())
      this.emit('navigate')
      this.emit('range', this.getView())
      this.invalidate()
    } else if (drag.type === 'line') {
      const main = this.mainPane()
      drag.price = Math.max(0.01, Math.round(main.map.fromY(p.y) * 100) / 100)
      drag.moved = true
      this.top.style.cursor = 'ns-resize'
      this.invalidate(false)
    } else if (drag.type === 'drawing') {
      const now = this.anchor(p)
      const d = drag.drawing
      const dt = now.time - drag.start.time, dp = now.price - drag.start.price
      d.points = drag.points.map((q, index) => drag.part === 'body' || drag.part === 'p' + index
        ? { time: d.type === 'hline' ? q.time : q.time + dt, price: q.price + dp } : q)
      drag.moved = true
      this.invalidate()
    } else if (drag.type === 'create' && this.pending) {
      this.pending.points[1] = this.anchor(p)
      this.invalidate(false)
    }
  }

  onUp(e, cancelled = false) {
    const drag = this.drag, down = this.down
    this.drag = null
    this.down = null
    try { this.top.releasePointerCapture(e.pointerId) } catch { /* not captured */ }
    if (!drag || !down || cancelled) { this.invalidate(false); return }
    const p = this.point(e)
    if (drag.type === 'action' && !down.moved) {
      this.emit('line-action', { line: drag.hit.line, action: drag.hit.action })
    } else if (drag.type === 'line') {
      this.top.style.cursor = ''
      if (drag.moved && Math.abs(drag.price - drag.line.price) >= 0.005) {
        this.ghost = { line: drag.line, price: drag.price }
        this.emit('line-move', { line: drag.line, price: drag.price })
      } else if (!down.moved) {
        this.emit('line-action', { line: drag.line, action: 'inspect' })
      }
    } else if (drag.type === 'drawing' && down.moved) {
      this.emit('drawings', this.getDrawings())
    } else if (drag.type === 'create') {
      if (down.moved) this.finishPending()
    } else if (drag.type === 'pan') {
      if (!down.moved) {
        const index = this.crosshairIndex(p.x)
        const logical = indexAt(p.x, this.view, this.geo.plotW)
        if (index >= 0 && Math.abs(logical - index) <= 0.5) this.emit('click', { index, time: this.times[index] })
      } else {
        const samples = drag.samples.filter(s => performance.now() - s.t < 120)
        if (samples.length >= 2) {
          const first = samples[0], last = samples.at(-1)
          const velocity = (last.x - first.x) / Math.max(1, last.t - first.t)
          if (Math.abs(velocity) > 0.3) {
            const span = this.view.to - this.view.from
            this.inertia = { v: (-velocity / this.geo.plotW) * span, last: performance.now(), started: performance.now() }
          }
        }
      }
    }
    this.invalidate(false)
  }

  stepInertia() {
    const now = performance.now()
    const inertia = this.inertia
    const dt = Math.min(48, now - inertia.last)
    inertia.last = now
    const before = this.view.from
    this.view = panView(this.view, inertia.v * dt, this.count, this.limits())
    inertia.v *= Math.pow(0.994, dt)
    const span = this.view.to - this.view.from
    if (this.view.from === before || Math.abs(inertia.v * 16) < span * 0.0005 || now - inertia.started > 1600) this.inertia = null
    this.dirtyBase = true
    this.emit('range', this.getView())
  }

  stopInertia() { this.inertia = null }

  onLeave() {
    if (this.drag) return
    this.crosshair = null
    this.hover = null
    this.emit('crosshair', null)
    this.invalidate(false)
  }

  updateHover(p) {
    const where = this.region(p)
    const inside = where.area === 'plot' || where.area === 'price'
    this.crosshair = inside && where.pane ? p : null
    let tip = null, cursor = this.tool === 'cursor' ? '' : 'crosshair'
    if (where.area === 'plot' && this.tool === 'cursor') {
      const hit = this.hitTest(p)
      if (hit?.type === 'line-action') { cursor = 'pointer'; tip = hit.title ?? null }
      else if (hit?.type === 'line-grip') { cursor = hit.line.draggable ? 'ns-resize' : ''; tip = hit.line.tooltip ?? null }
      else if (hit?.type === 'drawing') cursor = hit.part === 'body' ? 'move' : 'grab'
      else if (hit?.type === 'marker') tip = hit.marker.tooltip ?? hit.marker.text ?? null
      else if (hit?.type === 'line') tip = hit.line.tooltip
    } else if (where.area === 'price') cursor = 'ns-resize'
    else if (where.area === 'time') cursor = 'ew-resize'
    this.top.style.cursor = cursor
    this.hover = tip ? { tip, x: p.x, y: p.y } : null
    const index = this.crosshair ? this.crosshairIndex(p.x) : -1
    this.emit('crosshair', index >= 0 ? { index, time: this.times[index] } : null)
    this.invalidate(false)
  }

  onWheel(e) {
    if (!this.geo || !this.count) return
    if (!this.opts.wheelZoom && !e.ctrlKey) return     // let the page scroll; a trackpad pinch (ctrlKey) still zooms
    e.preventDefault()
    this.stopInertia()
    const p = this.point(e)
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? this.height : 1
    const dx = e.deltaX * unit, dy = e.deltaY * unit
    const where = this.region(p)
    if (where.area === 'price' && where.pane) {
      const pane = where.pane
      const range = this.scales[pane.id]?.auto === false ? this.scales[pane.id] : pane.range
      const factor = Math.exp(dy * 0.002)
      const mid = (range.min + range.max) / 2, half = ((range.max - range.min) / 2) * factor
      this.scales[pane.id] = { auto: false, min: mid - half, max: mid + half }
    } else if (Math.abs(dx) > Math.abs(dy) && !e.shiftKey) {
      const span = this.view.to - this.view.from
      this.view = panView(this.view, (dx / this.geo.plotW) * span, this.count, this.limits())
    } else if (e.shiftKey) {
      const span = this.view.to - this.view.from
      this.view = panView(this.view, ((dy || dx) / this.geo.plotW) * span, this.count, this.limits())
    } else {
      const anchor = indexAt(Math.min(p.x, this.geo.plotW), this.view, this.geo.plotW)
      this.view = zoomView(this.view, Math.exp(Math.max(-1, Math.min(1, dy * 0.0016))), anchor, this.count, this.limits())
    }
    this.crosshair = where.area === 'plot' ? p : this.crosshair
    this.emit('navigate')
    this.emit('range', this.getView())
    this.invalidate()
  }

  onDouble(e) {
    const where = this.region(this.point(e))
    if (where.area === 'price' && where.pane) { this.setAutoScale(where.pane.id, true); this.emit('navigate') }
    else if (where.area === 'time') this.emit('reset')
  }

  onContext(e) {
    if (!this.geo) return
    const p = this.point(e)
    const where = this.region(p)
    e.preventDefault()
    if (where.area !== 'plot' || where.pane?.kind !== 'main') return
    if (this.pending) { this.pending = null; this.invalidate(false); return }
    const main = this.mainPane()
    const hit = this.hitTest(p)
    const index = this.crosshairIndex(p.x)
    this.emit('context', {
      clientX: e.clientX, clientY: e.clientY, x: p.x, y: p.y, price: main.map.fromY(p.y),
      time: index >= 0 ? this.times[index] : null, index, hit,
      last: this.o && this.count ? this.c[this.count - 1] : null,
    })
  }

  onKey(e) {
    if (e.key === 'Escape') {
      if (this.pending || this.tool !== 'cursor' || this.measure || this.selectedDrawing) {
        this.pending = null; this.measure = null; this.selectedDrawing = null
        this.setTool('cursor'); this.emit('tool', 'cursor')
        e.preventDefault()
      }
      this.emit('escape')
      return
    }
    if ((e.key === 'Delete' || e.key === 'Backspace') && this.removeSelectedDrawing()) { e.preventDefault(); return }
    const span = this.view.to - this.view.from
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      this.view = panView(this.view, (e.key === 'ArrowLeft' ? -1 : 1) * span * 0.12, this.count, this.limits())
    } else if (e.key === '+' || e.key === '=') {
      this.view = zoomView(this.view, 0.8, Math.min(this.view.to, this.count - 0.5), this.count, this.limits())
    } else if (e.key === '-' || e.key === '_') {
      this.view = zoomView(this.view, 1.25, Math.min(this.view.to, this.count - 0.5), this.count, this.limits())
    } else if (e.key === 'Home') {
      this.emit('reset'); e.preventDefault(); return
    } else return
    e.preventDefault()
    this.emit('navigate')
    this.emit('range', this.getView())
    this.invalidate()
  }

  // --- export ------------------------------------------------------------------------------------
  /** Base and top layers composited without the crosshair, like lightweight-charts' takeScreenshot(true, false). */
  screenshot() {
    const crosshair = this.crosshair, hover = this.hover
    this.crosshair = null
    this.hover = null
    this.renderNow()
    const canvas = document.createElement('canvas')
    canvas.width = this.base.width
    canvas.height = this.base.height
    const ctx = canvas.getContext('2d')
    ctx.drawImage(this.base, 0, 0)
    ctx.drawImage(this.top, 0, 0)
    this.crosshair = crosshair
    this.hover = hover
    this.renderTop()
    return canvas
  }
}
