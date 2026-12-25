/**
 * Pure data-shaping, live-quote enrichment, sorting, filtering, KPI summary,
 * and CSV export helpers for the Watchlists workstation view.
 */

import { marketDate } from './marketDays.js'

export const TAPE_BATCH_SIZE = 40

function finite(value) {
  if (value === null || value === undefined || value === '') return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

/** Split symbol list into deduplicated uppercase chunks sized for /api/stocks/tape. */
export function chunkSymbols(symbols, batchSize = TAPE_BATCH_SIZE) {
  const clean = [...new Set((Array.isArray(symbols) ? symbols : [])
    .map(s => String(s || '').trim().toUpperCase())
    .filter(Boolean))]
  const size = Math.max(1, Number(batchSize) || TAPE_BATCH_SIZE)
  const chunks = []
  for (let i = 0; i < clean.length; i += size) {
    chunks.push(clean.slice(i, i + size))
  }
  return chunks
}

const CHANGED = 'bullward-watchlists-changed'

/** Say that a saved watchlist changed, to every part of this page and to the other open windows. */
export function announceWatchlists(page = window) {
  page.dispatchEvent(new Event(CHANGED))
  try { page.localStorage.setItem(CHANGED, String(Date.now())) } catch { /* the other windows read it when they open again */ }
}

/** Call `changed` whenever a saved watchlist changed here or in another window. Returns the function that stops it. */
export function onWatchlists(changed, page = window) {
  const here = () => changed()
  const elsewhere = event => { if (event.key === CHANGED) changed() }
  page.addEventListener(CHANGED, here)
  page.addEventListener('storage', elsewhere)
  return () => {
    page.removeEventListener(CHANGED, here)
    page.removeEventListener('storage', elsewhere)
  }
}

/** The address that adds (PUT) or removes (DELETE) one ticker of a saved watchlist. */
export const watchlistSymbolUrl = (profile, list, symbol) =>
  `/api/profiles/${profile}/watchlists/${encodeURIComponent(list)}/symbols/${encodeURIComponent(symbol)}`

/** Whether a saved row carries holdings imported from a file, which would be lost with it. */
export const hasHoldings = row => Object.entries(row ?? {}).some(([key, value]) => key !== 'symbol' && value != null)

/**
 * The largest rises and falls since the previous close. Only tickers that traded on the latest trading date of all count:
 * the change of an older price is not today's.
 */
export function dayMovers(quotes, count = 5) {
  const usable = (Array.isArray(quotes) ? quotes : []).filter(row => finite(row?.percent) != null && finite(row?.time) != null)
  const latest = usable.map(row => marketDate(row.time)).sort().at(-1)
  const today = usable.filter(row => marketDate(row.time) === latest)
  const sorted = [...today].sort((a, b) => b.percent - a.percent || a.symbol.localeCompare(b.symbol))
  return {
    date: latest ?? null, traded: today.length,
    rises: sorted.filter(row => row.percent > 0).slice(0, count),
    falls: sorted.filter(row => row.percent < 0).reverse().slice(0, count),
  }
}

/**
 * Combine stored watchlist rows (tickers + optional CSV snapshot shares/price/value/basis/gain)
 * with live batched quotes from /api/stocks/tape.
 */
export function buildWatchlistRows(rows, liveQuotes = {}, { useLive = true } = {}) {
  const quoteMap = liveQuotes && typeof liveQuotes === 'object' ? liveQuotes : {}
  const preliminary = (Array.isArray(rows) ? rows : []).map(raw => {
    const symbol = String(raw?.symbol || '').trim().toUpperCase()
    const shares = finite(raw?.shares)
    const snapshotPrice = finite(raw?.price)
    const snapshotValue = finite(raw?.value)
    const snapshotGain = finite(raw?.gain)
    let basis = finite(raw?.basis)
    if (basis == null && snapshotValue != null && snapshotGain != null) {
      basis = snapshotValue - snapshotGain
    }
    const avgCost = shares && shares > 0 && basis != null ? basis / shares : null

    const quote = quoteMap[symbol] && typeof quoteMap[symbol] === 'object' ? quoteMap[symbol] : null
    const livePrice = finite(quote?.last)
    const previousClose = finite(quote?.previous)
    const dayChange = finite(quote?.change)
    const dayChangePct = finite(quote?.percent)
    const quoteSource = typeof quote?.source === 'string' ? quote.source : null
    const delayed = Boolean(quote?.delayed)
    const quoteTime = finite(quote?.time)

    const usingLivePrice = Boolean(useLive && livePrice != null && livePrice > 0)
    const effectivePrice = usingLivePrice ? livePrice : snapshotPrice
    const priceMode = usingLivePrice ? 'live' : (snapshotPrice != null ? 'csv' : null)

    const marketValue = (shares != null && effectivePrice != null)
      ? shares * effectivePrice
      : snapshotValue

    const dayDollarChange = (shares != null && dayChange != null)
      ? shares * dayChange
      : null

    let totalGain = snapshotGain
    if (usingLivePrice && marketValue != null && basis != null) {
      totalGain = marketValue - basis
    }
    const totalGainPct = (basis != null && basis > 0 && totalGain != null)
      ? (totalGain / basis) * 100
      : null

    return {
      symbol,
      shares,
      snapshotPrice,
      snapshotValue,
      snapshotGain,
      basis,
      avgCost,
      livePrice,
      previousClose,
      dayChange,
      dayChangePct,
      dayDollarChange,
      quoteSource,
      delayed,
      quoteTime,
      effectivePrice,
      priceMode,
      marketValue,
      totalGain,
      totalGainPct,
      weightPct: null,
    }
  }).filter(row => row.symbol)

  const totalValue = preliminary.reduce((sum, r) => sum + (r.marketValue != null && r.marketValue > 0 ? r.marketValue : 0), 0)
  return preliminary.map(row => ({
    ...row,
    weightPct: totalValue > 0 && row.marketValue != null && row.marketValue > 0
      ? (row.marketValue / totalValue) * 100
      : null,
  }))
}

/** Portfolio-level KPI summary for the active watchlist. */
export function summarizeWatchlist(rows) {
  const list = Array.isArray(rows) ? rows : []
  let totalValue = 0
  let totalBasis = 0
  let totalGain = 0
  let hasValue = false
  let hasBasis = false
  let hasGain = false
  let totalDayChange = 0
  let dayBaseline = 0
  let hasDayChange = false
  let heldCount = 0
  let liveCount = 0
  let gainers = 0
  let losers = 0
  let flat = 0
  const sources = new Set()

  let topHolding = null
  let bestDay = null
  let worstDay = null

  for (const r of list) {
    if (r.shares != null && r.shares > 0) heldCount++
    if (r.livePrice != null) {
      liveCount++
      if (r.quoteSource) sources.add(r.quoteSource)
    }
    if (r.marketValue != null) {
      totalValue += r.marketValue
      hasValue = true
      if (!topHolding || r.marketValue > topHolding.marketValue) {
        topHolding = { symbol: r.symbol, marketValue: r.marketValue, weightPct: r.weightPct }
      }
    }
    if (r.basis != null) {
      totalBasis += r.basis
      hasBasis = true
    }
    if (r.totalGain != null) {
      totalGain += r.totalGain
      hasGain = true
    }
    if (r.dayDollarChange != null) {
      totalDayChange += r.dayDollarChange
      hasDayChange = true
      if (r.previousClose != null && r.shares != null) {
        dayBaseline += r.previousClose * r.shares
      }
    }
    const moveMetric = r.dayChangePct != null ? r.dayChangePct : r.totalGainPct
    if (moveMetric != null) {
      if (moveMetric > 0.0001) gainers++
      else if (moveMetric < -0.0001) losers++
      else flat++
    }
    if (r.dayChangePct != null) {
      if (!bestDay || r.dayChangePct > bestDay.dayChangePct) {
        bestDay = { symbol: r.symbol, dayChangePct: r.dayChangePct }
      }
      if (!worstDay || r.dayChangePct < worstDay.dayChangePct) {
        worstDay = { symbol: r.symbol, dayChangePct: r.dayChangePct }
      }
    }
  }

  return {
    symbolCount: list.length,
    heldCount,
    liveCount,
    totalValue: hasValue ? totalValue : null,
    totalBasis: hasBasis ? totalBasis : null,
    totalGain: hasGain ? totalGain : null,
    totalGainPct: hasGain && hasBasis && totalBasis > 0 ? (totalGain / totalBasis) * 100 : null,
    totalDayChange: hasDayChange ? totalDayChange : null,
    totalDayChangePct: hasDayChange && dayBaseline > 0 ? (totalDayChange / dayBaseline) * 100 : null,
    gainers,
    losers,
    flat,
    topHolding,
    bestDay,
    worstDay,
    sources: [...sources],
  }
}

/** Filter and sort enriched watchlist rows with nulls always placed last. */
export function filterAndSortWatchlistRows(rows, {
  query = '',
  filter = 'all',
  sortKey = 'marketValue',
  sortDir = 'desc',
} = {}) {
  const needle = String(query || '').trim().toUpperCase()
  const filtered = (Array.isArray(rows) ? rows : []).filter(r => {
    if (needle && !r.symbol.includes(needle)) return false
    if (filter === 'gainers') {
      const m = r.dayChangePct != null ? r.dayChangePct : r.totalGain
      return m != null && m > 0
    }
    if (filter === 'losers') {
      const m = r.dayChangePct != null ? r.dayChangePct : r.totalGain
      return m != null && m < 0
    }
    if (filter === 'positions') return r.shares != null && r.shares > 0
    if (filter === 'watch_only') return r.shares == null || r.shares <= 0
    return true
  })

  const dir = sortDir === 'asc' ? 1 : -1
  return [...filtered].sort((a, b) => {
    const va = a[sortKey]
    const vb = b[sortKey]
    if (va == null && vb == null) return a.symbol.localeCompare(b.symbol)
    if (va == null) return 1
    if (vb == null) return -1
    if (typeof va === 'string' && typeof vb === 'string') {
      return va.localeCompare(vb) * dir
    }
    const diff = (Number(va) - Number(vb)) * dir
    return diff !== 0 ? diff : a.symbol.localeCompare(b.symbol)
  })
}

/** Serialize enriched watchlist rows to a clean CSV export string. */
export function watchlistToCsv(rows) {
  const header = ['Symbol', 'Shares', 'Price', 'Day Change %', 'Avg Cost', 'Value $', 'Weight %', 'Gain/Loss $', 'Return %']
  const fmt = (v, digits = 2) => (v == null || !Number.isFinite(Number(v)) ? '' : Number(v).toFixed(digits))
  const lines = [header.join(',')]
  for (const r of rows || []) {
    lines.push([
      r.symbol,
      r.shares == null ? '' : String(r.shares),
      fmt(r.effectivePrice),
      fmt(r.dayChangePct),
      fmt(r.avgCost),
      fmt(r.marketValue),
      fmt(r.weightPct),
      fmt(r.totalGain),
      fmt(r.totalGainPct),
    ].join(','))
  }
  return lines.join('\n')
}
