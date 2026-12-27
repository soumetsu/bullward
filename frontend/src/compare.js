// Pure helpers of the index comparison (ComparePanel.vue, CompareChart.vue). Every number comes from /api/compare or
// /api/live/compare.

export const RANGES = ['1D', '5D', '1M', '3M', '6M', 'YTD', '1Y']
export const INDEXES = [
  { symbol: 'SPY', name: 'S&P 500' },
  { symbol: 'QQQ', name: 'Nasdaq-100' },
  { symbol: 'DIA', name: 'Dow 30' },
  { symbol: 'IWM', name: 'Russell 2000' },
]
// A color belongs to a line, whatever else is shown. Light and dark steps, checked for color blindness in this order.
const COLORS = {
  main: ['#257de0', '#338ced'],
  SPY: ['#f47230', '#e76624'],
  QQQ: ['#00b894', '#00a888'],
  DIA: ['#f2a600', '#d28e05'],
  IWM: ['#ee7fac', '#e24d8b'],
  extra: ['#6a4ce2', '#9887ef'],
}
const TICKER = /^[A-Z][A-Z0-9.-]{0,11}$/

export const ticker = text => {
  const value = String(text ?? '').trim().toUpperCase()
  return TICKER.test(value) ? value : ''
}

export const isIndex = symbol => INDEXES.some(item => item.symbol === symbol)

export function lineColor(key, main, dark = false) {
  const name = key === main ? 'main' : isIndex(key) ? key : 'extra'
  return COLORS[name][dark ? 1 : 0]
}

// The chart's stock first, then the chosen indexes in their fixed order, then one more stock.
export function compareSymbols(main, indexes = [], extra = '') {
  return [...new Set([main, ...INDEXES.map(item => item.symbol).filter(item => indexes.includes(item)), extra].map(ticker).filter(Boolean))]
}

const number = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: 'exceptZero' })
export const percent = value => Number.isFinite(value) ? number.format(value) + '%' : '—'
export const points = value => Number.isFinite(value) ? number.format(value) + ' pts' : '—'
const dollars = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' })
/** "+12.50% (+$1,250.00)": what the holdings gained since they were bought. */
export const gainText = gain => gain ? `${percent(gain.percent)} (${dollars.format(gain.amount)})` : ''
export const tone = value => value > 0 ? 'gain' : value < 0 ? 'loss' : ''

// [the part that only assumes today's holdings, the recorded rest]. They share the first value after `until`.
export function splitAssumed(line, until) {
  if (!until) return [[], line]
  const first = line.findIndex(([at]) => at >= until)
  return first < 0 || first >= line.length - 1 ? [line, []] : [line.slice(0, first + 1), line.slice(first)]
}

// Line data for the chart: whole seconds, strictly rising.
export function lineData(line) {
  const out = []
  for (const [at, value] of line) {
    const time = Math.floor(at / 1000)
    if (Number.isFinite(value) && !(out.at(-1)?.time >= time)) out.push({ time, value })
  }
  return out
}

// The newest value at or before a moment, or null before the line starts.
export function valueAt(line, at) {
  let found = null
  for (const [time, value] of line) {
    if (time > at) break
    found = value
  }
  return found
}

const day = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric' })
const year = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric' })
const clock = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' })
export const dayText = at => day.format(at)
export const momentText = (at, interval) => interval === '1d' ? year.format(at) : `${day.format(at)}, ${clock.format(at)} ET`
// Labels of the time axis, by Lightweight Charts' tick kind: 0 year, 1 month, 2 day, 3 and 4 time.
export function tickText(seconds, kind) {
  const at = seconds * 1000
  if (kind === 0) return new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric' }).format(at)
  if (kind === 1) return new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short' }).format(at)
  return kind === 2 ? day.format(at) : clock.format(at)
}

// "2.10 points ahead of the S&P 500": the portfolio against its first index, over the same days.
export function lead(lines = []) {
  const index = lines.find(line => line.key !== 'portfolio' && Number.isFinite(line.versus))
  if (!index) return ''
  const name = 'the ' + (INDEXES.find(item => item.symbol === index.key)?.name ?? index.key)
  const size = Math.abs(index.versus).toFixed(2)
  if (size === '0.00') return `level with ${name}`
  return `${size} points ${index.versus > 0 ? 'ahead of' : 'behind'} ${name}`
}

export function readChoices(storage, key) {
  let saved = null
  try { saved = JSON.parse(storage?.getItem(key)) } catch { /* unreadable: start fresh */ }
  return {
    range: RANGES.includes(saved?.range) ? saved.range : '3M',
    indexes: Array.isArray(saved?.indexes) ? saved.indexes.filter(isIndex) : ['SPY'],
    extra: ticker(saved?.extra),
    book: typeof saved?.book === 'string' ? saved.book : 'all',
  }
}
