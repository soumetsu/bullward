/** Pure calculation, formatting, and primer helpers for Multi-Asset workspaces (Prompt 100). */

export function formatPriceByAsset(assetClass, value, symbol = '') {
  const n = Number(value)
  if (!Number.isFinite(n)) return '—'
  if (assetClass === 'events') return (n * 100).toFixed(1) + '¢'
  if (assetClass === 'forex') {
    const digits = String(symbol).toUpperCase().includes('JPY') ? 3 : 5
    return n.toFixed(digits)
  }
  if (assetClass === 'crypto') {
    if (n >= 1000) return '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    if (n >= 1) return '$' + n.toFixed(3)
    return '$' + n.toFixed(5)
  }
  if (assetClass === 'futures') return n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 })
  return '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export function formatUsd(value, signed = false) {
  const n = Number(value)
  if (!Number.isFinite(n)) return '—'
  const sign = n < 0 ? '-' : (signed && n > 0 ? '+' : '')
  return sign + '$' + Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** Crypto: convert USD stake to fractional coin qty rounded down to step. */
export function cryptoUsdToQty(usdAmount, price, step = 0.0001) {
  const usd = Number(usdAmount), px = Number(price), st = Number(step)
  if (!(usd > 0) || !(px > 0) || !(st > 0)) return 0
  return Math.floor((usd / px) / st) * st
}

/** Events: calculate exact binary payoff box (max loss, max payout, net profit, ROI %). */
export function eventPayoff(price, contracts) {
  const p = Number(price), q = Math.floor(Number(contracts))
  if (!(p > 0 && p < 1) || !(q > 0)) return null
  const cost = Number((p * q).toFixed(2))
  const payout = Number((1.0 * q).toFixed(2))
  const netProfit = Number((payout - cost).toFixed(2))
  const roiPct = Number(((netProfit / cost) * 100).toFixed(1))
  return { cost, maxLoss: cost, payout, netProfit, roiPct, impliedProbPct: Number((p * 100).toFixed(1)) }
}

/** Futures: calculate notional exposure, initial margin, effective leverage, and dollar risk at stop. */
export function futuresPreview({ price, contracts, multiplier, initialMargin, tickSize, tickValue, stopPrice, equity }) {
  const px = Number(price), qty = Math.floor(Number(contracts)), mult = Number(multiplier)
  const im = Number(initialMargin) * qty
  if (!(px > 0) || !(qty > 0) || !(mult > 0)) return null
  const notional = Number((px * mult * qty).toFixed(2))
  const effectiveLeverage = Number(equity) > 0 ? Number((notional / Number(equity)).toFixed(2)) : null
  const dollarPerPoint = Number((mult * qty).toFixed(2))
  const dollarPerTick = tickValue ? Number((Number(tickValue) * qty).toFixed(2)) : (tickSize ? Number((Number(tickSize) * mult * qty).toFixed(2)) : null)
  const stopRisk = Number(stopPrice) > 0 ? Number((Math.abs(px - Number(stopPrice)) * mult * qty).toFixed(2)) : null
  return { notional, requiredMargin: Number(im.toFixed(2)), effectiveLeverage, dollarPerPoint, dollarPerTick, stopRisk }
}

/** Forex: lot size (units), USD pip value, spread cost in USD, and stop risk in USD. */
export function forexPreview({ symbol, price, units, spreadPips, stopPips, leverage = 20, quoteToUsd = null }) {
  const px = Number(price), u = Number(units)
  if (!(px > 0) || !(u > 0)) return null
  const sym = String(symbol).toUpperCase()
  const isJpy = sym.includes('JPY')
  const pip = isJpy ? 0.01 : 0.0001
  const baseUsd = sym.startsWith('USD/')
  const quoteUsd = sym.endsWith('/USD')
  // Quote currency -> USD rate: 1 for */USD, 1/px for USD/*, explicit quoteToUsd for crosses (e.g. EUR/GBP via GBP/USD).
  const qToUsd = quoteUsd ? 1 : (baseUsd ? (1 / px) : (Number(quoteToUsd) > 0 ? Number(quoteToUsd) : null))
  const pipValueUsd = qToUsd != null ? Number((pip * u * qToUsd).toFixed(4)) : null
  const spreadUsd = (pipValueUsd != null && Number.isFinite(Number(spreadPips))) ? Number((Number(spreadPips) * pipValueUsd).toFixed(2)) : null
  const stopRiskUsd = (pipValueUsd != null && Number(stopPips) > 0) ? Number((Number(stopPips) * pipValueUsd).toFixed(2)) : null
  const notionalUsd = baseUsd ? Number(u.toFixed(2)) : (qToUsd != null ? Number((u * px * qToUsd).toFixed(2)) : null)
  const requiredMargin = notionalUsd != null ? Number((notionalUsd / Math.max(1, Number(leverage))).toFixed(2)) : null
  const lots = Number((u / 100000).toFixed(2))
  return { lots, units: u, pipValueUsd, spreadUsd, stopRiskUsd, notionalUsd, requiredMargin }
}

/** Fixed Income: estimate dollar impact of +/- 100 bps (+1% / -1%) parallel yield shift from modified duration. */
export function durationImpact(positionValue, duration) {
  const val = Number(positionValue), dur = Number(duration)
  if (!(val > 0) || !Number.isFinite(dur) || dur < 0) return null
  const pctMove = Number(dur.toFixed(2))
  const dollarMove = Number((val * (dur / 100)).toFixed(2))
  return { pctMove, up1PctImpact: -dollarMove, down1PctImpact: dollarMove }
}

/** Convert Treasury yield curve points into multi-line series for BullChart. */
export function yieldCurveToLines(yc) {
  if (!yc?.curve_today?.length) return []
  const toPts = list => (list || []).map((p, idx) => ({ time: idx + 1, value: Number(p.yield) }))
  const lines = [{ id: 'today', name: 'Today', color: '#2563eb', width: 2, points: toPts(yc.curve_today) }]
  if (yc.curve_1m?.length) lines.push({ id: '1m', name: '1 Month Ago', color: '#10b981', width: 1.5, points: toPts(yc.curve_1m) })
  if (yc.curve_1y?.length) lines.push({ id: '1y', name: '1 Year Ago', color: '#9ca3af', width: 1.5, points: toPts(yc.curve_1y) })
  return lines
}

/** Return active major Forex sessions for a given UTC hour (0-23). */
export function forexSessions(date = new Date()) {
  const h = date.getUTCHours()
  const tokyo = h >= 0 && h < 9
  const london = h >= 7 && h < 16
  const newYork = h >= 12 && h < 21
  const overlap = london && newYork
  return { tokyo, london, newYork, overlap }
}

/** Plain-English 60-second guides comparing each asset class to stocks & options. */
export const MARKET_PRIMERS = Object.freeze({
  crypto: {
    title: 'New to Crypto (Spot)? 60-Second Guide',
    section: 'Crypto',
    comparisons: [
      ['Hours', 'Trades 24/7/365—no market close, no holidays, and no overnight gaps on a closing bell.'],
      ['Sizing', 'Fractional coins (e.g., 0.005 BTC) let you size by exact dollar amount instead of whole shares.'],
      ['Risk & Fees', 'Higher volatility and wider weekend spreads; maker/taker fees apply on each fill.'],
    ],
    terms: ['24/7 market', 'fractional sizing', 'maker/taker fee', 'spread bps', 'BTC regime filter', 'staged trimming'],
  },
  events: {
    title: 'New to Events (Prediction Markets)? 60-Second Guide',
    section: 'Events',
    comparisons: [
      ['Price = Odds', 'Contracts trade from 1¢ to 99¢—think of 62¢ as roughly a 62% market-implied probability of YES.'],
      ['Payoff & Risk', 'Max loss is capped at what you pay (like buying an option), and winners settle to $1.00 automatically.'],
      ['What Matters', 'Always inspect the exact resolution rules & official oracle source—not just the headline.'],
    ],
    terms: ['binary contract', 'implied probability', 'resolution rules', 'quarter-Kelly sizing', 'event settlement', 'Brier score'],
  },
  futures: {
    title: 'New to Futures (CME)? 60-Second Guide',
    section: 'Futures',
    comparisons: [
      ['Margin vs Cash', 'You post a smaller good-faith deposit (margin) to control a larger notional value—watch leverage closely.'],
      ['Long & Short', 'Selling short is native with zero share-borrowing fees; profits/losses mark to market continuously.'],
      ['Ticks & Expiry', 'Each contract has a fixed dollar tick value (e.g., $1.25/tick on /MES) and expires on a calendar cycle.'],
    ],
    terms: ['notional vs margin', 'initial margin', 'maintenance margin', 'tick value', 'contract rollover', 'Globex maintenance'],
  },
  forex: {
    title: 'New to Forex (Spot FX)? 60-Second Guide',
    section: 'Forex',
    comparisons: [
      ['Currency Pairs', 'Buying EUR/USD means buying Euros while selling US Dollars simultaneously (24/5 Sun–Fri).'],
      ['Pips & Lots', 'Moves are measured in pips (0.0001; 0.01 for JPY) and sized in micro-lots (1,000 units ≈ $0.10/pip).'],
      ['Drivers', 'Central-bank interest rate gaps (carry), inflation releases, and London/New York overlap liquidity.'],
    ],
    terms: ['pip', 'micro-lot', 'carry differential', 'FX session overlap', 'FX leverage'],
  },
  fixed_income: {
    title: 'New to Fixed Income & Spot Commodities? 60-Second Guide',
    section: 'Fixed Income & Commodities',
    comparisons: [
      ['Rates vs Prices', 'Bond prices move opposite to yields—when interest rates rise, longer-duration bonds fall more.'],
      ['Yield Curve', 'Comparing short (2Y) vs long (10Y) Treasury yields reveals recession, inflation, and Fed expectations.'],
      ['Commodities', 'Gold, silver, oil, and copper respond to real yields, inflation, and supply shocks rather than earnings.'],
    ],
    terms: ['yield curve', '2s10s spread', 'modified duration', 'TIPS real yield', 'credit spread', 'spot commodities'],
  },
})
