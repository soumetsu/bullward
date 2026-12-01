export const UP_COLOR = '#148574'
export const DOWN_COLOR = '#c85b4f'
export function indicatorColor(item) {
  if (item.id === 'short') return '#385bbc'
  if (item.id === 'long') return '#ad5920'
  if (item.type === 'ema') return '#8049a8'
  if (item.type === 'vwap') return '#087f82'
  if (item.type === 'rsi') return '#814261'
  if (item.component === 'Signal') return '#b46616'
  if (item.component === 'Histogram') return '#689488'
  return item.type === 'macd' ? '#3561a2' : '#7052a8'
}
export const utcTime = (timestamp) => new Date(timestamp).toISOString().slice(11, 16)
export const utcDate = (timestamp) => new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC',
}).format(new Date(timestamp))

export function recentLogicalRange(times, seconds) {
  const last = times.length - 1
  const cutoff = times[last] - seconds
  let start = 0
  let end = times.length
  while (start < end) {
    const middle = Math.floor((start + end) / 2)
    if (times[middle] <= cutoff) start = middle + 1
    else end = middle
  }
  // Pad a sparse view without revealing any candle before the cutoff.
  const from = start === 0 ? Math.min(-0.5, last - 4.5) : start - 0.5
  return { from, to: Math.max(last + 1.5, from + 6) }
}

export function toChartData(rows) {
  if (!Array.isArray(rows)) throw new Error('History must be a list of candles.')
  const candles = rows.map((row) => {
    const time = Date.parse(row.timestamp) / 1000
    if (!row.timestamp?.endsWith('Z') || !Number.isInteger(time) || time % 60 !== 0) throw new Error('Each candle must start on a UTC minute.')
    if (!['open', 'high', 'low', 'close'].every((key) => Number.isFinite(row[key])) ||
        (row.volume !== null && !Number.isFinite(row.volume))) throw new Error('Prices must be numeric. Volume must be numeric or null.')
    if (row.volume < 0 || row.low > Math.min(row.open, row.close) || row.high < Math.max(row.open, row.close)) throw new Error('History contains an invalid price range or volume.')
    return { ...row, time }
  }).sort((a, b) => a.time - b.time)
  if (candles.some((row, i) => i > 0 && row.time === candles[i - 1].time)) throw new Error('History contains duplicate timestamps.')
  return {
    candles,
    prices: candles.map(({ time, open, high, low, close }) => ({ time, open, high, low, close })),
    volumes: candles.map(({ time, open, close, volume }) => volume === null
      ? { time }
      : { time, value: volume, color: close >= open ? UP_COLOR : DOWN_COLOR }),
  }
}
