// One line under a strategy scorecard comparing the rule with buy-and-hold over the same out-of-sample period
// (backend/scorecard.py benchmark block). Information only: it never changes Passed/Failed. Pure, no I/O.

function pct(value, digits = 1) {
  const number = Number(value)
  if (value === null || value === undefined || !Number.isFinite(number)) return null
  const text = number.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })
  return number > 0 ? `+${text}%` : `${text}%`
}

// Returns { text, warn } or null when the scorecard has no usable benchmark (older stored scorecards).
export function formatBenchmark(benchmark) {
  if (!benchmark || typeof benchmark !== 'object') return null
  const hold = pct(benchmark.buy_hold_after_tax_return_pct)
  const rule = pct(benchmark.strategy_return_pct)
  if (hold === null || rule === null) return null
  const exposure = Number(benchmark.time_in_market_pct)
  const inMarket = Number.isFinite(exposure) && benchmark.time_in_market_pct !== null
    ? `, in the market ${Math.round(exposure)}% of the time`
    : ''
  let text = `Buy and hold returned ${hold} after tax over the same period (rule: ${rule}${inMarket})`
  if (benchmark.short_window) {
    const sessions = Number.isInteger(benchmark.oos_sessions) ? `${benchmark.oos_sessions} sessions` : 'a few sessions'
    text += `; short window of ${sessions} only`
  }
  const warn = benchmark.beats_buy_hold !== true
  if (warn) text += '. The rule trails buy-and-hold'
  return { text: `${text}.`, warn }
}
