// Drawing tools: the stored shape (times in UTC seconds and prices, so a drawing survives interval changes),
// hit testing in screen space and browser persistence per ticker.

export const DRAWING_TOOLS = {
  hline: { label: 'Line', title: 'Horizontal line', points: 1 },
  trend: { label: 'Trend', title: 'Trend line', points: 2 },
  rect: { label: 'Box', title: 'Price and time box', points: 2 },
  fib: { label: 'Fib', title: 'Fibonacci retracement', points: 2 },
  measure: { label: 'Measure', title: 'Measure price, percent and time (not saved)', points: 2 },
}
export const FIB_LEVELS = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1]
export const DRAWING_COLORS = ['#2f7de1', '#d68a1c', '#9c5fd0', '#148574', '#c85b4f']
const MAX_DRAWINGS = 200

/** Level 1 sits at the first point and level 0 at the second, as traders draw a retracement from swing to swing. */
export function fibLevels(first, second) {
  return FIB_LEVELS.map(ratio => ({ ratio, price: Number((second - (second - first) * ratio).toFixed(10)) }))
}

export function distanceToSegment(px, py, x1, y1, x2, y2) {
  const dx = x2 - x1, dy = y2 - y1
  const length = dx * dx + dy * dy
  const t = length ? Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / length)) : 0
  return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
}

export function measureText(first, second, { bars, seconds }) {
  const change = second.price - first.price
  const percent = first.price ? (change / first.price) * 100 : 0
  return { change, percent, bars, seconds }
}

/**
 * Which part of a drawing is under (x, y): a handle ('p0', 'p1') or the body. `screen` holds the points already
 * converted to pixels; `width` is the plot width for full-width lines.
 */
export function hitDrawing(drawing, screen, x, y, width, tolerance = 6) {
  const [a, b] = screen
  for (let i = 0; i < screen.length; i++) {
    if (drawing.type !== 'hline' && Math.hypot(x - screen[i].x, y - screen[i].y) <= tolerance + 2) return 'p' + i
  }
  if (drawing.type === 'hline') return Math.abs(y - a.y) <= tolerance && x >= 0 && x <= width ? 'body' : null
  if (drawing.type === 'trend') return distanceToSegment(x, y, a.x, a.y, b.x, b.y) <= tolerance ? 'body' : null
  const left = Math.min(a.x, b.x), right = Math.max(a.x, b.x)
  const top = Math.min(a.y, b.y), bottom = Math.max(a.y, b.y)
  if (drawing.type === 'rect') {
    return x >= left - tolerance && x <= right + tolerance && y >= top - tolerance && y <= bottom + tolerance ? 'body' : null
  }
  if (drawing.type === 'fib') return x >= left && x <= right && y >= top - tolerance && y <= bottom + tolerance ? 'body' : null
  return null
}

const finite = value => typeof value === 'number' && Number.isFinite(value)

/** Only well-formed drawings of known tools survive a load, so a damaged entry cannot break the chart. */
export function cleanDrawings(list) {
  if (!Array.isArray(list)) return []
  return list.filter(item => item && DRAWING_TOOLS[item.type] && item.type !== 'measure' &&
    Array.isArray(item.points) && item.points.length === DRAWING_TOOLS[item.type].points &&
    item.points.every(p => p && finite(p.time) && finite(p.price)))
    .slice(0, MAX_DRAWINGS)
    .map(item => ({
      id: String(item.id || Math.random().toString(36).slice(2)),
      type: item.type,
      color: typeof item.color === 'string' && /^#[0-9a-f]{6}$/i.test(item.color) ? item.color : DRAWING_COLORS[0],
      points: item.points.map(p => ({ time: p.time, price: p.price })),
    }))
}

export const drawingStorageKey = key => 'bullward-drawings:' + String(key).toUpperCase()

export function loadDrawings(storage, key) {
  if (!key) return []
  try { return cleanDrawings(JSON.parse(storage.getItem(drawingStorageKey(key)) || '[]')) } catch { return [] }
}

export function saveDrawings(storage, key, list) {
  if (!key) return
  const clean = cleanDrawings(list)
  try {
    if (clean.length) storage.setItem(drawingStorageKey(key), JSON.stringify(clean))
    else storage.removeItem(drawingStorageKey(key))
  } catch { /* storage full or blocked: drawings stay for this page only */ }
}
