import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  ANALYZE_REASONS_URL,
  ANALYZE_URL,
  FALLBACK_REASONS,
  HOLD_DAYS_MAX,
  HOLD_DAYS_MIN,
  MAX_EXPIRY_YEARS,
  MAX_REASONING_LENGTH,
  MAX_REASONS,
  MAX_TARGETS,
  MIN_TARGETS,
  UNSUPPORTED_PAPER_PLAN_REASON,
  VALID_REASON_IDS,
  VERDICT_META,
  buildAnalyzeRequest,
  buildDataBanners,
  buildPaperPlanPayload,
  allowedMode,
  canMakePaperPlan,
  createEmptyTarget,
  expiryDateBounds,
  fetchAnalyzeReasons,
  formatConfidence,
  formatDuration,
  formatFactValue,
  formatGreek,
  formatImpliedVolatility,
  formatInteger,
  formatIvPercentile,
  formatMoney,
  formatPercent,
  formatQuoteAge,
  formatRatioOrPercent,
  formatSpreadPct,
  formatTargetLabel,
  isValidAnalyzerOptionRoot,
  isValidAnalyzerStockSymbol,
  isValidExpiryDate,
  isValidPortfolioId,
  normalizeAnalyzeResponse,
  normalizeAnalyzeResult,
  normalizeDataStatus,
  normalizeGate,
  normalizeReasonsCatalog,
  normalizeRiskPctFraction,
  parseAutomationPlanParams,
  presentAiStatus,
  presentCategory,
  presentConfidence,
  presentGate,
  presentResultVerdict,
  presentVerdict,
  prettyFactKey,
  resultFreshness,
  runAnalyze,
  awaitsPortfolio,
  portfolioChangeAction,
  validateAnalyzeInput,
  validateExpiryDate,
  validateTarget,
} from './analyzer.js'

test('isValidExpiryDate validates strict YYYY-MM-DD calendar dates', () => {
  assert.equal(isValidExpiryDate('2026-12-24'), true)
  assert.equal(isValidExpiryDate('2028-02-29'), true)
  assert.equal(isValidExpiryDate('2026-02-29'), false) // 2026 is not a leap year
  assert.equal(isValidExpiryDate('2026-13-01'), false)
  assert.equal(isValidExpiryDate('2026-04-31'), false)
  assert.equal(isValidExpiryDate('12/24/2026'), false)
  assert.equal(isValidExpiryDate(''), false)
  assert.equal(isValidExpiryDate(null), false)
})

test('validateTarget enforces stock symbol and option contract bounds', () => {
  const goodStock = validateTarget({ kind: 'stock', symbol: ' aapl ' })
  assert.equal(goodStock.ok, true)
  assert.deepEqual(goodStock.target, { kind: 'stock', symbol: 'AAPL' })

  const dottedStock = validateTarget({ kind: 'stock', symbol: 'brk.b' })
  assert.equal(dottedStock.ok, true)
  assert.equal(dottedStock.target.symbol, 'BRK.B')

  const badStock = validateTarget({ kind: 'stock', symbol: 'AAPL MSFT' })
  assert.equal(badStock.ok, false)
  assert.ok(badStock.errors.symbol)

  const emptyStock = validateTarget({ kind: 'stock', symbol: '' })
  assert.equal(emptyStock.ok, false)
  assert.ok(emptyStock.errors.symbol)

  const fixedNow = new Date('2026-12-16T15:00:00Z')
  const goodOpt = validateTarget({
    kind: 'option',
    underlying: 'nvda',
    expiry: '2026-12-24',
    strike: '250.5',
    right: 'PUT',
  }, { now: fixedNow })
  assert.equal(goodOpt.ok, true)
  assert.deepEqual(goodOpt.target, {
    kind: 'option',
    underlying: 'NVDA',
    expiry: '2026-12-24',
    strike: 250.5,
    right: 'put',
  })

  const badOpt = validateTarget({
    kind: 'option',
    underlying: '123',
    expiry: '2026-02-30',
    strike: -10,
    right: 'straddle',
  })
  assert.equal(badOpt.ok, false)
  assert.ok(badOpt.errors.underlying)
  assert.ok(badOpt.errors.expiry)
  assert.ok(badOpt.errors.strike)
  assert.ok(badOpt.errors.right)
})

test('buildAnalyzeRequest mirrors full Wave 8 HTTP contract and bounds', () => {
  const fixedNow = new Date('2026-12-16T15:00:00Z')
  const validUuid = '550e8400-e29b-41d4-a716-446655440000'
  const valid = buildAnalyzeRequest({
    targets: [
      { kind: 'stock', symbol: 'aapl' },
      { kind: 'option', underlying: 'SPY', expiry: '2026-12-24', strike: 600, right: 'call' },
    ],
    horizon: 'swing',
    hold_days: 14,
    reasons: ['earnings', 'momentum', 'earnings'],
    reasoning: 'Post-earnings drift into year end.',
    side: 'long',
    portfolio_id: validUuid,
  }, { now: fixedNow })
  assert.equal(valid.ok, true)
  assert.deepEqual(valid.payload, {
    targets: [
      { kind: 'stock', symbol: 'AAPL' },
      { kind: 'option', underlying: 'SPY', expiry: '2026-12-24', strike: 600, right: 'call' },
    ],
    horizon: 'swing',
    hold_days: 14,
    reasons: ['earnings', 'momentum'],
    reasoning: 'Post-earnings drift into year end.',
    side: 'long',
    portfolio_id: validUuid,
  })

  // Stock-only short request succeeds.
  const stockShort = buildAnalyzeRequest({
    targets: [{ kind: 'stock', symbol: 'nvda' }],
    horizon: 'intraday',
    hold_days: '',
    reasons: [],
    reasoning: '',
    side: 'short',
  })
  assert.equal(stockShort.ok, true)
  assert.equal(stockShort.payload.side, 'short')
  assert.equal(stockShort.payload.hold_days, null)
  assert.equal('portfolio_id' in stockShort.payload, false)

  // Rejects short side when any option target is present.
  const optionShort = buildAnalyzeRequest({
    targets: [{ kind: 'option', underlying: 'AAPL', expiry: '2026-12-24', strike: 250, right: 'put' }],
    horizon: 'intraday',
    side: 'short',
  }, { now: fixedNow })
  assert.equal(optionShort.ok, false)
  assert.ok(optionShort.errors.side)

  // Rejects duplicate targets.
  const duplicateTargets = buildAnalyzeRequest({
    targets: [
      { kind: 'stock', symbol: 'aapl' },
      { kind: 'stock', symbol: 'AAPL' },
    ],
    horizon: 'swing',
  })
  assert.equal(duplicateTargets.ok, false)
  assert.ok(duplicateTargets.targetErrors[1].symbol)
})

test('validateAnalyzeInput rejects out-of-bound targets, hold_days, reasons, and reasoning', () => {
  assert.equal(MIN_TARGETS, 1)
  assert.equal(MAX_TARGETS, 5)
  assert.equal(MAX_REASONS, 4)
  assert.equal(MAX_REASONING_LENGTH, 2000)

  const noTargets = validateAnalyzeInput({ targets: [], horizon: 'intraday' })
  assert.equal(noTargets.ok, false)
  assert.ok(noTargets.errors.targets)

  const tooManyTargets = validateAnalyzeInput({
    targets: ['SPY', 'QQQ', 'AAPL', 'NVDA', 'TSLA', 'MSFT'].map(symbol => ({ kind: 'stock', symbol })),
    horizon: 'scalp',
  })
  assert.equal(tooManyTargets.ok, false)
  assert.ok(tooManyTargets.errors.targets)

  const badHoldLow = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'swing',
    hold_days: HOLD_DAYS_MIN - 1,
  })
  assert.equal(badHoldLow.ok, false)
  assert.ok(badHoldLow.errors.hold_days)

  const badHoldHigh = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'swing',
    hold_days: HOLD_DAYS_MAX + 1,
  })
  assert.equal(badHoldHigh.ok, false)
  assert.ok(badHoldHigh.errors.hold_days)

  const badHoldFloat = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'swing',
    hold_days: 3.5,
  })
  assert.equal(badHoldFloat.ok, false)
  assert.ok(badHoldFloat.errors.hold_days)

  const tooManyReasons = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'intraday',
    reasons: ['earnings', 'breakout', 'macro', 'trend', 'dip_buy'],
  })
  assert.equal(tooManyReasons.ok, false)
  assert.ok(tooManyReasons.errors.reasons)

  const unknownReason = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'intraday',
    reasons: ['yolo'],
  })
  assert.equal(unknownReason.ok, false)
  assert.ok(unknownReason.errors.reasons)

  const tooLongReasoning = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'intraday',
    reasoning: 'x'.repeat(MAX_REASONING_LENGTH + 1),
  })
  assert.equal(tooLongReasoning.ok, false)
  assert.ok(tooLongReasoning.errors.reasoning)

  const badHorizon = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'SPY' }],
    horizon: 'weekly',
  })
  assert.equal(badHorizon.ok, false)
  assert.ok(badHorizon.errors.horizon)
})

test('createEmptyTarget builds unique stock and option rows', () => {
  const s = createEmptyTarget('stock')
  const o = createEmptyTarget('option')
  assert.notEqual(s.id, o.id)
  assert.equal(s.kind, 'stock')
  assert.equal(o.kind, 'option')
  assert.equal(o.right, 'call')
})

test('normalizeReasonsCatalog and fetchAnalyzeReasons handle backend shapes and fallback cleanly', async () => {
  assert.equal(VALID_REASON_IDS.length, 9)
  assert.equal(FALLBACK_REASONS.length, 9)

  const fromStrings = normalizeReasonsCatalog({ reasons: ['earnings', 'dip_buy', 'unknown_tag'] })
  assert.deepEqual(fromStrings.map(r => r.id), ['earnings', 'dip_buy'])
  assert.equal(fromStrings[0].label, 'Earnings')

  const fromObjects = normalizeReasonsCatalog([
    { id: 'breakout', label: 'Breakout setup', description: 'Range expansion' },
    { code: 'hedge', name: 'Portfolio hedge' },
  ])
  assert.equal(fromObjects.length, 2)
  assert.equal(fromObjects[0].label, 'Breakout setup')
  assert.equal(fromObjects[1].label, 'Portfolio hedge')

  const fallback = normalizeReasonsCatalog(null)
  assert.equal(fallback.length, 9)

  let requestedUrl = ''
  const okRes = await fetchAnalyzeReasons(async (url) => {
    requestedUrl = url
    return {
      ok: true,
      status: 200,
      async json() { return { reasons: ['trend', 'macro'] } },
    }
  })
  assert.equal(requestedUrl, ANALYZE_REASONS_URL)
  assert.equal(okRes.available, true)
  assert.equal(okRes.fallbackUsed, false)
  assert.deepEqual(okRes.reasons.map(r => r.id), ['trend', 'macro'])

  const notFound = await fetchAnalyzeReasons(async () => ({ ok: false, status: 404, async json() { return {} } }))
  assert.equal(notFound.available, false)
  assert.equal(notFound.fallbackUsed, true)
  assert.equal(notFound.reasons.length, 9)

  const netErr = await fetchAnalyzeReasons(async () => { throw new Error('ECONNREFUSED') })
  assert.equal(netErr.available, false)
  assert.equal(netErr.fallbackUsed, true)
  assert.equal(netErr.reasons.length, 9)
})

test('presentVerdict always provides text label AND non-empty icon for every verdict', () => {
  for (const key of ['do', 'wait', 'avoid']) {
    const meta = presentVerdict(key)
    assert.equal(meta.verdict, key)
    assert.ok(meta.label.length > 0)
    assert.ok(meta.icon.length > 0)
    assert.ok(['good', 'warn', 'bad'].includes(meta.tone))
  }
  const icons = new Set(['do', 'wait', 'avoid'].map(v => presentVerdict(v).icon))
  assert.equal(icons.size, 3)
  assert.equal(presentVerdict('unknown').verdict, 'wait')
})

test('formatting helpers format money, percent, ratio/percent, greeks, durations, quote age, and confidence', () => {
  assert.equal(formatMoney(1234.5), '$1,234.50')
  assert.equal(formatMoney(-42.1), '−$42.10')
  assert.equal(formatMoney(25, { signed: true }), '+$25.00')
  assert.equal(formatMoney(null), '—')

  assert.equal(formatPercent(12.345), '12.35%')
  assert.equal(formatPercent(0.015, { isFraction: true }), '1.50%')
  assert.equal(formatPercent(-3.2, { signed: true }), '−3.20%')
  assert.equal(formatPercent(3.2, { signed: true }), '+3.20%')
  assert.equal(formatPercent(undefined), '—')

  // Disambiguating fraction vs percent via referenceFraction; defaultFraction never flips > 5
  assert.equal(formatRatioOrPercent(0.0488, { referenceFraction: 0.0488, defaultFraction: true }), '4.88%')
  assert.equal(formatRatioOrPercent(4.88, { referenceFraction: 0.0488, defaultFraction: true }), '4.88%')
  assert.equal(formatRatioOrPercent(5.2, { defaultFraction: true }), '520.00%')
  assert.equal(formatRatioOrPercent(0.325, { defaultFraction: true }), '32.50%')
  assert.equal(formatRatioOrPercent(4.878, { defaultFraction: false }), '4.88%')

  assert.equal(normalizeRiskPctFraction(0.01, { equity: 10000, riskDollars: 100 }), 0.01)
  assert.equal(normalizeRiskPctFraction(1.0, { equity: 10000, riskDollars: 100 }), 0.01)
  assert.equal(normalizeRiskPctFraction(0.005), 0.005)
  assert.equal(normalizeRiskPctFraction(null), null)

  assert.equal(formatGreek(0.5234), '+0.5234')
  assert.equal(formatGreek(-0.0412), '−0.0412')
  assert.equal(formatGreek(0, { signed: false }), '0.0000')
  assert.equal(formatGreek(null), '—')

  assert.equal(formatDuration('swing', 14), 'Swing · 14 days')
  assert.equal(formatDuration('swing', 1), 'Swing · 1 day')
  assert.equal(formatDuration('scalp', null), 'Scalp (1m / 5m bars)')
  assert.equal(formatDuration('intraday'), 'Intraday (15m / 1h bars)')

  assert.equal(formatQuoteAge(450), '450 ms')
  assert.equal(formatQuoteAge(2400), '2.4 s')
  assert.equal(formatQuoteAge(45000), '45 s')
  assert.equal(formatQuoteAge(135000), '2m 15s')
  assert.equal(formatQuoteAge(-5), '—')

  assert.equal(formatConfidence(0.784), '78%')
  assert.equal(formatConfidence(1.5), '100%')
  assert.equal(formatConfidence(null), '—')

  assert.equal(formatInteger(15420), '15,420')
  assert.equal(formatInteger(null), '—')

  assert.equal(formatTargetLabel({ kind: 'stock', symbol: 'aapl' }), 'AAPL')
  assert.equal(
    formatTargetLabel({ kind: 'option', underlying: 'AAPL', expiry: '2026-12-24', strike: 250, right: 'call' }),
    'AAPL 2026-12-24 $250 Call',
  )
})

test('normalizeAnalyzeResponse handles full payload, missing fields, flaw sorting, and defensive safety rules', () => {
  // 1. Tolerant of empty/missing payload
  const empty = normalizeAnalyzeResponse(null)
  assert.equal(empty.stale, false)
  assert.deepEqual(empty.results, [])
  assert.deepEqual(empty.notes, [])

  // 2. Gate failure defensively prevents "do" verdict even if raw payload contradicts it
  const contradictory = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'NVDA' },
    verdict: 'do',
    confidence: 0.9,
    gate: { passed: false, failures: [{ code: 'spread_too_wide', label: 'Wide spread', detail: 'Spread 12% > 10%' }] },
    flaws: [
      { severity: 'low', text: 'Minor resistance ahead' },
      { severity: 'high', text: 'Spread exceeds liquidity limit' },
      { severity: 'medium', text: 'Earnings in 3 days' },
    ],
    ai: { used: true, model: 'gpt-5', overridden_by_gate: false },
  })
  assert.equal(contradictory.verdict, 'avoid')
  assert.equal(contradictory.ai.overridden_by_gate, true)
  assert.equal(contradictory.gate.passed, false)
  assert.deepEqual(contradictory.flaws.map(f => f.severity), ['high', 'medium', 'low'])

  // 3. Stale/delayed/unauthorized data forces "wait" over "do" and builds banners
  const delayedResponse = normalizeAnalyzeResponse({
    generated_at: '2026-12-16T18:00:00Z',
    stale: true,
    data_status: {
      source: 'schwab',
      delayed: true,
      quote_age_ms: 900_000,
      schwab_state: 'expired',
      notes: ['Fallback quotes are 15 minutes delayed.'],
    },
    results: [
      {
        target: { kind: 'option', underlying: 'AAPL', expiry: '2026-12-24', strike: 250, right: 'call' },
        verdict: 'do',
        confidence: 0.72,
        headline: 'Trend aligned',
        gate: { passed: true, failures: [] },
        risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 1, entry: 4.5, stop: 2.25, target: 9.0, max_loss: 450, break_even: 254.5 },
        facts: {
          backtest: { scorecard: null, note: 'No scorecard cached for this contract.' },
          option: {
            underlying_price: 248.0,
            strike: 250.0,
            distance_pct: 0.81,
            dte: 8,
            bid: 4.4,
            ask: 4.6,
            spread_pct: 0.0444,
            volume: 1200,
            open_interest: 5400,
            iv: 0.34,
            iv_percentile: 62,
            delta: 0.48,
            gamma: 0.04,
            theta: -0.18,
            vega: 0.12,
            expected_move: 7.2,
            break_even: 254.5,
            max_loss: 450,
            quote_age_ms: 900_000,
            source: 'webull_sandbox',
            delayed: true,
          },
        },
        ai: { used: false, model: null, overridden_by_gate: false, error: null },
      },
    ],
  })

  assert.equal(delayedResponse.stale, true)
  assert.equal(delayedResponse.dataStatus.unauthorized, true)
  assert.equal(delayedResponse.results[0].verdict, 'wait')
  assert.match(delayedResponse.results[0].reasoning_summary, /stale, delayed, or unauthorized/i)
  const bannerIds = delayedResponse.banners.map(b => b.id)
  assert.ok(bannerIds.includes('stale-data'))
  assert.ok(bannerIds.includes('delayed-data'))
  assert.ok(bannerIds.includes('unauthorized-data'))
  assert.ok(bannerIds.includes('status-note-0'))
})

test('buildDataBanners keeps Webull fallback informational when fresh and not delayed', () => {
  const status = normalizeDataStatus({ source: 'webull', delayed: false, schwab_state: 'unconfigured', notes: [] }, false)
  assert.equal(status.unauthorized, false)
  assert.equal(status.degraded, false)
  const banners = buildDataBanners(status, false, [])
  assert.equal(banners.length, 1)
  assert.equal(banners[0].id, 'webull-fallback')
  assert.equal(banners[0].severity, 'info')
})

test('runAnalyze handles 200, 404 unavailable, 422 validation, network error, and AbortError calmly', async () => {
  let seenUrl = ''
  let seenMethod = ''
  const okRes = await runAnalyze({ targets: [{ kind: 'stock', symbol: 'SPY' }], horizon: 'intraday' }, async (url, opts) => {
    seenUrl = url
    seenMethod = opts.method
    return {
      ok: true,
      status: 200,
      async json() {
        return {
          generated_at: '2026-12-16T18:00:00Z',
          stale: false,
          data_status: { source: 'webull', delayed: false, quote_age_ms: 400, schwab_state: 'ok', notes: [] },
          results: [{
            target: { kind: 'stock', symbol: 'SPY', side: 'long' },
            verdict: 'do',
            confidence: 0.8,
            headline: 'Clean setup',
            gate: { passed: true, failures: [] },
            risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 10 },
          }],
        }
      },
    }
  })
  assert.equal(seenUrl, ANALYZE_URL)
  assert.equal(seenMethod, 'POST')
  assert.equal(okRes.ok, true)
  assert.equal(okRes.data.results[0].verdict, 'do')

  const notFound = await runAnalyze({}, async () => ({ ok: false, status: 404, async json() { return { detail: 'Not Found' } } }))
  assert.equal(notFound.ok, false)
  assert.equal(notFound.unavailable, true)
  assert.match(notFound.error, /not available/i)

  const validationErr = await runAnalyze({}, async () => ({
    ok: false,
    status: 422,
    async json() { return { detail: [{ loc: ['body', 'targets'], msg: 'at most 5 items' }] } },
  }))
  assert.equal(validationErr.ok, false)
  assert.equal(validationErr.unavailable, false)
  assert.match(validationErr.error, /targets: at most 5 items/)

  const aborted = await runAnalyze({}, async () => {
    const err = new Error('Aborted')
    err.name = 'AbortError'
    throw err
  })
  assert.equal(aborted.ok, false)
  assert.equal(aborted.aborted, true)

  const netErr = await runAnalyze({}, async () => { throw new Error('Failed to fetch') })
  assert.equal(netErr.ok, false)
  assert.equal(netErr.unavailable, true)
})

test('Make a paper plan eligibility, payload builder, and AutomationDesk URL parser', () => {
  const doStock = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'aapl' },
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 10000, risk_pct: 0.01, risk_dollars: 100, quantity: 10 },
  })
  assert.equal(canMakePaperPlan(doStock).visible, true)
  assert.equal(canMakePaperPlan(doStock).enabled, true)

  const plan = buildPaperPlanPayload(doStock, { horizon: 'swing' })
  assert.deepEqual(plan, {
    symbol: 'AAPL',
    horizon: 'swing',
    interval: '1d',
    strategy: null,
    suggestedRiskPct: 0.01,
    targetKind: 'stock',
    option: null,
    autoStart: false,
    href: '/?source=automation&symbol=AAPL&horizon=swing&interval=1d&risk_pct=0.01',
  })

  // Wait verdict on a long stock with positive quantity is also allowed; horizon defaults interval cleanly.
  const waitStock = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'SPY', side: 'long' },
    verdict: 'wait',
    gate: { passed: true, failures: [] },
    risk: { risk_pct: 0.005, quantity: 5 },
  })
  const waitPlan = buildPaperPlanPayload(waitStock, { horizon: 'scalp' })
  assert.equal(waitPlan.symbol, 'SPY')
  assert.equal(waitPlan.horizon, 'scalp')
  assert.equal(waitPlan.interval, '1m')
  assert.equal(waitPlan.strategy, null)
  assert.equal(waitPlan.suggestedRiskPct, 0.005)
  assert.equal(waitPlan.targetKind, 'stock')
  assert.equal(waitPlan.autoStart, false)
  assert.equal(waitPlan.href, '/?source=automation&symbol=SPY&horizon=scalp&interval=1m&risk_pct=0.005')

  // Avoid verdict hides the button and returns null payload.
  const avoidStock = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'TSLA' },
    verdict: 'avoid',
    gate: { passed: false, failures: [{ code: 'spread', label: 'Wide spread' }] },
  })
  assert.equal(canMakePaperPlan(avoidStock).visible, false)
  assert.equal(canMakePaperPlan(avoidStock).enabled, false)
  assert.equal(buildPaperPlanPayload(avoidStock, { horizon: 'intraday' }), null)

  // Invalid symbol stays visible on wait/do but disabled.
  const badSym = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'BAD TICKER' },
    verdict: 'wait',
    gate: { passed: true, failures: [] },
  })
  assert.equal(canMakePaperPlan(badSym).visible, true)
  assert.equal(canMakePaperPlan(badSym).enabled, false)
  assert.equal(buildPaperPlanPayload(badSym), null)

  // URL parser for AutomationDesk pre-fill.
  const parsed = parseAutomationPlanParams('?source=automation&symbol=msft&horizon=intraday&interval=15m&risk_pct=0.015')
  assert.deepEqual(parsed, {
    symbol: 'MSFT',
    horizon: 'intraday',
    interval: '15m',
    riskPct: 0.015,
    prefilled: true,
  })

  const parsedDefaultInterval = parseAutomationPlanParams('?source=automation&symbol=QQQ&horizon=swing')
  assert.equal(parsedDefaultInterval.interval, '1d')
  assert.equal(parsedDefaultInterval.riskPct, null)
  assert.equal(parsedDefaultInterval.prefilled, true)

  const parsedEmpty = parseAutomationPlanParams('?source=automation')
  assert.equal(parsedEmpty.prefilled, false)
  assert.equal(parsedEmpty.symbol, null)
})

test('the LIVE Analyzer is stock-only, also after Reset', () => {
  assert.equal(allowedMode('portfolio', true), 'stock_only')
  assert.equal(allowedMode('stock_only', true), 'stock_only')
  assert.equal(allowedMode('portfolio', false), 'portfolio')
  const source = readFileSync(new URL('./components/Analyzer.vue', import.meta.url), 'utf8')
  const body = name => source.slice(source.indexOf(`function ${name}(`), source.indexOf('\n}\n', source.indexOf(`function ${name}(`)))
  assert.match(body('resetForm'), /analysisMode\.value = allowedMode\(DEFAULT_ANALYSIS_MODE, IS_LIVE\)/)
  assert.match(body('setAnalysisMode'), /if \(IS_LIVE \|\|/)
  assert.match(body('buildCurrentInput'), /const mode = allowedMode\(analysisMode\.value, IS_LIVE\)/)
  assert.doesNotMatch(body('buildCurrentInput'), /mode: analysisMode/)
  assert.match(body('handleSwitchMode'), /IS_LIVE/)
  const result = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')
  assert.match(result, /v-if="!IS_LIVE && nextAction\?\.kind === 'switch_portfolio'"/)
})

test('Analyzer.vue and AnalyzerResult.vue enforce accessibility, disclaimers, and gate/AI copy', async () => {
  const analyzerSrc = readFileSync(new URL('./components/Analyzer.vue', import.meta.url), 'utf8')
  const resultSrc = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')
  const deskSrc = readFileSync(new URL('./components/AutomationDesk.vue', import.meta.url), 'utf8')

  // Accessibility & calm states in Analyzer.vue
  assert.match(analyzerSrc, /aria-live="polite"/, 'results region must announce updates via aria-live="polite"')
  assert.match(analyzerSrc, /data-testid="analyzer-cancel"/, 'running analysis must expose an abort/cancel control')
  assert.match(analyzerSrc, /Decision support only/i)
  assert.match(analyzerSrc, /paper trading only/i)
  assert.match(analyzerSrc, /MAX_REASONING_LENGTH/)

  // Verdict card invariants in AnalyzerResult.vue
  assert.match(resultSrc, /GATE FAILED/)
  assert.match(resultSrc, /role="alert"/)
  assert.match(resultSrc, /AI was overruled by the safety gates/)
  assert.match(resultSrc, /Make a paper plan/)
  assert.match(resultSrc, /v-if="planEligibility\.visible"/)
  assert.match(resultSrc, /Decision support only/i)
  assert.match(resultSrc, /Paper trading only/i)

  // AutomationDesk consumes pre-fill query params without auto-starting
  assert.match(deskSrc, /parseAutomationPlanParams/)

  // Medium #5: Analyzer initializes from route symbol prop / query parameter; StandingAutomation omits expiry_day
  const appSrc = readFileSync(new URL('./App.vue', import.meta.url), 'utf8')
  const standingSrc = readFileSync(new URL('./components/StandingAutomation.vue', import.meta.url), 'utf8')
  assert.match(analyzerSrc, /initialSymbol/)
  assert.match(analyzerSrc, /resolveInitialSymbol/)
  assert.match(appSrc, /<Analyzer[^>]*:initial-symbol="route\.symbol"/)
  assert.doesNotMatch(standingSrc, /value="expiry_day"/)
})

test('HIGH 6: option unit formatting avoids 100x errors for iv_percentile, spread_pct, and iv', async () => {
  const resultSrc = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')

  // (a) iv_percentile is 0..100: 1st-percentile IV renders "1%", never "100%"
  assert.equal(formatIvPercentile(1), '1%')
  assert.equal(formatIvPercentile(0), '0%')
  assert.equal(formatIvPercentile(62), '62%')
  assert.equal(formatIvPercentile(100), '100%')
  assert.equal(formatIvPercentile(null), '—')
  assert.doesNotMatch(resultSrc, /iv_percentile\s*>\s*0\s*&&\s*o\.iv_percentile\s*<=\s*1/)
  assert.match(resultSrc, /formatIvPercentile\(o\.iv_percentile\)/)

  // (b) spread_pct is percent units: 4.878 renders "4.88%", never "487.80%"
  assert.equal(formatSpreadPct(4.878), '4.88%')
  assert.equal(formatSpreadPct(0.25), '0.25%')
  assert.equal(formatSpreadPct(null), '—')
  assert.doesNotMatch(resultSrc, /formatRatioOrPercent\(\s*o\.spread_pct[\s\S]*?defaultFraction:\s*true/)
  assert.match(resultSrc, /formatSpreadPct\(o\.spread_pct\)/)

  // (c) iv is always a fraction: 5.2 renders "520.00%", never flipped to "5.20%"
  assert.equal(formatImpliedVolatility(5.2), '520.00%')
  assert.equal(formatImpliedVolatility(0.34), '34.00%')
  assert.equal(formatImpliedVolatility(null), '—')
  assert.equal(formatRatioOrPercent(5.2, { defaultFraction: true }), '520.00%')
  assert.match(resultSrc, /formatImpliedVolatility\(o\.iv\)/)
})

test('HIGH 7: Make a paper plan preserves side and enables only long stocks with verdict do/wait and quantity > 0', async () => {
  const resultSrc = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')

  // Short stock: side preserved, button visible but disabled with clear explanation
  const shortStock = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'NVDA', side: 'short' },
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 15 },
  })
  assert.equal(shortStock.target.side, 'short')
  const shortPlan = canMakePaperPlan(shortStock)
  assert.equal(shortPlan.visible, true)
  assert.equal(shortPlan.enabled, false)
  assert.equal(shortPlan.reason, UNSUPPORTED_PAPER_PLAN_REASON)
  assert.equal(buildPaperPlanPayload(shortStock, { horizon: 'intraday' }), null)

  // Option contract: button visible but disabled with clear explanation
  const longOpt = normalizeAnalyzeResult({
    target: { kind: 'option', underlying: 'SPY', expiry: '2026-12-24', strike: 600, right: 'call' },
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 2 },
  })
  const optPlan = canMakePaperPlan(longOpt)
  assert.equal(optPlan.visible, true)
  assert.equal(optPlan.enabled, false)
  assert.equal(optPlan.reason, UNSUPPORTED_PAPER_PLAN_REASON)
  assert.equal(buildPaperPlanPayload(longOpt, { horizon: 'intraday' }), null)

  // Long stock with quantity 0 or missing quantity: disabled
  const zeroQtyStock = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'AAPL', side: 'long' },
    verdict: 'wait',
    gate: { passed: true, failures: [] },
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 0 },
  })
  assert.equal(zeroQtyStock.target.side, 'long')
  assert.equal(canMakePaperPlan(zeroQtyStock).visible, true)
  assert.equal(canMakePaperPlan(zeroQtyStock).enabled, false)
  assert.equal(buildPaperPlanPayload(zeroQtyStock, { horizon: 'intraday' }), null)

  const missingQtyStock = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'AAPL' },
    verdict: 'wait',
    gate: { passed: true, failures: [] },
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250 },
  })
  assert.equal(missingQtyStock.target.side, 'long')
  assert.equal(canMakePaperPlan(missingQtyStock).enabled, false)

  // Disabled reason is visibly rendered in AnalyzerResult.vue
  assert.match(resultSrc, /analyzer-plan-reason/)
  assert.match(resultSrc, /planEligibility\.reason/)
})

test('MEDIUM 10: normalizeGate fails closed, quantity <= 0 downgrades do to wait, and green styling requires gate.passed === true', async () => {
  const resultSrc = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')

  // normalizeGate fails closed on missing, null, empty, or non-boolean passed
  for (const rawGate of [undefined, null, {}, { passed: 'yes' }, { passed: 1 }, { passed: true, failures: [{ code: 'x', label: 'X' }] }]) {
    const g = normalizeGate(rawGate)
    assert.equal(g.passed, false)
    assert.ok(g.failures.length > 0)
  }
  assert.equal(normalizeGate({ passed: true, failures: [] }).passed, true)

  // Missing gate is treated as failed with a note and cannot yield "do"
  const missingGate = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'AAPL', side: 'long' },
    verdict: 'do',
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 10 },
  })
  assert.equal(missingGate.gate.passed, false)
  assert.equal(missingGate.gate.failures[0].code, 'missing_gate')
  assert.match(missingGate.reasoning_summary, /missing/i)
  assert.notEqual(missingGate.verdict, 'do')
  assert.notEqual(missingGate.verdictMeta.tone, 'good')

  const nullGate = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'AAPL', side: 'long' },
    verdict: 'do',
    gate: null,
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 10 },
  })
  assert.equal(nullGate.gate.passed, false)
  assert.notEqual(nullGate.verdict, 'do')
  assert.notEqual(nullGate.verdictMeta.tone, 'good')

  // "do" with quantity 0 or missing quantity downgrades to "wait"
  const zeroQtyDo = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'AAPL', side: 'long' },
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250, quantity: 0 },
  })
  assert.equal(zeroQtyDo.verdict, 'wait')
  assert.equal(zeroQtyDo.verdictMeta.tone, 'warn')
  assert.match(zeroQtyDo.reasoning_summary, /size is 0/i)

  const missingQtyDo = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'AAPL', side: 'long' },
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 25000, risk_pct: 0.01, risk_dollars: 250 },
  })
  assert.equal(missingQtyDo.verdict, 'wait')
  assert.equal(missingQtyDo.verdictMeta.tone, 'warn')

  // Presentation guard refuses green "good" styling on raw/un-normalized objects unless gate.passed === true and qty > 0
  assert.notEqual(
    presentResultVerdict({ verdict: 'do', verdictMeta: VERDICT_META.do, gate: null, risk: { quantity: 10 } }).tone,
    'good',
  )
  assert.notEqual(
    presentResultVerdict({ verdict: 'do', verdictMeta: VERDICT_META.do, gate: { passed: false, failures: [] }, risk: { quantity: 10 } }).tone,
    'good',
  )
  assert.equal(
    presentResultVerdict({ verdict: 'do', verdictMeta: VERDICT_META.do, gate: { passed: true, failures: [] }, risk: { quantity: 0 } }).tone,
    'warn',
  )
  assert.equal(
    presentResultVerdict({ verdict: 'do', verdictMeta: VERDICT_META.do, gate: { passed: true, failures: [] }, risk: { quantity: 5 } }).tone,
    'good',
  )

  assert.match(resultSrc, /normalizeGate\(/)
  assert.match(resultSrc, /presentResultVerdict\(/)
})

test('LOW 14: formatFactValue formats bid_size, ask_size, and extension_atr without dollar signs while preserving money fields', async () => {
  const resultSrc = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')

  assert.equal(prettyFactKey('bid_size'), 'Bid size')
  assert.equal(prettyFactKey('extension_atr'), 'Extension ATR')

  assert.equal(formatFactValue('bid_size', 400), '400')
  assert.equal(formatFactValue('ask_size', 1200), '1,200')
  assert.equal(formatFactValue('size', 50), '50')
  assert.equal(formatFactValue('extension_atr', 2.35), '+2.35× ATR')
  assert.equal(formatFactValue('extension_atr', -1.4), '−1.40× ATR')
  assert.equal(formatFactValue('stop_atr', 1.5), '1.50× ATR')

  // Dollar fields remain formatted as currency
  assert.equal(formatFactValue('bid', 149.95), '$149.95')
  assert.equal(formatFactValue('ask', 150.05), '$150.05')
  assert.equal(formatFactValue('atr', 2.45), '$2.45')
  assert.equal(formatFactValue('spread_pct', 4.878), '4.88%')

  assert.match(resultSrc, /formatFactValue/)
  assert.doesNotMatch(resultSrc, /function formatFactValue\(/)
})

test('LOW 15: formatTargetLabel preserves up to 3 decimal places on option strikes', () => {
  assert.equal(
    formatTargetLabel({ kind: 'option', underlying: 'SPY', expiry: '2026-12-24', strike: 250.125, right: 'call' }),
    'SPY 2026-12-24 $250.125 Call',
  )
  assert.equal(
    formatTargetLabel({ kind: 'option', underlying: 'AAPL', expiry: '2026-12-24', strike: 250.5, right: 'put' }),
    'AAPL 2026-12-24 $250.5 Put',
  )
  assert.equal(
    formatTargetLabel({ kind: 'option', underlying: 'AAPL', expiry: '2026-12-24', strike: 250, right: 'call' }),
    'AAPL 2026-12-24 $250 Call',
  )
})

test('LOW 16: client validators mirror backend/analyzer_routes.py ticker, expiry range, and portfolio_id rules', () => {
  const fixedNow = new Date('2026-12-16T15:00:00Z') // 2026-12-16 ET
  assert.equal(MAX_EXPIRY_YEARS, 3)

  // Stock symbol pattern: ^[A-Z]{1,5}(?:[.-][A-Z]{1,2})?$
  for (const okSym of ['A', 'AAPL', 'GOOGL', 'BRK.B', 'BF-B', 'BRK.AB']) {
    assert.equal(isValidAnalyzerStockSymbol(okSym), true, okSym)
    assert.equal(validateTarget({ kind: 'stock', symbol: okSym }, { now: fixedNow }).ok, true, okSym)
  }
  for (const badSym of ['AAPL261224C00250000', 'S0', 'ABCDEF', '123', '$AAPL', 'A.B.C', 'BRK.ABC']) {
    assert.equal(isValidAnalyzerStockSymbol(badSym), false, badSym)
    assert.equal(validateTarget({ kind: 'stock', symbol: badSym }, { now: fixedNow }).ok, false, badSym)
  }

  // Option root pattern: ^[A-Z]{1,5}(?:\.[A-Z])?$
  for (const okRoot of ['A', 'AAPL', 'BRK.B']) {
    assert.equal(isValidAnalyzerOptionRoot(okRoot), true, okRoot)
    assert.equal(
      validateTarget({ kind: 'option', underlying: okRoot, expiry: '2026-12-24', strike: 50, right: 'call' }, { now: fixedNow }).ok,
      true,
      okRoot,
    )
  }
  for (const badRoot of ['BF-B', 'BRK.AB', 'AAPL261224C', 'ABCDEF', '123']) {
    assert.equal(isValidAnalyzerOptionRoot(badRoot), false, badRoot)
    assert.equal(
      validateTarget({ kind: 'option', underlying: badRoot, expiry: '2026-12-24', strike: 50, right: 'call' }, { now: fixedNow }).ok,
      false,
      badRoot,
    )
  }

  // Expiry date range: Eastern today .. today + 366 * 3 days
  const bounds = expiryDateBounds(fixedNow)
  assert.equal(bounds.min, '2026-12-16')
  assert.equal(bounds.max, '2029-12-18')
  assert.equal(validateExpiryDate('2026-12-16', { now: fixedNow }).ok, true) // 0DTE allowed
  assert.equal(validateExpiryDate('2026-12-15', { now: fixedNow }).ok, false) // yesterday rejected
  assert.equal(validateExpiryDate('2020-01-17', { now: fixedNow }).ok, false)
  assert.equal(validateExpiryDate(bounds.max, { now: fixedNow }).ok, true)
  assert.equal(validateExpiryDate('2029-12-19', { now: fixedNow }).ok, false) // > 3 years rejected
  assert.equal(validateExpiryDate('2099-01-16', { now: fixedNow }).ok, false)
  assert.equal(
    validateTarget({ kind: 'option', underlying: 'AAPL', expiry: '2020-01-17', strike: 250, right: 'call' }, { now: fixedNow }).ok,
    false,
  )
  assert.equal(
    validateTarget({ kind: 'option', underlying: 'AAPL', expiry: '2099-01-16', strike: 250, right: 'call' }, { now: fixedNow }).ok,
    false,
  )

  // portfolio_id matches UUID_OR_LIVE
  assert.equal(isValidPortfolioId('live'), true)
  assert.equal(isValidPortfolioId('550e8400-e29b-41d4-a716-446655440000'), true)
  assert.equal(isValidPortfolioId('550E8400-E29B-41D4-A716-446655440000'), true)
  assert.equal(isValidPortfolioId('book-123'), false)
  assert.equal(isValidPortfolioId('../../etc'), false)
  assert.equal(isValidPortfolioId('550e8400e29b41d4a716446655440000'), false)

  const livePortfolio = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'AAPL' }],
    horizon: 'swing',
    portfolio_id: 'live',
  }, { now: fixedNow })
  assert.equal(livePortfolio.ok, true)
  assert.equal(livePortfolio.normalized.portfolio_id, 'live')

  const badPortfolio = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'AAPL' }],
    horizon: 'swing',
    portfolio_id: 'book-123',
  }, { now: fixedNow })
  assert.equal(badPortfolio.ok, false)
  assert.ok(badPortfolio.errors.portfolio_id)

  const pathTraversalPortfolio = validateAnalyzeInput({
    targets: [{ kind: 'stock', symbol: 'AAPL' }],
    horizon: 'swing',
    portfolio_id: '../../etc',
  }, { now: fixedNow })
  assert.equal(pathTraversalPortfolio.ok, false)
  assert.ok(pathTraversalPortfolio.errors.portfolio_id)
})

test('Milestone 1: Stock only mode omits portfolio_id, preserves DO without quantity, and normalizes assessment/recovery', async () => {
  const analyzerSrc = readFileSync(new URL('./components/Analyzer.vue', import.meta.url), 'utf8')
  const resultSrc = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')

  // Explicit stock_only request omits portfolio_id even if passed.
  const stockOnlyReq = buildAnalyzeRequest({
    targets: [{ kind: 'stock', symbol: 'nvda' }],
    horizon: 'swing',
    mode: 'stock_only',
    portfolio_id: 'live',
    refresh_history: true,
  })
  assert.equal(stockOnlyReq.ok, true)
  assert.equal(stockOnlyReq.payload.mode, 'stock_only')
  assert.equal('portfolio_id' in stockOnlyReq.payload, false)
  assert.equal(stockOnlyReq.payload.refresh_history, true)

  // Invalid mode rejected.
  const badMode = buildAnalyzeRequest({
    targets: [{ kind: 'stock', symbol: 'nvda' }],
    horizon: 'swing',
    mode: 'margin_yolo',
  })
  assert.equal(badMode.ok, false)
  assert.ok(badMode.errors.mode)

  // Stock only DO with risk: null stays green DO (does not downgrade for missing quantity).
  const stockOnlyResp = normalizeAnalyzeResponse({
    generated_at: '2026-12-21T15:00:00Z',
    mode: 'stock_only',
    cached: false,
    stale: false,
    data_status: { source: 'schwab', delayed: false, quote_age_ms: 400, schwab_state: 'ok', notes: [] },
    results: [{
      target: { kind: 'stock', symbol: 'NVDA', side: 'long' },
      mode: 'stock_only',
      verdict: 'do',
      confidence: 0.78,
      headline: 'Trend aligned with clean ATR structure.',
      gate: { passed: true, failures: [] },
      risk: null,
      plan: { entry: 135.02, stop: 130.0, target: 145.0, break_even: 135.03, exit_profile: { horizon: 'swing' } },
      assessment: {
        mode: 'stock_only',
        verdict: 'do',
        category: 'actionable',
        primary_reason: 'Trend aligned with clean ATR structure.',
        next_action: { kind: 'switch_portfolio', label: 'Switch to My portfolio for sizing.', retry_helps: false, retry_note: '' },
        market: { status: 'pass', verdict: 'do', gate_passed: true, failures: [], summary: 'Market gates passed.' },
        portfolio: null,
        data: { status: 'ok', quote_source: 'schwab', history_status: 'recovered', history_recovered: true, history_bars: 260, history_interval: '1d' },
      },
      ai: { used: true, model: 'gpt-test', overridden_by_gate: false, error: null },
    }],
  })
  assert.equal(stockOnlyResp.mode, 'stock_only')
  assert.equal(stockOnlyResp.cached, false)
  const r0 = stockOnlyResp.results[0]
  assert.equal(r0.verdict, 'do')
  assert.equal(r0.verdictMeta.tone, 'good')
  assert.equal(r0.risk, null)
  assert.equal(r0.plan.entry, 135.02)
  assert.equal(r0.assessment.portfolio, null)
  assert.equal(r0.assessment.data.history_recovered, true)
  assert.equal(canMakePaperPlan(r0).visible, false)

  // Portfolio mode STILL requires quantity > 0 for DO.
  const portZero = normalizeAnalyzeResult({
    target: { kind: 'stock', symbol: 'NVDA', side: 'long' },
    mode: 'portfolio',
    verdict: 'do',
    gate: { passed: true, failures: [] },
    risk: { equity: 1000, risk_pct: 0.01, risk_dollars: 10, quantity: 0 },
  })
  assert.equal(portZero.verdict, 'wait')
  assert.equal(portZero.verdictMeta.tone, 'warn')

  // UI invariants: mode toggle, mode switch invalidates & ignores late responses without emitting global select,
  // primary reason + retry button + separated market/data/portfolio sections.
  assert.match(analyzerSrc, /data-testid="analyzer-mode-toggle"/)
  assert.match(analyzerSrc, /function invalidateResults/)
  assert.match(analyzerSrc, /seq !== requestSeq/)
  assert.match(analyzerSrc, /Never emit 'select'/)
  assert.match(resultSrc, /data-testid="analyzer-mode-badge"/)
  assert.match(resultSrc, /data-testid="analyzer-primary-reason"/)
  assert.match(resultSrc, /data-testid="analyzer-retry-btn"/)
  assert.match(resultSrc, /data-testid="analyzer-market-assessment"/)
  assert.match(resultSrc, /data-testid="analyzer-data-availability"/)
  assert.match(resultSrc, /v-if="!isStockOnly && risk"/)
})


// ------------------------------------------------------------------- Prompt 87 (R3 findings)

function p87Result(over = {}) {
  const { data = {}, assessment = {}, ...rest } = over
  return {
    target: { kind: 'stock', symbol: 'AAPL', side: 'long' },
    verdict: 'do',
    confidence: 0.55,
    confidence_basis: 'rule',
    headline: 'Do (paper): AAPL passes the gates.',
    gate: { passed: true, failures: [] },
    risk: { equity: 100000, risk_pct: 0.01, risk_dollars: 1000, quantity: 100, entry: 50, stop: 48, target: 53, loss_at_stop: 201, max_loss: null, notional: 5000 },
    assessment: { verdict: 'do', category: 'actionable', primary_reason: 'Passes.', market: { status: 'pass', verdict: 'do', gate_passed: true, failures: [] }, data: { status: 'ok', ...data }, ...assessment },
    ...rest,
  }
}

const p87Bad = p87Result({
  target: { kind: 'stock', symbol: 'ZZZZ', side: 'long' },
  verdict: 'wait',
  gate: { passed: false, failures: [{ code: 'no_quote', label: 'No quote', detail: '' }] },
  assessment: { category: 'insufficient_data', market: { verdict: 'wait', gate_passed: false, data_only: true, failures: [{ code: 'no_quote', label: 'No quote' }] } },
  data: { status: 'unavailable' },
})

test('Z8: each target keeps its own verdict when another target has no data', () => {
  const response = normalizeAnalyzeResponse({
    stale: true,
    data_status: { source: 'schwab', delayed: false, schwab_state: 'ok', notes: [] },
    results: [p87Result(), p87Bad],
  })
  assert.deepEqual(response.results.map(r => r.verdict), ['do', 'wait'])
  assert.equal(response.results[0].verdictMeta.tone, 'good')
  assert.equal(response.results[0].assessment.category, 'actionable')
  const banner = response.banners.find(b => b.id === 'stale-data')
  assert.match(banner.detail, /ZZZZ/)
  assert.doesNotMatch(banner.detail, /AAPL/)
  // AZ-7: a rate-limited target is named in the same banner.
  const limited = { ...p87Bad, assessment: { ...p87Bad.assessment, data: { status: 'rate_limited' } } }
  const other = normalizeAnalyzeResponse({ stale: true, results: [p87Result(), limited] })
  assert.match(other.banners.find(b => b.id === 'stale-data').detail, /^ZZZZ: /)
})

test('Z8: a target whose own data is bad never shows DO, and its card tells one story', () => {
  for (const status of ['stale', 'delayed', 'unauthorized', 'unavailable', 'unsupported', 'missing_history', 'stale_history', 'error', 'rate_limited']) {
    const held = normalizeAnalyzeResult(p87Result({ data: { status } }))
    assert.equal(held.verdict, 'wait', status)
    assert.equal(held.assessment.verdict, 'wait')
    assert.notEqual(held.assessment.category, 'actionable')
    assert.equal(held.assessment.market.verdict, 'wait')
    assert.doesNotMatch(held.headline, /^Do/)
  }
  // Without a per-target assessment the response-level flags still protect the verdict.
  const legacy = p87Result()
  delete legacy.assessment
  assert.equal(normalizeAnalyzeResult(legacy, { stale: true }).verdict, 'wait')
})

test('Z8: a missing gate or a data-only gate failure reads as WAIT, never AVOID', () => {
  assert.equal(normalizeAnalyzeResult(p87Result({ gate: null })).verdict, 'wait')
  assert.equal(presentResultVerdict(p87Result({ gate: null })).verdict, 'wait')
  const dataOnly = p87Result({
    gate: { passed: false, failures: [{ code: 'no_atr', label: 'No ATR' }] },
    assessment: { market: { verdict: 'wait', gate_passed: false, data_only: true, failures: [] } },
  })
  assert.equal(normalizeAnalyzeResult(dataOnly).verdict, 'wait')
})

test('Z9, Z10, Z11, Z18, Z27, Z34: new facts survive normalization', () => {
  const r = normalizeAnalyzeResult(p87Result({
    target: { kind: 'option', underlying: 'AAPL', expiry: '2026-12-24', strike: 51, right: 'call' },
    risk: {
      equity: 4000, risk_pct: 0.01, risk_dollars: 40, quantity: 0, loss_at_stop: 0, max_loss: 0, notional: 0,
      small_portfolio_override: { enabled: false, quantity: 1, premium: 300, premium_pct: 7.5, loss_at_stop: 107.5, stop_risk_pct: 2.69, reason: null },
    },
    plan: { entry: 3, stop: 1.95, target: 4.5, reward_risk: 1.43 },
    facts: {
      earnings: { status: 'scheduled', date: '2026-12-22', days_away: 6, inside_hold: true },
      option: { iv: 0.3, iv_percentile: null, iv_recent_rank: 60, iv_samples: 5, iv_history_days: 0.4, expected_move_hold: 1.2, hold_days_used: 2, theta_hold_pct: 12.5, leaps: false },
    },
    assessment: { portfolio: { status: 'concentrated', holding: { direction: 'up', shares: 300, contracts: 0, value: 15000, pct_of_equity: 15, max_pct: 20 }, open_positions: 2, max_positions: 5, summary: 'x' } },
  }))
  assert.equal(r.risk.loss_at_stop, 0)
  assert.equal(r.risk.small_portfolio_override.premium, 300)
  assert.equal(r.plan.reward_risk, 1.43)
  assert.equal(r.facts.earnings.date, '2026-12-22')
  assert.equal(r.facts.option.iv_recent_rank, 60)
  assert.equal(r.facts.option.iv_history_days, 0.4)
  assert.equal(r.facts.option.expected_move_hold, 1.2)
  assert.equal(r.assessment.portfolio.status, 'concentrated')
  assert.equal(r.assessment.portfolio.holding.pct_of_equity, 15)
  assert.equal(r.assessment.portfolio.max_positions, 5)
})

test('Z16: a rule score is not shown as a percentage and a data gap shows none', () => {
  assert.deepEqual(presentConfidence({ confidence: 0.55, confidence_basis: 'rule' }), { value: 'Rule-based', note: 'Fixed rules, not a probability' })
  assert.deepEqual(presentConfidence({ confidence: 0.8, confidence_basis: 'model' }), { value: '80%', note: 'AI estimate · not calibrated' })
  assert.equal(presentConfidence({ confidence: null, confidence_basis: null }).value, '—')
  const normalized = normalizeAnalyzeResult(p87Result({ confidence: null, confidence_basis: null }))
  assert.equal(normalized.confidence, null)
  assert.match(presentAiStatus({ used: false, error: 'skipped_missing_data' }), /skipped.*no charge/i)
  assert.doesNotMatch(presentAiStatus({ used: false, error: 'model_error:TimeoutError' }), /model_error/)
})

test('Z22: results age on screen and expire by horizon', () => {
  const at = 1_000_000
  const fresh = resultFreshness({ horizon: 'intraday', serverAgeMs: 0, receivedAt: at, now: at + 30_000 })
  assert.equal(fresh.ageMs, 30_000)
  assert.equal(fresh.expired, false)
  assert.equal(resultFreshness({ horizon: 'intraday', serverAgeMs: 0, receivedAt: at, now: at + 2 * 3600_000 }).expired, true)
  // A cached answer starts with the age the server reported.
  assert.equal(resultFreshness({ horizon: 'swing', serverAgeMs: 90_000, receivedAt: at, now: at }).ageMs, 90_000)
  const limits = ['scalp', 'intraday', 'swing', 'long_term'].map(horizon => resultFreshness({ horizon, serverAgeMs: 0, receivedAt: at, now: at }).limitMs)
  assert.deepEqual([...limits].sort((a, b) => a - b), limits)
  // Option premiums move faster than the horizon: a long-dated idea still expires within minutes.
  assert.ok(resultFreshness({ horizon: 'long_term', hasOption: true, serverAgeMs: 0, receivedAt: at, now: at }).limitMs < limits[3])
  const expired = canMakePaperPlan(normalizeAnalyzeResult(p87Result()), { horizon: 'intraday', expired: true })
  assert.equal(expired.enabled, false)
  assert.match(expired.reason, /run it again/i)
  assert.equal(buildPaperPlanPayload(normalizeAnalyzeResult(p87Result()), { horizon: 'intraday', expired: true }), null)
  assert.equal(normalizeAnalyzeResponse({ age_ms: 90_000 }).ageMs, 90_000)
})

test('Z28: quote timestamps are times, not durations', () => {
  const ms = Date.UTC(2026, 11, 22, 15, 30)
  for (const key of ['quote_time_ms', 'recv_ts_ms']) {
    assert.match(formatFactValue(key, ms), /Dec 22/)
    assert.doesNotMatch(formatFactValue(key, ms), /h \d+m/)
  }
  assert.equal(formatFactValue('quote_age_ms', 2400), '2.4 s')
  assert.equal(formatQuoteAge(3 * 86_400_000 + 4 * 3_600_000), '3d 4h')
})

test('Z34: data gaps and sizing are not presented as a failed safety gate', () => {
  const view = (gate, market) => presentGate(normalizeAnalyzeResult(p87Result({ verdict: 'wait', gate, assessment: { category: 'x', market } })))
  assert.equal(view({ passed: true, failures: [] }, { gate_passed: true, failures: [] }).kind, 'passed')
  const quote = [{ code: 'no_quote', label: 'No quote' }]
  assert.equal(view({ passed: false, failures: quote }, { gate_passed: false, data_only: true, failures: quote }).kind, 'data')
  assert.equal(view({ passed: false, failures: [{ code: 'size_zero', label: 'Size' }] }, { gate_passed: true, failures: [] }).kind, 'sizing')
  const spread = [{ code: 'spread_pct_too_wide', label: 'Spread too wide' }]
  assert.equal(view({ passed: false, failures: spread }, { gate_passed: false, data_only: false, failures: spread }).kind, 'failed')
  assert.equal(presentGate({ gate: null }).kind, 'data')
  // AZ-10: a portfolio that could not be read is not a size that does not fit.
  assert.equal(view({ passed: false, failures: [{ code: 'no_equity', label: 'No equity' }] }, { gate_passed: true, failures: [] }).kind, 'portfolio')
})

test('Z26, Z34: portfolio read failures have their own category and no emoji icons remain', () => {
  assert.equal(presentCategory('portfolio_unavailable').category, 'portfolio_unavailable')
  const emoji = /\p{Emoji_Presentation}|[\u23f8\u26a0\u2139\u23f1]/u
  for (const key of ['actionable', 'setup_wait', 'setup_avoid', 'portfolio_constraint', 'portfolio_unavailable', 'market_closed',
    'insufficient_data', 'delayed_data', 'provider_auth', 'provider_error', 'unsupported_symbol']) {
    assert.doesNotMatch(presentCategory(key).icon, emoji, key)
  }
  for (const key of ['do', 'wait', 'avoid']) assert.doesNotMatch(presentVerdict(key).icon, emoji)
})

test('P87: result card and form wiring', async () => {
  const card = readFileSync(new URL('./components/AnalyzerResult.vue', import.meta.url), 'utf8')
  const form = readFileSync(new URL('./components/Analyzer.vue', import.meta.url), 'utf8')
  for (const label of ['Loss at stop', 'Max loss (premium)', 'Reward / risk', 'Position value', 'Earnings', 'DATA CHECK INCOMPLETE', 'SIZING']) {
    assert.ok(card.includes(label), `card must show ${label}`)
  }
  assert.match(card, /presentGate\(/)
  assert.match(card, /presentConfidence\(/)
  assert.match(card, /small_portfolio_override/)
  assert.match(card, /data-testid="analyzer-expired"/)
  assert.match(form, /resultFreshness\(/)
  assert.match(form, /clearInterval/)
  // Changing the hold, reasons or thesis invalidates the verdict that was built from them.
  assert.match(form, /watch\(\[holdDays, selectedReasons, reasoning\]/)
  assert.match(form, /symbolNotice/)
  // One paper-only line per page plus the footer line, not three per card.
  assert.equal((card.match(/Paper trading only/gi) || []).length, 1)
  // The SmokeTest finds the option card by these two classes.
  assert.match(card, /analyzer-kind-chip/)
  assert.match(card, /analyzer-greeks-grid/)
  assert.match(card, /PORTFOLIO NOT READ/)        // AZ-10
  assert.doesNotMatch(card, /quotes fresh/)       // AZ-11: a reused verdict says only that
})

test('an Analyze click waits for the portfolio and survives its first load', () => {
  assert.equal(awaitsPortfolio('portfolio', undefined), true)
  assert.equal(awaitsPortfolio('portfolio', 'id-a'), false)
  assert.equal(awaitsPortfolio('stock_only', undefined), false)

  const change = extra => portfolioChangeAction({ mode: 'portfolio', ...extra })
  assert.equal(change({ prevId: undefined, nextId: 'id-a', pending: true }), 'run')
  assert.equal(change({ prevId: undefined, nextId: 'id-a', pending: false }), 'none')   // cancelled or reset
  assert.equal(change({ prevId: undefined, nextId: undefined, pending: true }), 'none')
  assert.equal(change({ prevId: 'id-a', nextId: 'id-b' }), 'invalidate')
  assert.equal(change({ prevId: 'id-a', nextId: undefined }), 'invalidate')
  assert.equal(change({ prevId: 'id-a', nextId: 'id-a' }), 'none')
  assert.equal(portfolioChangeAction({ prevId: undefined, nextId: 'id-a', mode: 'stock_only', pending: true }), 'none')
  assert.equal(portfolioChangeAction({ prevId: 'id-a', nextId: 'id-b', mode: 'stock_only' }), 'none')
})
