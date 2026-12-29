// Pure math for Bullward's chart engine. Nothing here touches the DOM, so node tests cover it directly.
// Time is an index ("logical") axis: bar i is centred on logical i, so nights and weekends leave no blank space.

export function niceStep(span, count) {
  if (!(span > 0) || !(count > 0)) return 1
  const raw = span / count
  const magnitude = 10 ** Math.floor(Math.log10(raw))
  const unit = raw / magnitude
  const nice = unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 2.5 ? 2.5 : unit <= 5 ? 5 : 10
  return nice * magnitude
}

const decimalsOf = step => Math.max(0, Math.min(12, 1 - Math.floor(Math.log10(step))))

/** Round values on a 1-2-2.5-5 grid between min and max, about `count` of them. */
export function linearTicks(min, max, count) {
  if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return []
  const step = niceStep(max - min, count)
  const decimals = decimalsOf(step)
  const first = Math.ceil(min / step - 1e-9)
  const ticks = []
  for (let i = first; ticks.length < 400; i++) {
    const value = Number((i * step).toFixed(decimals))
    if (value > max + step * 1e-9) break
    ticks.push(value)
  }
  return ticks
}

/** Ticks for a log scale: a linear grid over narrow ranges, otherwise 1-2-5 per decade. */
export function logTicks(min, max, count) {
  if (!(min > 0) || !(max > min)) return []
  if (max / min < 4) return linearTicks(min, max, count)
  const ticks = []
  for (const steps of [[1, 2, 5], [1]]) {
    ticks.length = 0
    for (let power = Math.floor(Math.log10(min)); power <= Math.ceil(Math.log10(max)); power++) {
      for (const step of steps) {
        const value = Number((step * 10 ** power).toPrecision(12))
        if (value >= min && value <= max) ticks.push(value)
      }
    }
    if (ticks.length <= count * 1.6) break
  }
  return ticks
}

/** Expand a data range by fractional margins (in log space for a log scale) so candles never touch the pane edge. */
export function padRange(min, max, { top = 0.1, bottom = 0.1, log = false } = {}) {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return { min: 0, max: 1 }
  if (log && min > 0 && max > 0) {
    const lo = Math.log(min), hi = Math.log(max)
    const span = hi - lo || Math.abs(lo) * 0.01 || 0.01
    return { min: Math.exp(lo - span * bottom), max: Math.exp(hi + span * top) }
  }
  let span = max - min
  if (span <= 0) {
    span = Math.abs(max) * 0.02 || 1
    min -= span / 2
    max += span / 2
  }
  return { min: min - span * bottom, max: max + span * top }
}

/** Price ↔ y for one pane. A log mapping needs positive prices; it falls back to linear otherwise. */
export function priceMapper({ min, max, top, height, log = false }) {
  const useLog = log && min > 0 && max > 0
  const f = useLog ? Math.log : v => v
  const lo = f(min), hi = f(max)
  const span = hi - lo || 1
  return {
    log: useLog,
    toY: value => top + ((hi - f(useLog ? Math.max(value, 1e-12) : value)) / span) * height,
    fromY: y => {
      const v = hi - ((y - top) / height) * span
      return useLog ? Math.exp(v) : v
    },
  }
}

// --- Time view ---------------------------------------------------------------------------------

export const xOf = (index, view, width) => ((index - view.from) / (view.to - view.from)) * width
export const indexAt = (x, view, width) => view.from + (x / width) * (view.to - view.from)

/** Keep the view inside sensible zoom limits and overlapping the data, so a pan never loses the chart. */
export function clampView(view, count, { minBars = 4, maxBars = 5000 } = {}) {
  let { from, to } = view
  let span = to - from
  if (!Number.isFinite(span) || span <= 0) span = Math.min(maxBars, Math.max(minBars, count + 2))
  span = Math.min(Math.max(span, minBars), Math.max(minBars, maxBars))
  to = from + span
  if (count > 0) {
    const lowestTo = Math.min(count - 1, 1) + 0.5      // the first bar stays in view
    const highestFrom = count - 1.5                    // so does the last one
    if (to < lowestTo) { to = lowestTo; from = to - span }
    if (from > highestFrom) { from = highestFrom; to = from + span }
  }
  return { from, to }
}

/** Zoom by `factor` (>1 zooms out) keeping the logical index under the cursor still. */
export function zoomView(view, factor, anchor, count, { minBars = 4, maxBars = 5000 } = {}) {
  const span = view.to - view.from
  const next = Math.min(Math.max(span * factor, minBars), Math.max(minBars, maxBars))
  const limits = { minBars, maxBars }
  const ratio = (anchor - view.from) / span
  return clampView({ from: anchor - ratio * next, to: anchor - ratio * next + next }, count, limits)
}

export function panView(view, delta, count, limits) {
  return clampView({ from: view.from + delta, to: view.to + delta }, count, limits)
}

/** Visible whole-bar index range, clamped to the data. */
export function visibleIndices(view, count) {
  return { first: Math.max(0, Math.ceil(view.from - 0.5)), last: Math.min(count - 1, Math.floor(view.to + 0.5)) }
}

// --- Time lookups ------------------------------------------------------------------------------

/** Largest index whose time is at or before `time` (the candle containing it), or -1. */
export function floorIndex(times, time) {
  let lo = 0, hi = times.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (times[mid] <= time) lo = mid + 1
    else hi = mid
  }
  return lo - 1
}

/** Typical seconds between bars (median of recent gaps), for drawing beyond the data. */
export function typicalStep(times) {
  const gaps = []
  for (let i = Math.max(1, times.length - 60); i < times.length; i++) gaps.push(times[i] - times[i - 1])
  if (!gaps.length) return 60
  gaps.sort((a, b) => a - b)
  return gaps[gaps.length >> 1] || 60
}

/** A time (seconds) as a fractional logical index; beyond the data it extrapolates with the typical step. */
export function timeToLogical(times, time, step = typicalStep(times)) {
  const n = times.length
  if (!n) return 0
  if (time <= times[0]) return (time - times[0]) / step
  if (time >= times[n - 1]) return n - 1 + (time - times[n - 1]) / step
  const i = floorIndex(times, time)
  const gap = times[i + 1] - times[i]
  return i + (gap > 0 ? (time - times[i]) / gap : 0)
}

export function logicalToTime(times, logical, step = typicalStep(times)) {
  const n = times.length
  if (!n) return 0
  if (logical <= 0) return times[0] + logical * step
  if (logical >= n - 1) return times[n - 1] + (logical - (n - 1)) * step
  const i = Math.floor(logical)
  return times[i] + (logical - i) * (times[i + 1] - times[i])
}

// --- Time-axis ticks ---------------------------------------------------------------------------

/** How important the boundary between two bars is: a new year outranks a new month, a day, an hour, a minute. */
export function timeWeight(previous, time) {
  if (previous === undefined || previous === null) return 40
  const a = new Date(previous * 1000), b = new Date(time * 1000)
  if (a.getUTCFullYear() !== b.getUTCFullYear()) return 60
  if (a.getUTCMonth() !== b.getUTCMonth()) return 50
  if (a.getUTCDate() !== b.getUTCDate()) return 40
  const now = b.getUTCHours() * 60 + b.getUTCMinutes()
  const before = a.getUTCHours() * 60 + a.getUTCMinutes()
  const crossed = period => Math.floor(now / period) !== Math.floor(before / period)
  if (crossed(360)) return 34
  if (crossed(60)) return 32
  if (crossed(30)) return 25
  if (crossed(15)) return 22
  if (crossed(5)) return 20
  return 10
}

export function timeWeights(times) {
  const weights = new Uint8Array(times.length)
  for (let i = 0; i < times.length; i++) weights[i] = timeWeight(i ? times[i - 1] : null, times[i])
  return weights
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
const pad2 = n => String(n).padStart(2, '0')

/** The axis label for a bar, by the weight of its boundary (UTC, like the rest of the chart). */
export function tickLabel(time, weight) {
  const d = new Date(time * 1000)
  if (weight >= 60) return String(d.getUTCFullYear())
  if (weight >= 50) return MONTHS[d.getUTCMonth()]
  if (weight >= 40) return `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`
  return `${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}`
}

/** Choose the most important boundaries first, then fill in, keeping `spacing` pixels between labels. */
export function pickTicks(candidates, spacing) {
  const ordered = candidates.slice().sort((a, b) => b.weight - a.weight || a.index - b.index)
  const kept = []
  for (const item of ordered) {
    if (kept.every(other => Math.abs(other.x - item.x) >= spacing)) kept.push(item)
    if (kept.length > 60) break
  }
  return kept.sort((a, b) => a.x - b.x)
}

// --- Text --------------------------------------------------------------------------------------

export function pricePrecision(value) {
  const size = Math.abs(value)
  return size >= 1 || size === 0 ? 2 : size >= 0.01 ? 4 : 6
}

export function formatPrice(value, precision) {
  if (!Number.isFinite(value)) return '—'
  return value.toLocaleString('en-US', {
    minimumFractionDigits: precision ?? pricePrecision(value),
    maximumFractionDigits: precision ?? pricePrecision(value),
  })
}

export function formatVolume(value) {
  if (!Number.isFinite(value)) return '—'
  const size = Math.abs(value)
  if (size >= 1e9) return (value / 1e9).toFixed(2) + 'B'
  if (size >= 1e6) return (value / 1e6).toFixed(2) + 'M'
  if (size >= 1e4) return (value / 1e3).toFixed(1) + 'K'
  return Math.round(value).toLocaleString('en-US')
}

export function formatUtc(seconds) {
  return new Date(seconds * 1000).toISOString().replace('T', ' ').slice(0, 16) + ' UTC'
}

export function formatDuration(seconds) {
  const s = Math.abs(Math.round(seconds))
  const days = Math.floor(s / 86400), hours = Math.floor((s % 86400) / 3600), minutes = Math.floor((s % 3600) / 60)
  if (days) return `${days}d${hours ? ' ' + hours + 'h' : ''}`
  if (hours) return `${hours}h${minutes ? ' ' + minutes + 'm' : ''}`
  return `${minutes}m`
}

/** Spread overlapping axis tags apart (sorted by y), keeping them inside [top, bottom]. */
export function layoutTags(tags, top, bottom, height = 16) {
  const sorted = tags.slice().sort((a, b) => a.y - b.y)
  for (let i = 0; i < sorted.length; i++) {
    const min = i ? sorted[i - 1].ty + height : top + height / 2
    sorted[i].ty = Math.max(sorted[i].y, min)
  }
  for (let i = sorted.length - 1; i >= 0; i--) {
    const max = i < sorted.length - 1 ? sorted[i + 1].ty - height : bottom - height / 2
    sorted[i].ty = Math.min(sorted[i].ty, max)
  }
  return sorted
}
