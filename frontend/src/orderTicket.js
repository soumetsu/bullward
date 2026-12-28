import { contractLabel, contractParts } from './contractLabel.js'
import { ORDER_HOURS } from './orderHours.js'

const USD_UNSIGNED = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

const USD_SIGNED = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  signDisplay: 'exceptZero',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

const PCT_SIGNED = new Intl.NumberFormat('en-US', {
  style: 'percent',
  signDisplay: 'exceptZero',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

const PCT_UNSIGNED = new Intl.NumberFormat('en-US', {
  style: 'percent',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

const EASTERN_DATE_KEY = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'America/New_York',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
})

const EASTERN_TIME_FMT = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York',
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: 'numeric',
  minute: '2-digit',
  second: '2-digit',
  timeZoneName: 'short',
})

export function parseFiniteNumber(value) {
  if (value === null || value === undefined || value === '') return null
  const num = Number(value)
  return Number.isFinite(num) ? num : null
}

export function easternDateKey(value = new Date()) {
  const date = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return EASTERN_DATE_KEY.format(date)
}

export function isSameEasternDay(submittedAt, todayKey) {
  if (!todayKey || !submittedAt) return false
  return easternDateKey(submittedAt) === todayKey
}

export function nextRovingTabIndex(currentIndex, key, count) {
  if (!Number.isInteger(count) || count <= 0) return null
  if (key === 'ArrowRight') return (currentIndex + 1) % count
  if (key === 'ArrowLeft') return (currentIndex - 1 + count) % count
  if (key === 'Home') return 0
  if (key === 'End') return count - 1
  return null
}

export function formatMoney(value, { signed = false, fallback = '—' } = {}) {
  const num = parseFiniteNumber(value)
  if (num === null) return fallback
  const normalized = Object.is(num, -0) || Math.abs(num) < 0.005 ? 0 : num
  return (signed ? USD_SIGNED : USD_UNSIGNED).format(normalized)
}

export function formatPrice(value, { fallback = '—' } = {}) {
  const num = parseFiniteNumber(value)
  if (num === null) return fallback
  const normalized = Object.is(num, -0) || Math.abs(num) < 1e-9 ? 0 : num
  const abs = Math.abs(normalized)
  const maxFractionDigits = abs > 0 && abs < 1 ? 4 : 6
  return normalized.toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: maxFractionDigits,
  })
}

export function formatPercent(value, { signed = true, fallback = '—' } = {}) {
  const num = parseFiniteNumber(value)
  if (num === null) return fallback
  const normalized = Object.is(num, -0) || Math.abs(num) < 1e-9 ? 0 : num
  return (signed ? PCT_SIGNED : PCT_UNSIGNED).format(normalized / 100)
}

export function formatQty(value, { fallback = '—' } = {}) {
  const num = parseFiniteNumber(value)
  if (num === null) return fallback
  return num.toLocaleString('en-US', { maximumFractionDigits: 4 })
}

export function formatQuoteSize(value) {
  const num = parseFiniteNumber(value)
  if (num === null || num <= 0) return null
  return Math.round(num).toLocaleString('en-US')
}

export function formatQuoteSource(source, { delayed = false, paper = false } = {}) {
  if (typeof source !== 'string') return null
  const normalized = source.trim().toLowerCase()
  if (!normalized) return null
  if (normalized === 'schwab') return delayed ? 'Schwab' : 'Schwab real-time'
  if (normalized === 'webull') return paper ? 'Webull PaperTrade' : 'Webull'
  return source.trim()
}

export function formatQuoteAge(quoteTimeMs, nowMs = Date.now(), {
  regularSession = false,
  staleThresholdSeconds = 5,
} = {}) {
  const ts = parseFiniteNumber(quoteTimeMs)
  const now = parseFiniteNumber(nowMs)
  if (ts === null || ts <= 0 || now === null) return null
  const ageSeconds = Math.max(0, Math.floor((now - ts) / 1000))
  let text
  if (ageSeconds < 60) {
    text = `${ageSeconds}s ago`
  } else if (ageSeconds < 3600) {
    const mins = Math.floor(ageSeconds / 60)
    const secs = ageSeconds % 60
    text = secs > 0 ? `${mins}m ${secs}s ago` : `${mins}m ago`
  } else {
    const hrs = Math.floor(ageSeconds / 3600)
    const mins = Math.floor((ageSeconds % 3600) / 60)
    text = mins > 0 ? `${hrs}h ${mins}m ago` : `${hrs}h ago`
  }
  const isStale = Boolean(regularSession) && ageSeconds > staleThresholdSeconds
  return { ageSeconds, text, isStale }
}

export function formatUtcTimestamp(value) {
  if (!value) return '—'
  return String(value)
    .replace('T', ' ')
    .replace(/(?:\.0+)?(?:Z|\+00:00)$/, ' UTC')
}

export function toneForNumber(value) {
  const num = parseFiniteNumber(value)
  if (num === null || num === 0) return 'flat'
  return num > 0 ? 'positive' : 'negative'
}

export function formatSpread(bid, ask, { spread = null, spreadBps = null } = {}) {
  const b = parseFiniteNumber(bid)
  const a = parseFiniteNumber(ask)
  if (b === null || a === null || b <= 0 || a <= 0 || a < b) return null
  const rawSpread = parseFiniteNumber(spread)
  const computedSpread = a - b
  const rawDollar = rawSpread !== null && rawSpread >= 0 ? rawSpread : computedSpread
  const dollarSpread = Math.abs(rawDollar) < 1e-9 ? 0 : rawDollar
  const mid = (a + b) / 2
  const rawBps = parseFiniteNumber(spreadBps)
  const computedBps = mid > 0 ? (dollarSpread / mid) * 10000 : null
  const chosenBps = rawBps !== null && rawBps >= 0 ? rawBps : computedBps
  let bps = null
  if (chosenBps !== null && Number.isFinite(chosenBps)) {
    const rounded = Number(chosenBps.toFixed(1))
    bps = Math.abs(rounded) === 0 ? 0 : rounded
  }
  const centsText = dollarSpread < 1
    ? `${(dollarSpread * 100).toFixed(dollarSpread * 100 >= 10 || Number.isInteger(Math.round(dollarSpread * 10000) / 100) ? 0 : 1)}¢`
    : formatPrice(dollarSpread)
  const dollarText = formatPrice(dollarSpread)
  const bpsText = bps !== null ? `${bps.toFixed(1)} bps` : '—'
  return {
    spread: dollarSpread,
    bps,
    centsText,
    dollarText,
    bpsText,
  }
}

export function buildQuoteStrip({
  symbol = '',
  quote = null,
  stockQuote = null,
  nowMs = Date.now(),
  regularSession = false,
} = {}) {
  // Only the recorded paper/replay trade is executable for simulated fills.
  // Never present an external stockQuote.price or stockQuote.last as the recorded Last trade.
  const last = parseFiniteNumber(quote?.price)
  const hasRecordedLast = last !== null
  const explicitL1Last = parseFiniteNumber(stockQuote?.last)
  const externalPrice = explicitL1Last ?? parseFiniteNumber(stockQuote?.price)
  const referencePrice = !hasRecordedLast && externalPrice !== null ? externalPrice : null
  const previous = parseFiniteNumber(stockQuote?.previous)
  const hasValidPrevious = previous !== null && previous > 0

  const rawBid = parseFiniteNumber(quote?.bid ?? stockQuote?.bid)
  const rawAsk = parseFiniteNumber(quote?.ask ?? stockQuote?.ask)
  const bid = rawBid !== null && rawBid > 0 ? rawBid : null
  const ask = rawAsk !== null && rawAsk > 0 ? rawAsk : null
  const rawBidSize = parseFiniteNumber(quote?.bid_size ?? stockQuote?.bid_size)
  const rawAskSize = parseFiniteNumber(quote?.ask_size ?? stockQuote?.ask_size)
  const bidSize = rawBidSize !== null && rawBidSize > 0 ? Math.round(rawBidSize) : null
  const askSize = rawAskSize !== null && rawAskSize > 0 ? Math.round(rawAskSize) : null
  const bidSizeText = formatQuoteSize(bidSize)
  const askSizeText = formatQuoteSize(askSize)
  const isCrossed = bid !== null && ask !== null && ask < bid

  let changeAmount = null
  let changePercent = null
  if (hasRecordedLast && hasValidPrevious) {
    changeAmount = last - previous
    changePercent = (100 * changeAmount) / previous
  }

  let referenceChangeAmount = null
  let referenceChangePercent = null
  if (referencePrice !== null && hasValidPrevious) {
    referenceChangeAmount = referencePrice - previous
    referenceChangePercent = (100 * referenceChangeAmount) / previous
  }

  const spreadInfo = formatSpread(bid, ask, {
    spread: quote?.spread ?? stockQuote?.spread,
    spreadBps: quote?.spread_bps ?? stockQuote?.spread_bps,
  })

  const delayed = Boolean(stockQuote?.delayed)
  const sourceLabel = formatQuoteSource(stockQuote?.source, { delayed })
  const quoteTimeMs = parseFiniteNumber(stockQuote?.quote_time_ms)
  const recvTsMs = parseFiniteNumber(stockQuote?.recv_ts_ms)
  const age = formatQuoteAge(quoteTimeMs, nowMs, { regularSession })

  const sourceMs = parseFiniteNumber(quote?.source_time_ms)
  const timestampUtc = sourceMs !== null && sourceMs > 0
    ? formatUtcTimestamp(new Date(sourceMs).toISOString())
    : quote?.received_at_utc
      ? formatUtcTimestamp(quote.received_at_utc)
      : null

  const bidText = bid !== null ? formatPrice(bid) : '—'
  const askText = ask !== null ? formatPrice(ask) : '—'
  const bidDisplay = bid !== null ? (bidSizeText ? `${bidText} × ${bidSizeText}` : bidText) : '—'
  const askDisplay = ask !== null ? (askSizeText ? `${askText} × ${askSizeText}` : askText) : '—'

  const l1Last = explicitL1Last
  const l1LastText = l1Last !== null ? formatMoney(l1Last) : null
  const hasNbbo = bid !== null && ask !== null && !isCrossed
  const hasL1Meta = Boolean(sourceLabel || delayed || age || bid !== null || ask !== null || l1Last !== null)

  return {
    symbol: String(symbol || '').toUpperCase(),
    hasRecordedLast,
    last,
    lastText: hasRecordedLast ? formatMoney(last) : 'Quote unavailable',
    l1Last,
    l1LastText,
    referencePrice,
    referenceLabel: referencePrice !== null ? 'Reference (not the fill price)' : null,
    referenceText: referencePrice !== null ? formatMoney(referencePrice) : null,
    referenceChangeText: referenceChangeAmount !== null && referenceChangePercent !== null
      ? `${formatMoney(referenceChangeAmount, { signed: true })} (${formatPercent(referenceChangePercent)})`
      : null,
    referenceChangeTone: toneForNumber(referenceChangeAmount),
    bid,
    bidText,
    bidSize,
    bidSizeText,
    bidDisplay,
    ask,
    askText,
    askSize,
    askSizeText,
    askDisplay,
    isCrossed,
    hasNbbo,
    hasL1Meta,
    spread: spreadInfo,
    spreadText: spreadInfo ? `${spreadInfo.dollarText} (${spreadInfo.bpsText})` : '—',
    delayed,
    source: typeof stockQuote?.source === 'string' ? stockQuote.source.trim().toLowerCase() : null,
    sourceLabel,
    quoteTimeMs,
    recvTsMs,
    age,
    ageText: age ? age.text : null,
    ageStale: Boolean(age?.isStale),
    changeAmount,
    changePercent,
    changeText: changeAmount !== null && changePercent !== null
      ? `${formatMoney(changeAmount, { signed: true })} (${formatPercent(changePercent)})`
      : null,
    changeTone: toneForNumber(changeAmount),
    timestampUtc,
  }
}

export function normalizeStockSummary(quote, { paper = false } = {}) {
  if (!quote || typeof quote !== 'object') return null
  const price = parseFiniteNumber(quote.price ?? quote.last)
  if (price === null) return null
  const previous = parseFiniteNumber(quote.previous)
  const hasPrevious = previous !== null && previous > 0
  const change = hasPrevious ? price - previous : null
  const changePercent = hasPrevious && change !== null ? (100 * change) / previous : null
  const delayed = Boolean(quote.delayed)
  const sourceLabel = formatQuoteSource(quote.source, { delayed, paper }) ?? (paper ? 'Webull PaperTrade' : 'Webull')

  let timeText = null
  const rawTime = quote.time ?? parseFiniteNumber(quote.quote_time_ms)
  if (rawTime !== null && rawTime !== undefined && rawTime !== '') {
    const numericTime = parseFiniteNumber(rawTime)
    const parsedDate = new Date(numericTime !== null ? numericTime : rawTime)
    if (!Number.isNaN(parsedDate.getTime())) {
      timeText = EASTERN_TIME_FMT.format(parsedDate)
    }
  }

  return {
    price,
    priceText: formatMoney(price),
    previous: hasPrevious ? previous : null,
    previousText: hasPrevious ? formatMoney(previous) : null,
    hasPrevious,
    change,
    changePercent,
    changeText: change !== null && changePercent !== null
      ? `${formatMoney(change, { signed: true })} (${formatPercent(changePercent)})`
      : null,
    changeTone: toneForNumber(change),
    delayed,
    sourceLabel,
    timeText,
  }
}

/** A price as a ticket takes it: two decimals, more only when the price has them. */
function ticketPrice(value) {
  return value.toFixed(4).replace(/(\.\d\d)0{1,2}$/, '$1')
}

/**
 * The middle of bid and ask on a step the price may have, rounded in favour of the order: down for a buy, up for a sell.
 * A contract that is quoted in nickels or dimes takes no single cents.
 */
export function midPrice(bid, ask, { side = 'buy', option = false } = {}) {
  const low = Math.round((parseFiniteNumber(bid) ?? 0) * 1e4), high = Math.round((parseFiniteNumber(ask) ?? 0) * 1e4)
  if (low <= 0 || high < low) return null
  const middle = (low + high) / 2, whole = step => low % step === 0 && high % step === 0
  const step = option ? (middle >= 30000 && whole(1000) ? 1000 : whole(500) ? 500 : 100) : middle >= 10000 ? 100 : 1
  return (String(side).toLowerCase() === 'sell' ? Math.ceil(middle / step) : Math.floor(middle / step)) * step / 1e4
}

/** Bid, mid and ask for a ticket's price field. `price` is null while that one is not quoted, and for all of a crossed quote. */
export function pricePicks(bid, ask, choice) {
  const low = parseFiniteNumber(bid), high = parseFiniteNumber(ask), crossed = low > 0 && high > 0 && high < low
  const quoted = number => number > 0 && !crossed ? number : null
  return [['bid', 'Bid', quoted(low)], ['mid', 'Mid', midPrice(bid, ask, choice)], ['ask', 'Ask', quoted(high)]]
    .map(([key, label, price]) => ({ key, label, price: price > 0 ? ticketPrice(price) : null }))
}

/** Shares of one ticker in this paper account and in all of them. `account` is the ticket's own, newer reading of this one. */
export function sharesHeld(portfolios, book, symbol, account = null) {
  const count = portfolio => (portfolio.position_details ?? [])
    .filter(item => item.instrument !== 'OPTION' && item.symbol === symbol)
    .reduce((sum, item) => sum + (parseFiniteNumber(item.shares) ?? 0), 0)
  const own = portfolios.find(item => item.id === book)
  const here = account?.symbol === symbol ? parseFiniteNumber(account.shares) ?? 0 : own ? count(own) : 0
  const total = portfolios.reduce((sum, item) => sum + (item.id === book ? 0 : count(item)), here)
  return { here, total, accounts: portfolios.length }
}

export function quantityValidationMessage(quantity) {
  const parsed = parseFiniteNumber(quantity)
  if (parsed === null) return 'Enter a whole number of shares (at least 1).'
  if (!Number.isInteger(parsed)) return 'Fractional shares are not supported; enter a whole number.'
  if (parsed < 1) return 'Enter at least 1 share.'
  return null
}

export function estimateOrderTicket({
  side = 'buy',
  action = null,
  orderType = 'market',
  quantity = 1,
  limitOrStopPrice = '',
  quotePrice = null,
  cash = null,
  currentShares = 0,
  locked = false,
  finished = false,
  useQuote = true,
  hasQuote = false,
} = {}) {
  const effectiveAction = action || side
  const isBuy = effectiveAction === 'buy'
  const isClose = effectiveAction === 'close'
  const isConditional = orderType !== 'market'

  const owned = Math.max(0, parseFiniteNumber(currentShares) ?? 0)
  const parsedQty = parseFiniteNumber(quantity)
  const qtyHint = isClose ? null : quantityValidationMessage(quantity)
  const validQty = isClose ? true : qtyHint === null
  const effectiveQty = isClose ? owned : (validQty ? parsedQty : 0)

  const trigger = parseFiniteNumber(limitOrStopPrice)
  const validTrigger = !isConditional || (trigger !== null && trigger > 0 && trigger <= 999999999)

  const livePrice = parseFiniteNumber(quotePrice)
  const refPrice = isConditional ? (validTrigger ? trigger : null) : livePrice
  const estimatedTotal = refPrice !== null && effectiveQty > 0 ? refPrice * effectiveQty : null

  const availableCash = parseFiniteNumber(cash)
  let cashAfterFill = null
  if (availableCash !== null && estimatedTotal !== null) {
    cashAfterFill = isBuy ? availableCash - estimatedTotal : availableCash + estimatedTotal
  } else if (availableCash !== null && isClose && owned === 0) {
    cashAfterFill = availableCash
  }

  let positionAfterFill = owned
  if (isClose) {
    positionAfterFill = 0
  } else if (validQty) {
    positionAfterFill = isBuy ? owned + effectiveQty : Math.max(0, owned - effectiveQty)
  }

  const canStage = !locked
    && !(isConditional && (!validTrigger || finished))
    && !(useQuote && !hasQuote)
    && (isClose || validQty)

  const insufficientCash = isBuy && availableCash !== null && estimatedTotal !== null && estimatedTotal > availableCash
  const exceedsOwned = effectiveAction === 'sell' && validQty && effectiveQty > owned

  return {
    action: effectiveAction,
    isBuy,
    isClose,
    isConditional,
    effectiveQty,
    validQty,
    qtyHint,
    validTrigger,
    refPrice,
    estimatedLabel: isBuy ? 'Est. cost' : 'Est. proceeds',
    estimatedTotal,
    estimatedText: estimatedTotal !== null
      ? formatMoney(estimatedTotal)
      : (isClose && owned === 0 ? formatMoney(0) : isConditional ? 'Enter price' : 'Next trade'),
    cash: availableCash,
    cashText: formatMoney(availableCash),
    cashAfterFill,
    cashAfterText: cashAfterFill !== null ? formatMoney(cashAfterFill) : '—',
    currentShares: owned,
    positionAfterFill,
    positionDeltaText: `${formatQty(owned)} -> ${formatQty(positionAfterFill)} sh`,
    canStage,
    insufficientCash,
    exceedsOwned,
  }
}

export function buildReviewSummary({
  symbol = '',
  action = 'buy',
  orderType = 'market',
  quantity = 1,
  triggerPrice = null,
  useQuote = true,
  quotePrice = null,
  estimate = null,
  hours = '',
  waits = false,
} = {}) {
  const ticker = String(symbol || '').toUpperCase()
  const verb = action === 'close' ? 'CLOSE' : action.toUpperCase()
  const qtyText = action === 'close'
    ? (estimate?.currentShares > 0 ? `${formatQty(estimate.currentShares)} ${ticker}` : `${ticker} position`)
    : `${formatQty(quantity)} ${ticker}`
  const typeLabel = orderType.toUpperCase()
  let priceClause = ''
  if (orderType !== 'market' && parseFiniteNumber(triggerPrice) !== null) {
    priceClause = ` @ ${formatPrice(triggerPrice)}`
  } else if (orderType === 'market') {
    priceClause = useQuote && parseFiniteNumber(quotePrice) !== null
      ? ` @ ${formatMoney(quotePrice)} (last)`
      : waits ? ' (next regular open)' : ' (next eligible trade)'
  }
  const estClause = estimate?.estimatedTotal != null
    ? ` · ${estimate.estimatedLabel} ${formatMoney(estimate.estimatedTotal)}`
    : ''
  return `${verb} ${qtyText} · ${typeLabel}${priceClause}${hours ? ' · ' + hours : ''}${estClause}`
}

export function normalizePositionRow(item, now = new Date()) {
  const isOption = item?.instrument === 'OPTION'
  const multiplier = isOption ? 100 : 1
  const shares = parseFiniteNumber(item?.shares) ?? 0
  const basis = parseFiniteNumber(item?.basis)
  const last = parseFiniteNumber(item?.price)
  const gain = parseFiniteNumber(item?.gain)
  const marketValue = parseFiniteNumber(item?.value) ?? (
    basis !== null && gain !== null ? basis + gain : basis
  )
  const avgCost = basis !== null && shares > 0 ? basis / (shares * multiplier) : null
  const openPnlPct = gain !== null && basis !== null && basis > 0 ? (100 * gain) / basis : null

  return {
    raw: item,
    symbol: item?.symbol || '',
    displaySymbol: isOption ? contractLabel(item.symbol, now) : (item?.symbol || ''),
    isOption,
    shares,
    unitLabel: isOption ? (shares === 1 ? 'contract' : 'contracts') : (shares === 1 ? 'share' : 'shares'),
    basis,
    avgCost,
    last,
    marketValue,
    openPnl: gain,
    openPnlPct,
    tone: toneForNumber(gain),
    source: item?.source || '',
  }
}

export function normalizeClosedRow(item, now = new Date()) {
  const isOption = item?.instrument === 'OPTION'
  const shares = parseFiniteNumber(item?.shares) ?? 0
  const trades = parseFiniteNumber(item?.trades) ?? 0
  const cost = parseFiniteNumber(item?.cost)
  const proceeds = parseFiniteNumber(item?.proceeds)
  const gain = parseFiniteNumber(item?.gain)
  const gainPct = parseFiniteNumber(item?.gain_percent)

  return {
    raw: item,
    symbol: item?.symbol || '',
    displaySymbol: isOption ? contractLabel(item.symbol, now) : (item?.symbol || ''),
    isOption,
    shares,
    trades,
    unitLabel: isOption ? (shares === 1 ? 'contract' : 'contracts') : (shares === 1 ? 'share' : 'shares'),
    cost,
    proceeds,
    gain,
    gainPct,
    tone: toneForNumber(gain),
    lastClosedAt: item?.last_closed_at || '',
  }
}

export function sortRows(rows, { key, dir = 'asc' } = {}) {
  if (!Array.isArray(rows) || !key) return rows ?? []
  const factor = dir === 'desc' ? -1 : 1
  return [...rows].sort((a, b) => {
    const va = a?.[key]
    const vb = b?.[key]
    if (va == null && vb == null) return 0
    if (va == null) return 1
    if (vb == null) return -1
    if (typeof va === 'number' && typeof vb === 'number') {
      return (va - vb) * factor
    }
    return String(va).localeCompare(String(vb), 'en-US', { numeric: true }) * factor
  })
}

// ---------------------------------------------------------------- changing and cancelling paper orders

export const LOCAL_ORDER_TYPES = Object.freeze([['market', 'Market'], ['limit', 'Limit'], ['stop', 'Stop']])
export const WEBULL_ORDER_TYPES = Object.freeze([...LOCAL_ORDER_TYPES, ['stop_limit', 'Stop limit']])

export const localOrderPath = id => `/api/paper/orders/${encodeURIComponent(id)}/modify`
export const webullOrderPath = (ref, action) => `/api/paper/webull/orders/${encodeURIComponent(ref)}/${action}`

/** Webull option orders cannot be modified safely in place; cancel and place a new order instead. */
export function canModifyRemote(ticket) {
  if (!ticket?.ref || ticket.automated) return false
  if (String(ticket.instrument || '').toUpperCase() === 'OPTION') return false
  return contractParts(String(ticket.code || '')) === null
}

/** The hours an order of this type may have. A market order has none, and a stop works in regular hours only. */
export const hoursChoices = type => type === 'market' ? [] : type === 'stop' || type === 'stop_limit' ? ORDER_HOURS.filter(item => item.id === 'regular') : [...ORDER_HOURS]

const text = value => value === null || value === undefined ? '' : String(value)
/** The backend's caps: a local order takes prices up to 999,999,999, a Webull one up to 1,000,000. */
const MOST_SHARES = 1_000_000, MOST_PRICE = 999999999, MOST_WEBULL_PRICE = 1_000_000
const price = (value, most) => {
  const number = parseFiniteNumber(value)
  return number !== null && number > 0 && number <= most ? String(value).trim() : null
}
const shares = value => /^\d{1,9}$/.test(String(value).trim()) && Number(value) >= 1 && Number(value) <= MOST_SHARES ? Number(value) : null
const NOTHING = 'Change something first.'

export const localModifyDraft = item => ({ quantity: text(item.quantity), type: item.order_type ?? 'market', price: text(item.trigger_price), hours: item.hours ?? 'regular' })

/**
 * The change to a local paper order: only what differs from `before`, the fields as they were when the form opened. A
 * replay order (`live` false) has no trading hours.
 */
export function localModifyBody(book, before, draft, { live = true } = {}) {
  const refuse = error => ({ error, body: null })
  const changed = name => String(draft[name] ?? '').trim() !== before[name]
  const body = { book }
  if (before.quantity !== '' && changed('quantity')) {
    body.quantity = shares(draft.quantity)
    if (body.quantity === null) return refuse('Enter a whole number of shares, from 1 to 1,000,000.')
  }
  const retyped = changed('type')
  if (retyped) body.order_type = draft.type
  if (draft.type === 'market') {
    if (retyped) body.trigger_price = null          // the old limit or stop price no longer applies
  } else {
    if (retyped || changed('price')) {
      body.trigger_price = price(draft.price, MOST_PRICE)
      if (body.trigger_price === null) return refuse(`Enter a ${draft.type} price above zero.`)
    }
    if (live && (retyped || changed('hours'))) body.hours = hoursChoices(draft.type).some(choice => choice.id === draft.hours) ? draft.hours : 'regular'
  }
  return Object.keys(body).length > 1 ? { error: '', body } : refuse(NOTHING)
}

/**
 * A Webull ticket states only part of its order, so a field it leaves out starts empty, meaning "as it is". Webull cannot
 * change the trading hours of a working order, so they are not among the fields.
 */
const WEBULL_TYPES = { stop_loss: 'stop', stop_loss_limit: 'stop_limit' }
export function remoteModifyDraft(ticket) {
  const type = text(ticket.order_type).toLowerCase()
  return { quantity: text(ticket.qty), type: WEBULL_TYPES[type] ?? type, limit: text(ticket.limit_price), stop: text(ticket.stop_price), tif: text(ticket.time_in_force).toLowerCase() }
}

/** Only what was changed since the form opened is sent: what the ticket did not state is never guessed. */
export function remoteModifyBody(book, before, draft) {
  const refuse = error => ({ error, body: null })
  const changed = name => String(draft[name] ?? '').trim() !== before[name]
  const body = { book }
  if (changed('quantity')) {
    body.quantity = shares(draft.quantity)
    if (body.quantity === null) return refuse('Enter a whole number, from 1 to 1,000,000.')
  }
  if (changed('type') && draft.type) body.order_type = draft.type
  for (const [name, label] of [['limit', 'Limit'], ['stop', 'Stop']]) {
    const needed = draft.type && (name === 'limit' ? draft.type === 'limit' || draft.type === 'stop_limit' : draft.type.startsWith('stop'))
    if (draft.type && !needed) continue
    const value = String(draft[name] ?? '').trim()
    if (!value && needed && body.order_type) return refuse(`Enter a ${name} price.`)
    if (!value || !changed(name)) continue
    if (price(value, MOST_WEBULL_PRICE) === null) return refuse(`${label} price: enter a price above zero, at most 1,000,000.`)
    body[name + '_price'] = value
  }
  if (changed('tif') && draft.tif) body.time_in_force = draft.tif
  return Object.keys(body).length > 1 ? { error: '', body } : refuse(NOTHING)
}
