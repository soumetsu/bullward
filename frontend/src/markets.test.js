import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  MARKET_PRIMERS,
  cryptoUsdToQty,
  durationImpact,
  eventPayoff,
  forexPreview,
  forexSessions,
  formatPriceByAsset,
  formatUsd,
  futuresPreview,
  yieldCurveToLines,
} from './markets.js'

test('formatPriceByAsset formats crypto, events, forex, futures, and bonds accurately', () => {
  assert.equal(formatPriceByAsset('events', 0.625), '62.5¢')
  assert.equal(formatPriceByAsset('forex', 1.08456, 'EUR/USD'), '1.08456')
  assert.equal(formatPriceByAsset('forex', 154.321, 'USD/JPY'), '154.321')
  assert.equal(formatPriceByAsset('crypto', 92500.5, 'BTC-USD'), '$92,500.50')
  assert.equal(formatPriceByAsset('crypto', 0.41235, 'DOGE-USD'), '$0.41235')
  assert.equal(formatPriceByAsset('fixed_income', 91.25), '$91.25')
  assert.equal(formatUsd(-1234.5, true), '-$1,234.50')
  assert.equal(formatUsd(1234.5, true), '+$1,234.50')
})

test('cryptoUsdToQty rounds fractional quantity down to step', () => {
  const qty = cryptoUsdToQty(500, 100000, 0.0001)
  assert.equal(qty, 0.005)
  assert.equal(cryptoUsdToQty(0, 100, 0.01), 0)
})

test('eventPayoff computes capped risk, max payout, net profit, and ROI', () => {
  const p = eventPayoff(0.4, 25)
  assert.deepEqual(p, {
    cost: 10,
    maxLoss: 10,
    payout: 25,
    netProfit: 15,
    roiPct: 150,
    impliedProbPct: 40,
  })
  assert.equal(eventPayoff(1.2, 10), null)
})

test('futuresPreview computes notional, margin, leverage, tick value, and stop risk', () => {
  const prev = futuresPreview({
    price: 6000,
    contracts: 2,
    multiplier: 5,
    initialMargin: 1550,
    tickSize: 0.25,
    tickValue: 1.25,
    stopPrice: 5980,
    equity: 20000,
  })
  assert.equal(prev.notional, 60000)
  assert.equal(prev.requiredMargin, 3100)
  assert.equal(prev.effectiveLeverage, 3)
  assert.equal(prev.dollarPerPoint, 10)
  assert.equal(prev.dollarPerTick, 2.5)
  assert.equal(prev.stopRisk, 200)
})

test('forexPreview computes micro-lot pip value, spread cost, stop risk, and USD margin for USD/JPY & crosses', () => {
  const prev = forexPreview({ symbol: 'EUR/USD', price: 1.1000, units: 10000, spreadPips: 1.2, stopPips: 20, leverage: 20 })
  assert.equal(prev.lots, 0.1)
  assert.equal(prev.pipValueUsd, 1)
  assert.equal(prev.spreadUsd, 1.2)
  assert.equal(prev.stopRiskUsd, 20)
  assert.equal(prev.notionalUsd, 11000)
  assert.equal(prev.requiredMargin, 550)

  const jpy = forexPreview({ symbol: 'USD/JPY', price: 150.0, units: 1000, spreadPips: 1.0, stopPips: 15, leverage: 10 })
  assert.equal(jpy.notionalUsd, 1000)
  assert.equal(jpy.requiredMargin, 100)
  assert.ok(Math.abs(jpy.pipValueUsd - 0.0667) < 0.001)

  const cross = forexPreview({ symbol: 'EUR/GBP', price: 0.85, units: 1000, spreadPips: 1.0, stopPips: 10, leverage: 10, quoteToUsd: 1.25 })
  assert.equal(cross.notionalUsd, 1062.5)
  assert.equal(cross.requiredMargin, 106.25)
  assert.equal(cross.pipValueUsd, 0.125)
})

test('durationImpact estimates +/-1% rate sensitivity', () => {
  const impact = durationImpact(10000, 16.5)
  assert.deepEqual(impact, { pctMove: 16.5, up1PctImpact: -1650, down1PctImpact: 1650 })
})

test('yieldCurveToLines produces BullChart line series and forexSessions flags overlap', () => {
  const lines = yieldCurveToLines({
    curve_today: [{ tenor: '2Y', yield: 4.1 }, { tenor: '10Y', yield: 4.5 }],
    curve_1m: [{ tenor: '2Y', yield: 4.2 }, { tenor: '10Y', yield: 4.4 }],
  })
  assert.equal(lines.length, 2)
  assert.equal(lines[0].id, 'today')
  assert.equal(lines[0].points.length, 2)
  assert.equal(forexSessions(new Date('2026-06-15T14:00:00Z')).overlap, true)
  assert.equal(forexSessions(new Date('2026-06-15T03:00:00Z')).tokyo, true)
  assert.equal(Object.keys(MARKET_PRIMERS).length, 5)
})
