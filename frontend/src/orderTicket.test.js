import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import {
  buildQuoteStrip,
  buildReviewSummary,
  canModifyRemote,
  easternDateKey,
  estimateOrderTicket,
  hoursChoices,
  localModifyBody,
  localModifyDraft,
  localOrderPath,
  midPrice,
  remoteModifyBody,
  remoteModifyDraft,
  webullOrderPath,
  pricePicks,
  sharesHeld,
  formatMoney,
  formatPercent,
  formatPrice,
  formatQuoteAge,
  formatQuoteSize,
  formatQuoteSource,
  formatSpread,
  isSameEasternDay,
  nextRovingTabIndex,
  normalizeClosedRow,
  normalizePositionRow,
  normalizeStockSummary,
  quantityValidationMessage,
  sortRows,
} from './orderTicket.js'

test('formatMoney, formatPrice, and formatPercent format tabular numerals and normalize sub-half-cent / negative zero', () => {
  assert.equal(formatMoney(1250), '$1,250.00')
  assert.equal(formatMoney(25, { signed: true }), '+$25.00')
  assert.equal(formatMoney(-5.5, { signed: true }), '-$5.50')
  assert.equal(formatMoney(0, { signed: true }), '$0.00')
  assert.equal(formatMoney(-0), '$0.00')
  assert.equal(formatMoney(-0, { signed: true }), '$0.00')
  assert.equal(formatMoney(-0.0049), '$0.00')
  assert.equal(formatMoney(-0.0049, { signed: true }), '$0.00')
  assert.equal(formatMoney(0.004, { signed: true }), '$0.00')
  assert.equal(formatMoney(-0.005), '-$0.01')
  assert.equal(formatMoney(-0.005, { signed: true }), '-$0.01')
  assert.equal(formatMoney(null), '—')
  assert.equal(formatPrice(-0), '$0.00')
  assert.equal(formatPrice(0.425), '$0.425')
  assert.equal(formatPrice(125), '$125.00')
  assert.equal(formatPercent(20), '+20.00%')
  assert.equal(formatPercent(-4.17), '-4.17%')
  assert.equal(formatPercent(0), '0.00%')
  assert.equal(formatPercent(-0), '0.00%')
  assert.equal(formatPercent(null), '—')
})

test('easternDateKey and isSameEasternDay roll over cleanly across midnight ET (EST and EDT)', () => {
  const beforeMidnightEst = new Date('2026-12-17T04:59:59Z')
  const afterMidnightEst = new Date('2026-12-17T05:00:00Z')
  const keyBefore = easternDateKey(beforeMidnightEst)
  const keyAfter = easternDateKey(afterMidnightEst)
  assert.equal(keyBefore, '2026-12-16')
  assert.equal(keyAfter, '2026-12-17')

  const lateOrder = '2026-12-17T04:55:00Z'
  const newDayOrder = '2026-12-17T05:01:00Z'
  assert.equal(isSameEasternDay(lateOrder, keyBefore), true)
  assert.equal(isSameEasternDay(lateOrder, keyAfter), false)
  assert.equal(isSameEasternDay(newDayOrder, keyBefore), false)
  assert.equal(isSameEasternDay(newDayOrder, keyAfter), true)

  assert.equal(easternDateKey('2026-07-15T03:59:59Z'), '2026-07-14')
  assert.equal(easternDateKey('2026-07-15T04:00:00Z'), '2026-07-15')
  assert.equal(easternDateKey('not-a-date'), '')
  assert.equal(isSameEasternDay(null, keyAfter), false)
})

test('nextRovingTabIndex handles ArrowLeft, ArrowRight, Home, End, and ignores other keys', () => {
  assert.equal(nextRovingTabIndex(0, 'ArrowRight', 4), 1)
  assert.equal(nextRovingTabIndex(3, 'ArrowRight', 4), 0)
  assert.equal(nextRovingTabIndex(0, 'ArrowLeft', 4), 3)
  assert.equal(nextRovingTabIndex(2, 'ArrowLeft', 4), 1)
  assert.equal(nextRovingTabIndex(2, 'Home', 4), 0)
  assert.equal(nextRovingTabIndex(1, 'End', 4), 3)
  assert.equal(nextRovingTabIndex(1, 'Tab', 4), null)
  assert.equal(nextRovingTabIndex(0, 'ArrowRight', 0), null)
})

test('formatQuoteSize, formatQuoteSource, and formatQuoteAge handle sizes, sources, negative clock clamp, and RTH staleness', () => {
  assert.equal(formatQuoteSize(300), '300')
  assert.equal(formatQuoteSize(12500), '12,500')
  assert.equal(formatQuoteSize(0), null)
  assert.equal(formatQuoteSize(-10), null)
  assert.equal(formatQuoteSize(null), null)

  assert.equal(formatQuoteSource('schwab'), 'Schwab real-time')
  assert.equal(formatQuoteSource('schwab', { delayed: true }), 'Schwab')
  assert.equal(formatQuoteSource('webull'), 'Webull')
  assert.equal(formatQuoteSource('webull', { paper: true }), 'Webull PaperTrade')
  assert.equal(formatQuoteSource(''), null)
  assert.equal(formatQuoteSource(null), null)

  const baseNow = Date.UTC(2026, 11, 17, 15, 0, 10)
  // Future timestamp clamps negative age to 0s ago.
  const futureAge = formatQuoteAge(baseNow + 4000, baseNow, { regularSession: true })
  assert.deepEqual(futureAge, { ageSeconds: 0, text: '0s ago', isStale: false })

  // Exactly 5s is fresh; 6s in RTH is stale; 6s outside RTH is NOT marked stale.
  assert.deepEqual(formatQuoteAge(baseNow - 5000, baseNow, { regularSession: true }), {
    ageSeconds: 5, text: '5s ago', isStale: false,
  })
  assert.deepEqual(formatQuoteAge(baseNow - 6000, baseNow, { regularSession: true }), {
    ageSeconds: 6, text: '6s ago', isStale: true,
  })
  assert.deepEqual(formatQuoteAge(baseNow - 6000, baseNow, { regularSession: false }), {
    ageSeconds: 6, text: '6s ago', isStale: false,
  })
  assert.equal(formatQuoteAge(baseNow - 125000, baseNow, { regularSession: true }).text, '2m 5s ago')
  assert.equal(formatQuoteAge(null, baseNow), null)
})

test('formatSpread computes dollar spread and rounded bps, and suppresses crossed or one-sided quotes', () => {
  const normal = formatSpread(218.42, 218.46)
  assert.ok(normal)
  assert.equal(normal.dollarText, '$0.04')
  assert.equal(normal.bps, 1.8)
  assert.equal(normal.bpsText, '1.8 bps')

  // Explicit backend spread & spread_bps rounding
  const fromBackend = formatSpread(218.42, 218.46, { spread: 0.04, spreadBps: 1.849 })
  assert.equal(fromBackend.dollarText, '$0.04')
  assert.equal(fromBackend.bps, 1.8)
  assert.equal(fromBackend.bpsText, '1.8 bps')

  const roundedUp = formatSpread(100, 100.015, { spread: 0.015, spreadBps: 1.46 })
  assert.equal(roundedUp.bps, 1.5)
  assert.equal(roundedUp.bpsText, '1.5 bps')

  // Locked quote (bid === ask) shows $0.00 (0.0 bps), never negative zero
  const locked = formatSpread(100, 100)
  assert.equal(locked.dollarText, '$0.00')
  assert.equal(locked.bpsText, '0.0 bps')

  // Crossed or one-sided quotes MUST NOT show a spread, even if backend sent spread fields
  assert.equal(formatSpread(218.50, 218.40, { spread: 0.10, spreadBps: 4.5 }), null)
  assert.equal(formatSpread(218.42, null, { spread: 0.04, spreadBps: 1.8 }), null)
  assert.equal(formatSpread(null, 218.46, { spread: 0.04, spreadBps: 1.8 }), null)
  assert.equal(formatSpread(0, 100), null)
})

test('buildQuoteStrip renders full Level 1 NBBO, delayed, stale age, crossed/one-sided, and missing-field fallbacks', () => {
  const nowMs = Date.UTC(2026, 11, 17, 15, 0, 10)
  const fullL1 = buildQuoteStrip({
    symbol: 'aapl',
    quote: {
      price: '218.40',
      source_time_ms: nowMs - 2000,
    },
    stockQuote: {
      price: 218.45,
      last: 218.45,
      previous: 215.0,
      bid: 218.42,
      ask: 218.46,
      bid_size: 300,
      ask_size: 1200,
      spread: 0.04,
      spread_bps: 1.831,
      quote_time_ms: nowMs - 8000,
      recv_ts_ms: nowMs - 7900,
      delayed: false,
      source: 'schwab',
    },
    nowMs,
    regularSession: true,
  })
  assert.equal(fullL1.symbol, 'AAPL')
  assert.equal(fullL1.hasRecordedLast, true)
  assert.equal(fullL1.lastText, '$218.40')
  assert.equal(fullL1.l1LastText, '$218.45')
  assert.equal(fullL1.referenceText, null)
  assert.equal(fullL1.hasNbbo, true)
  assert.equal(fullL1.hasL1Meta, true)
  assert.equal(fullL1.bidDisplay, '$218.42 × 300')
  assert.equal(fullL1.askDisplay, '$218.46 × 1,200')
  assert.equal(fullL1.spreadText, '$0.04 (1.8 bps)')
  assert.equal(fullL1.sourceLabel, 'Schwab real-time')
  assert.equal(fullL1.delayed, false)
  assert.equal(fullL1.ageText, '8s ago')
  assert.equal(fullL1.ageStale, true)
  assert.equal(fullL1.changeText, '+$3.40 (+1.58%)')

  // Delayed Webull quote with no recorded paper trade separates Reference from executable Last
  const delayedRef = buildQuoteStrip({
    symbol: 'NVDA',
    quote: null,
    stockQuote: {
      price: 150,
      last: 150,
      previous: 125,
      bid: 149.95,
      ask: 150.05,
      bid_size: 100,
      ask_size: 200,
      quote_time_ms: nowMs - 2000,
      delayed: true,
      source: 'webull',
    },
    nowMs,
    regularSession: true,
  })
  assert.equal(delayedRef.hasRecordedLast, false)
  assert.equal(delayedRef.lastText, 'Quote unavailable')
  assert.equal(delayedRef.referenceText, '$150.00')
  assert.equal(delayedRef.referenceLabel, 'Reference (not the fill price)')
  assert.equal(delayedRef.referenceChangeText, '+$25.00 (+20.00%)')
  assert.equal(delayedRef.delayed, true)
  assert.equal(delayedRef.sourceLabel, 'Webull')
  assert.equal(delayedRef.ageStale, false)

  // Crossed quote suppresses spread even when bid/ask exist
  const crossed = buildQuoteStrip({
    symbol: 'MSFT',
    quote: { price: 420 },
    stockQuote: { bid: 420.10, ask: 420.00, bid_size: 50, ask_size: 50, source: 'schwab' },
    nowMs,
  })
  assert.equal(crossed.isCrossed, true)
  assert.equal(crossed.hasNbbo, false)
  assert.equal(crossed.spread, null)
  assert.equal(crossed.spreadText, '—')
  assert.equal(crossed.bidDisplay, '$420.10 × 50')
  assert.equal(crossed.askDisplay, '$420.00 × 50')

  // One-sided quote (bid only) suppresses spread
  const oneSided = buildQuoteStrip({
    symbol: 'MSFT',
    quote: { price: 420 },
    stockQuote: { bid: 419.95, ask: null, bid_size: 400, source: 'schwab' },
    nowMs,
  })
  assert.equal(oneSided.bidDisplay, '$419.95 × 400')
  assert.equal(oneSided.askDisplay, '—')
  assert.equal(oneSided.spreadText, '—')

  // Fixture / legacy shape with no Level 1 fields keeps honest dashes
  const legacyOnly = buildQuoteStrip({
    symbol: 'SPY',
    quote: { price: 500, source_time_ms: Date.UTC(2026, 11, 17, 15, 0, 0) },
    stockQuote: { price: 500, previous: 510 },
    nowMs,
  })
  assert.equal(legacyOnly.hasRecordedLast, true)
  assert.equal(legacyOnly.hasL1Meta, false)
  assert.equal(legacyOnly.bidDisplay, '—')
  assert.equal(legacyOnly.askDisplay, '—')
  assert.equal(legacyOnly.spreadText, '—')
  assert.equal(legacyOnly.sourceLabel, null)
  assert.equal(legacyOnly.ageText, null)
  assert.equal(legacyOnly.changeText, '-$10.00 (-1.96%)')
})

test('normalizeStockSummary guards missing previous close without NaN and maps source labels', () => {
  // Schwab fallback where quote.previous is omitted
  const noPrev = normalizeStockSummary({
    price: 218.45,
    source: 'schwab',
    delayed: false,
    quote_time_ms: Date.UTC(2026, 11, 17, 15, 0, 0),
  })
  assert.ok(noPrev)
  assert.equal(noPrev.priceText, '$218.45')
  assert.equal(noPrev.hasPrevious, false)
  assert.equal(noPrev.change, null)
  assert.equal(noPrev.changeText, null)
  assert.equal(noPrev.previousText, null)
  assert.equal(noPrev.sourceLabel, 'Schwab real-time')
  assert.ok(noPrev.timeText && !noPrev.timeText.includes('Invalid'))

  // Delayed Schwab quote does not claim real-time
  const delayedSchwab = normalizeStockSummary({
    last: 100,
    previous: null,
    source: 'schwab',
    delayed: true,
    time: '2026-12-17T15:00:00Z',
  })
  assert.equal(delayedSchwab.sourceLabel, 'Schwab')
  assert.equal(delayedSchwab.delayed, true)
  assert.equal(delayedSchwab.hasPrevious, false)

  // Standard Webull quote with previous close
  const standard = normalizeStockSummary({
    price: 250,
    previous: 200,
    time: '2026-11-09T14:45:05Z',
  })
  assert.equal(standard.hasPrevious, true)
  assert.equal(standard.changeText, '+$50.00 (+25.00%)')
  assert.equal(standard.previousText, '$200.00')
  assert.equal(standard.sourceLabel, 'Webull')

  // Paper mode fallback when source omitted
  const paperFallback = normalizeStockSummary({ price: 100, previous: 100 }, { paper: true })
  assert.equal(paperFallback.sourceLabel, 'Webull PaperTrade')
  assert.equal(paperFallback.changeText, '$0.00 (0.00%)')
  assert.equal(normalizeStockSummary(null), null)
})

test('quantityValidationMessage and estimateOrderTicket surface inline hints for invalid quantities', () => {
  assert.equal(quantityValidationMessage(1), null)
  assert.equal(quantityValidationMessage(10), null)
  assert.match(quantityValidationMessage(0), /at least 1/i)
  assert.match(quantityValidationMessage(-3), /at least 1/i)
  assert.match(quantityValidationMessage(1.5), /fractional/i)
  assert.match(quantityValidationMessage(''), /whole number/i)
  assert.match(quantityValidationMessage(null), /whole number/i)

  const fractional = estimateOrderTicket({
    side: 'buy',
    orderType: 'market',
    quantity: 1.5,
    quotePrice: 100,
    cash: 1000,
    currentShares: 0,
    useQuote: true,
    hasQuote: true,
  })
  assert.equal(fractional.canStage, false)
  assert.match(fractional.qtyHint, /fractional/i)

  const zero = estimateOrderTicket({
    side: 'buy',
    orderType: 'market',
    quantity: 0,
    quotePrice: 100,
    cash: 1000,
    currentShares: 0,
    useQuote: true,
    hasQuote: true,
  })
  assert.equal(zero.canStage, false)
  assert.match(zero.qtyHint, /at least 1/i)
})

test('estimateOrderTicket calculates buy cost, sell proceeds, close position, and post-fill balances', () => {
  const buy = estimateOrderTicket({
    side: 'buy',
    orderType: 'market',
    quantity: 2,
    quotePrice: 125,
    cash: 1200,
    currentShares: 0,
    useQuote: true,
    hasQuote: true,
  })
  assert.equal(buy.canStage, true)
  assert.equal(buy.qtyHint, null)
  assert.equal(buy.estimatedLabel, 'Est. cost')
  assert.equal(buy.estimatedText, '$250.00')
  assert.equal(buy.cashAfterText, '$950.00')
  assert.equal(buy.positionAfterFill, 2)
  assert.equal(buy.positionDeltaText, '0 -> 2 sh')
  assert.equal(buy.insufficientCash, false)

  const limitBuy = estimateOrderTicket({
    side: 'buy',
    orderType: 'limit',
    quantity: 10,
    limitOrStopPrice: '150',
    quotePrice: 125,
    cash: 1000,
    currentShares: 2,
    useQuote: false,
    hasQuote: false,
  })
  assert.equal(limitBuy.canStage, true)
  assert.equal(limitBuy.estimatedText, '$1,500.00')
  assert.equal(limitBuy.insufficientCash, true)
  assert.equal(limitBuy.positionAfterFill, 12)

  const invalidLimit = estimateOrderTicket({
    side: 'buy',
    orderType: 'limit',
    quantity: 2,
    limitOrStopPrice: '',
    cash: 1000,
    currentShares: 0,
    useQuote: false,
    hasQuote: false,
  })
  assert.equal(invalidLimit.canStage, false)
  assert.equal(invalidLimit.estimatedText, 'Enter price')

  const close = estimateOrderTicket({
    side: 'sell',
    action: 'close',
    orderType: 'market',
    quantity: 0,
    quotePrice: 130,
    cash: 500,
    currentShares: 3,
    useQuote: true,
    hasQuote: true,
  })
  assert.equal(close.canStage, true)
  assert.equal(close.qtyHint, null)
  assert.equal(close.estimatedLabel, 'Est. proceeds')
  assert.equal(close.estimatedText, '$390.00')
  assert.equal(close.cashAfterText, '$890.00')
  assert.equal(close.positionAfterFill, 0)
  assert.equal(close.positionDeltaText, '3 -> 0 sh')
})

test('buildReviewSummary produces unambiguous one-line confirmations', () => {
  const est = estimateOrderTicket({
    side: 'buy',
    orderType: 'market',
    quantity: 2,
    quotePrice: 125,
    cash: 1000,
    currentShares: 0,
    useQuote: true,
    hasQuote: true,
  })
  assert.equal(
    buildReviewSummary({
      symbol: 'AAPL',
      action: 'buy',
      orderType: 'market',
      quantity: 2,
      useQuote: true,
      quotePrice: 125,
      estimate: est,
    }),
    'BUY 2 AAPL · MARKET @ $125.00 (last) · Est. cost $250.00',
  )
  assert.equal(
    buildReviewSummary({
      symbol: 'SPY',
      action: 'sell',
      orderType: 'stop',
      quantity: 1,
      triggerPrice: 45,
      useQuote: false,
      estimate: { estimatedLabel: 'Est. proceeds', estimatedTotal: 45 },
    }),
    'SELL 1 SPY · STOP @ $45.00 · Est. proceeds $45.00',
  )
  assert.equal(
    buildReviewSummary({ symbol: 'SPY', orderType: 'limit', triggerPrice: 45, hours: 'Extended hours', estimate: { estimatedLabel: 'Est. cost', estimatedTotal: 45 } }),
    'BUY 1 SPY · LIMIT @ $45.00 · Extended hours · Est. cost $45.00',
  )
})

test('normalizePositionRow and normalizeClosedRow format equities, options, and percentages', () => {
  const eq = normalizePositionRow({
    symbol: 'AAPL',
    shares: 2,
    basis: '200',
    price: '125',
    value: '250',
    gain: '50',
  })
  assert.equal(eq.displaySymbol, 'AAPL')
  assert.equal(eq.avgCost, 100)
  assert.equal(eq.marketValue, 250)
  assert.equal(eq.openPnl, 50)
  assert.equal(eq.openPnlPct, 25)
  assert.equal(eq.tone, 'positive')
  assert.equal(eq.unitLabel, 'shares')

  const opt = normalizePositionRow({
    symbol: 'SPY261224C00500000',
    instrument: 'OPTION',
    shares: 2,
    basis: '400',
    price: '1.50',
    value: '300',
    gain: '-100',
  }, new Date('2026-12-17T15:00:00Z'))
  assert.match(opt.displaySymbol, /SPY \$500 Call.*7 days left/)
  assert.equal(opt.avgCost, 2)
  assert.equal(opt.openPnlPct, -25)
  assert.equal(opt.tone, 'negative')
  assert.equal(opt.unitLabel, 'contracts')

  const closed = normalizeClosedRow({
    symbol: 'NVDA',
    instrument: 'EQUITY',
    shares: 3,
    trades: 1,
    cost: '300',
    proceeds: '295',
    gain: '-5',
    gain_percent: -1.6667,
    last_closed_at: '2026-12-17T14:00:00Z',
  })
  assert.equal(closed.displaySymbol, 'NVDA')
  assert.equal(closed.gain, -5)
  assert.equal(closed.tone, 'negative')
})

test('sortRows sorts numeric and string keys with nulls last', () => {
  const rows = [
    { symbol: 'SPY', gain: -5 },
    { symbol: 'AAPL', gain: null },
    { symbol: 'MSFT', gain: 20 },
  ]
  assert.deepEqual(
    sortRows(rows, { key: 'gain', dir: 'desc' }).map(r => r.symbol),
    ['MSFT', 'SPY', 'AAPL'],
  )
  assert.deepEqual(
    sortRows(rows, { key: 'symbol', dir: 'asc' }).map(r => r.symbol),
    ['AAPL', 'MSFT', 'SPY'],
  )
})

test('terminal Vue components preserve review-fix and Level 1 quote invariants', () => {
  const portfolios = readFileSync(new URL('./components/PaperPortfolios.vue', import.meta.url), 'utf8')
  const account = readFileSync(new URL('./components/PaperAccount.vue', import.meta.url), 'utf8')
  const blotter = readFileSync(new URL('./components/TradingBlotter.vue', import.meta.url), 'utf8')
  const ticket = readFileSync(new URL('./components/OrderTicket.vue', import.meta.url), 'utf8')
  const summary = readFileSync(new URL('./components/StockSummary.vue', import.meta.url), 'utf8')

  const errorBlockIdx = portfolios.indexOf('<div v-if="error"')
  const closeEditingNewIdx = portfolios.lastIndexOf('Create another portfolio before deleting this one.')
  assert.ok(errorBlockIdx > closeEditingNewIdx, 'PaperPortfolios error alert must sit outside !editingNew block')

  assert.match(account, /class="term-feedback-strip"/)
  assert.doesNotMatch(ticket, /role="status"/)
  assert.doesNotMatch(ticket, /role="alert"/)

  assert.match(blotter, /isSameEasternDay\(o\.submitted_at,\s*effectiveToday\.value\)/)
  assert.match(blotter, /tabRefs\.get\(nextTab\.id\)\?\.focus\(\)/)
  assert.match(blotter, /\(props\.orders\?\.length \?\? 0\) \+ \(props\.tickets\?\.length \?\? 0\)/)

  assert.match(ticket, /watch\(\[orderType,\s*\(\) => props\.symbol\]/)
  assert.match(ticket, /data-testid="order-qty-hint"/)
  assert.match(ticket, /quoteStrip\.referenceLabel/)
  assert.match(ticket, /live \? 'Last recorded trade' : 'Replay frame'/)
  assert.match(ticket, /quoteStrip\.delayed/)
  assert.match(ticket, /term-age-stale/)
  assert.match(ticket, /quoteStrip\.sourceLabel/)

  assert.match(summary, /normalizeStockSummary/)
  assert.match(summary, /summary\.hasPrevious/)
  assert.match(summary, /summary\.sourceLabel/)
})

test('midPrice stays on a step the price may have and rounds in favour of the order', () => {
  assert.deepEqual([midPrice(100, 100.02), midPrice(740.38, 740.41), midPrice(740.38, 740.41, { side: 'SELL' })], [100.01, 740.39, 740.4])
  assert.deepEqual([midPrice('0.1001', '0.1004'), midPrice(5, 5)], [0.1002, 5])
  // Contracts: nickels below $3 and dimes from there, only while both sides are quoted that way.
  assert.deepEqual([midPrice(1.9, 2, { option: true }), midPrice(1.9, 1.95, { option: true }), midPrice(6, 6.3, { option: true }), midPrice(6, 6.15, { option: true, side: 'sell' }), midPrice(6.01, 6.16, { option: true })],
    [1.95, 1.9, 6.1, 6.1, 6.08])
  for (const [bid, ask] of [[null, 5], [0, 5], [5, null], [5.01, 5], ['x', 5]]) assert.equal(midPrice(bid, ask), null, `${bid} ${ask}`)
})

test('pricePicks offers what is quoted, as a ticket takes it', () => {
  assert.deepEqual(pricePicks(740.4, '740.5').map(pick => pick.price), ['740.40', '740.45', '740.50'])
  assert.deepEqual(pricePicks(0.1234, 0.1236).map(pick => pick.price), ['0.1234', '0.1235', '0.1236'])
  assert.deepEqual(pricePicks(null, 12).map(pick => [pick.key, pick.price]), [['bid', null], ['mid', null], ['ask', '12.00']])
  assert.deepEqual(pricePicks(0, undefined).map(pick => pick.price), [null, null, null])
  assert.deepEqual(pricePicks(741, 740.5).map(pick => pick.price), [null, null, null], 'a crossed quote offers nothing')
})

test('sharesHeld counts one ticker in this account and in all, without contracts', () => {
  const book = (id, ...position_details) => ({ id, position_details })
  const all = [book('a', { symbol: 'SPY', shares: 2 }, { symbol: 'QQQ', shares: 9 }), book('b', { symbol: 'SPY', shares: '3.5', instrument: 'EQUITY' }, { symbol: 'SPY', shares: 7, instrument: 'OPTION' }), { id: 'c' }]
  assert.deepEqual(sharesHeld(all, 'a', 'SPY'), { here: 2, total: 5.5, accounts: 3 })
  assert.deepEqual(sharesHeld(all, 'a', 'SPY', { symbol: 'SPY', shares: 4 }), { here: 4, total: 7.5, accounts: 3 }, 'the newer reading of this account counts, once')
  assert.deepEqual(sharesHeld(all, 'a', 'SPY', { symbol: 'QQQ', shares: 4 }), { here: 2, total: 5.5, accounts: 3 }, 'a reading of another ticker does not')
  assert.deepEqual(sharesHeld([], 'a', 'SPY'), { here: 0, total: 0, accounts: 0 })
})

test('a change of a local paper order sends only what changed since the form opened', () => {
  const item = { id: 7, quantity: 5, order_type: 'limit', trigger_price: '190', hours: 'all_day' }
  assert.equal(localOrderPath(item.id), '/api/paper/orders/7/modify')
  const before = localModifyDraft(item)
  assert.deepEqual(before, { quantity: '5', type: 'limit', price: '190', hours: 'all_day' })
  const change = (changes, context) => localModifyBody('live', before, { ...before, ...changes }, context)
  assert.match(change({}).error, /Change something/)
  assert.deepEqual(change({ price: '191' }).body, { book: 'live', trigger_price: '191' })
  assert.deepEqual(change({ quantity: '2' }).body, { book: 'live', quantity: 2 })
  assert.deepEqual(change({ type: 'market' }).body, { book: 'live', order_type: 'market', trigger_price: null })
  assert.deepEqual(change({ type: 'stop' }).body, { book: 'live', order_type: 'stop', trigger_price: '190', hours: 'regular' })
  assert.equal('hours' in change({ type: 'stop' }, { live: false }).body, false)          // a replay order
  assert.match(change({ quantity: '0' }).error, /whole number/)
  assert.equal(change({ quantity: '1000000' }).error, '')
  assert.match(change({ quantity: '1000001' }).error, /1,000,000/)
  assert.match(change({ price: '' }).error, /limit price/)
  const close = localModifyDraft({ ...item, quantity: null })
  assert.equal('quantity' in localModifyBody('live', close, { ...close, price: '1' }).body, false)
  assert.deepEqual(hoursChoices('limit').map(choice => choice.id), ['regular', 'extended', 'all_day'])
  assert.deepEqual([hoursChoices('market'), hoursChoices('stop').map(choice => choice.id)], [[], ['regular']])
})

test('a change of a Webull paper order sends only what was changed, and never trading hours', () => {
  assert.equal(webullOrderPath('a/b', 'cancel'), '/api/paper/webull/orders/a%2Fb/cancel')
  const ticket = { ref: 'r', code: 'SPY', qty: '5', status: 'working', hours: 'extended' }
  const change = (changes, known = ticket) => remoteModifyBody('b', remoteModifyDraft(known), { ...remoteModifyDraft(known), ...changes })
  assert.match(change({}).error, /Change something/)
  assert.deepEqual(change({ quantity: '3' }).body, { book: 'b', quantity: 3 })
  assert.deepEqual(change({ limit: '12.50' }).body, { book: 'b', limit_price: '12.50' })
  assert.deepEqual(change({ type: 'stop_limit', limit: '9', stop: '10', tif: 'gtc' }).body, { book: 'b', order_type: 'stop_limit', limit_price: '9', stop_price: '10', time_in_force: 'gtc' })
  assert.match(change({ type: 'limit' }).error, /limit price/)
  assert.match(change({ limit: '-1' }).error, /above zero/)
  const stated = { ...ticket, order_type: 'LIMIT', limit_price: '10', time_in_force: 'DAY' }
  assert.deepEqual(change({ limit: '11' }, stated).body, { book: 'b', limit_price: '11' })
  assert.equal('hours' in remoteModifyDraft(ticket), false)
})

test('Webull order type names are read as the form names them, and its caps are the backend’s', () => {
  const types = ['STOP_LOSS', 'STOP_LOSS_LIMIT', 'LIMIT', 'MARKET'].map(order_type => remoteModifyDraft({ order_type }).type)
  assert.deepEqual(types, ['stop', 'stop_limit', 'limit', 'market'])
  const before = remoteModifyDraft({ qty: '2', order_type: 'LIMIT', limit_price: '10' })
  const change = changes => remoteModifyBody('b', before, { ...before, ...changes })
  assert.equal(change({ limit: '1000000' }).error, '')
  assert.match(change({ limit: '1000000.01' }).error, /1,000,000/)
  assert.match(change({ quantity: '1000001' }).error, /1,000,000/)
  // A price edit never resends a quantity, whatever the order says by now.
  assert.deepEqual(change({ limit: '11' }).body, { book: 'b', limit_price: '11' })
})

test('canModifyRemote allows manual Webull stock orders and hides Modify for options and automated orders', () => {
  assert.equal(canModifyRemote({ ref: 'r1', code: 'SPY', automated: false }), true)
  assert.equal(canModifyRemote({ ref: 'r1', code: 'SPY', automated: true }), false)
  assert.equal(canModifyRemote({ code: 'SPY', automated: false }), false)
  assert.equal(canModifyRemote({ ref: 'r1', code: 'SPY261221C00500000', automated: false }), false)
  assert.equal(canModifyRemote({ ref: 'r1', code: 'SPY', instrument: 'OPTION', automated: false }), false)
})
