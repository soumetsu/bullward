import { requestJson } from './api.js'
import { normalizeStockSummary, parseFiniteNumber } from './orderTicket.js'
import { TRADING_SESSIONS } from './routes.js'

export const sessionIcons = { PRE: '☀︎', ATH: '◒', OVN: '☾' }
export function sessionSummary(quote, market) {
  const summary = normalizeStockSummary(quote)
  if (market === 'RTH' || !summary?.hasPrevious || !sessionIcons[quote.session]) return null
  return { ...summary, label: TRADING_SESSIONS[quote.session], icon: sessionIcons[quote.session] }
}

// A running workstation can serve the older tape until the next engine restart.
// Pair its later trade with the inspector's regular snapshot only outside regular hours.
const clock = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', hourCycle: 'h23', hour: '2-digit', minute: '2-digit',
})
function minutes(time) {
  const [hour, minute] = clock.format(time).split(':').map(Number)
  return hour * 60 + minute
}
export function tapeTrade(quote, trade, market) {
  if (!market || market === 'RTH' || !quote?.previous || trade?.source !== 'schwab' ||
      !(trade.last > 0 && trade.time > quote.time + 60000) || trade.last === quote.price) return null
  const minute = minutes(trade.time)
  const session = minute >= 1200 || minute < 240 ? 'OVN' : minute < 570 ? 'PRE' : minute >= 960 ? 'ATH' : null
  return session && { session, price: trade.last, previous: quote.price, time: trade.time,
    delayed: trade.delayed, source: trade.source }
}

export async function loadDetails(symbol, paper, market, signal) {
  const details = await requestJson('/api/stocks/details?' + new URLSearchParams({ symbol, paper }), { signal })
  if (!details.sessions && !paper && market && market !== 'RTH' && details.quote?.previous) {
    const tape = await requestJson('/api/stocks/tape?symbols=' + encodeURIComponent(symbol), { signal }).catch(() => null)
    details.quote.extended = tapeTrade(details.quote, tape?.items[0], market)
  }
  return details
}

export async function loadQuotes(rows, market, signal) {
  const symbols = rows.map(r => r.code).join(',')
  const query = new URLSearchParams({ symbols, viewer: true })
  let result
  try {
    result = await requestJson('/api/stocks/tape?' + query, { signal })
  } catch (error) {
    // Stock-only servers reject a mixed batch. Keep the portfolio's contract marks.
    if (error.status !== 422 || !rows.some(row => row.option)) throw error
    const stocks = rows.filter(row => !row.option)
    return stocks.length ? loadQuotes(stocks, market, signal) : []
  }
  if (result.viewer) return result.items
  const items = []
  for (const row of rows) {
    if (row.option || signal.aborted) continue
    const symbol = row.code
    const trade = result.items.find(item => item.symbol === symbol)
    const details = await requestJson('/api/stocks/details?symbol=' + encodeURIComponent(symbol), { signal }).catch(() => null)
    const quote = details?.quote
    items.push({ symbol, name: details?.name, ...quote, extended: tapeTrade(quote, trade, market) })
  }
  return items
}

export function positionRow(row, quote, range, market) {
  const extended = sessionSummary(quote?.extended, market)
  const regular = normalizeStockSummary(quote && { ...quote, previous: quote[range] ?? (range === 'Day' ? quote.previous : null) })
  const total = range === 'Total P&L'
  const gain = parseFiniteNumber(row.gain)
  const basis = parseFiniteNumber(row.basis)
  const moving = range === 'Extended' ? extended : regular
  const price = total ? gain : moving?.price ?? (range === 'Extended' ? null : parseFiniteNumber(row.price))
  const percent = total ? (basis > 0 && gain != null ? gain / basis * 100 : null) : moving?.changePercent
  return { ...row, extended, regular, price, percent, gain, total, name: quote?.name,
    points: range === 'Day' && regular && quote?.points?.length >= 2 ? [...quote.points, regular.price] : null }
}

/** The day and 52-week range bars of a quote. A price outside a range widens it, and the year always contains the day. */
export function rangeBars(quote, price) {
  const bars = []
  let low = price, high = price
  for (const [key, label] of [['day', 'Day range'], ['year', '52-week range']]) {
    const pair = quote?.ranges?.[key]
    if (!(price > 0) || !Array.isArray(pair) || !(pair[0] > 0) || !(pair[1] >= pair[0])) continue
    low = Math.min(low, pair[0])
    high = Math.max(high, pair[1])
    bars.push({ key, label, low, high, at: high > low ? (price - low) / (high - low) * 100 : 50 })
  }
  return bars
}

export function sparkline(points, base) {
  const low = Math.min(...points, base)
  const high = Math.max(...points, base)
  const y = n => high === low ? 15 : 28 - 26 * (n - low) / (high - low)
  return { line: points.map((n, i) => (i * 66 / (points.length - 1)).toFixed(2) + ',' + y(n).toFixed(2)).join(' '),
    baseline: y(base), last: y(points.at(-1)) }
}
