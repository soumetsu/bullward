/**
 * Ticker tape helpers: which symbols to show and how each entry reads.
 * Kept pure so node tests cover them without a browser.
 */

import { STOCK_SYMBOL_PATTERN } from './routes.js'

export const TAPE_DEFAULT_SYMBOLS = Object.freeze([
  'SPY', 'QQQ', 'DIA', 'IWM', 'AAPL', 'MSFT', 'NVDA', 'AMZN', 'GOOGL', 'META', 'TSLA', 'AMD', 'AVGO', 'JPM',
])
export const TAPE_MAX_SYMBOLS = 40
export const TAPE_POLL_MS = 5000
export const TAPE_SECONDS_PER_ITEM = 4.5

/** Defaults first, then the portfolio's stock holdings; deduplicated, validated, capped. */
export function tapeSymbols(holdings = [], defaults = TAPE_DEFAULT_SYMBOLS) {
  const held = (Array.isArray(holdings) ? holdings : [])
    .filter(item => item && item.instrument !== 'OPTION')
    .map(item => String(item.symbol ?? '').trim().toUpperCase())
  return [...new Set([...defaults, ...held])]
    .filter(symbol => STOCK_SYMBOL_PATTERN.test(symbol))
    .slice(0, TAPE_MAX_SYMBOLS)
}

function finite(value) {
  return typeof value === 'number' && Number.isFinite(value)
}

/** Display fields for one tape entry; direction drives the up/down colour and arrow. */
export function tapeEntry(item) {
  const last = finite(item?.last) ? item.last : null
  const change = finite(item?.change) ? item.change : null
  const percent = finite(item?.percent) ? item.percent : null
  const direction = change == null || change === 0 ? 'flat' : change > 0 ? 'up' : 'down'
  const digits = last != null && last < 1 ? 4 : 2
  return {
    symbol: item?.symbol ?? '',
    price: last == null ? '—' : last.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits }),
    change: change == null ? '' : `${change > 0 ? '+' : change < 0 ? '−' : ''}${Math.abs(change).toFixed(2)}`,
    percent: percent == null ? '' : `${percent > 0 ? '+' : percent < 0 ? '−' : ''}${Math.abs(percent).toFixed(2)}%`,
    arrow: direction === 'up' ? '▲' : direction === 'down' ? '▼' : '■',
    direction,
    delayed: Boolean(item?.delayed),
  }
}

/** Short source label for the tape badge: Schwab, Webull, mixed, or delayed. */
export function tapeSource(items = []) {
  if (!items.length) return 'No quotes'
  const sources = new Set(items.map(item => item.source))
  const label = sources.size > 1 ? 'Schwab + Webull' : sources.has('schwab') ? 'Schwab' : 'Webull'
  return items.some(item => item.delayed) ? `${label} · delayed` : label
}

// Prompt 87 (G19): after a failed refresh the retained rows are labeled stale with their age, never shown as live.
export function staleLabel(lastSuccessMs, nowMs = Date.now()) {
  if (!Number.isFinite(lastSuccessMs) || lastSuccessMs <= 0) return 'Stale'
  const seconds = Math.max(0, Math.round((nowMs - lastSuccessMs) / 1000))
  if (seconds < 60) return `Stale · ${seconds}s`
  const minutes = Math.floor(seconds / 60)
  return minutes < 60 ? `Stale · ${minutes}m` : `Stale · ${Math.floor(minutes / 60)}h ${minutes % 60}m`
}
