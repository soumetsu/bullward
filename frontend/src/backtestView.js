// Pure helpers for Backtest.vue: request building, metric formatting, equity chart geometry, job polling.

export const COST_FIELDS = [
  { key: 'half_spread_bps', label: 'Half-spread (bps, if no quote)', step: 0.1 },
  { key: 'min_half_spread', label: 'Min half-spread ($)', step: 0.001 },
  { key: 'slippage_bps', label: 'Slippage (bps)', step: 0.1 },
  { key: 'commission_per_share', label: 'Commission / share ($)', step: 0.001 },
  { key: 'commission_per_contract', label: 'Commission / contract ($)', step: 0.01 },
  { key: 'sec_fee_per_million', label: 'SEC fee ($ per $1M sold)', step: 0.1 },
  { key: 'taf_per_share', label: 'FINRA TAF / unit ($)', step: 0.000001 },
]

export const RISK_FIELDS = [
  { key: 'starting_equity', label: 'Starting equity ($)', step: 100 },
  { key: 'risk_pct', label: 'Risk per trade (fraction)', step: 0.001 },
  { key: 'stop_atr', label: 'Stop (× ATR)', step: 0.1 },
  { key: 'target_atr', label: 'Target (× ATR, 0 = none)', step: 0.1 },
  { key: 'atr_period', label: 'ATR period', step: 1 },
]

export function strategyOptions(catalog) {
  const list = catalog?.strategies ?? []
  const order = { ai: 0, combined: 1, legacy: 2, signal: 3 }
  return [...list]
    .sort((a, b) => (order[a.kind] ?? 9) - (order[b.kind] ?? 9))
    .map(item => ({
      value: item.name,
      label: item.kind === 'ai' ? '✦ AI picks (reasoning model, pre-start data only)'
        : item.kind === 'combined' ? `${item.name} (${item.components.join(' + ')})` : item.label,
      kind: item.kind,
    }))
}

export function buildRequest({ recording, start, end, strategy, short, long, interval, settings }) {
  const until = new Date(end + 'T00:00:00Z')
  until.setUTCDate(until.getUTCDate() + 1)
  const body = {
    symbol: recording.symbol, source: recording.source,
    start: start + 'T00:00:00Z', end: until.toISOString(),
    short, long, strategy, interval_minutes: interval,
  }
  for (const [key, value] of Object.entries(settings ?? {})) {
    if (value === '' || value === null || value === undefined) continue
    body[key] = typeof value === 'string' && /^-?\d+(\.\d+)?$/.test(value) ? Number(value) : value
  }
  return body
}

export function validateForm({ start, end, strategy, short, long }) {
  if (!start || !end || start > end) return 'Choose a start date on or before the end date.'
  if (strategy === 'sma' && !(short < long)) return 'Use a shorter first SMA window.'
  return ''
}

const number = (value, digits = 2) => Number(value).toLocaleString('en-US', {
  minimumFractionDigits: digits, maximumFractionDigits: digits,
})

export function money(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  const n = Number(value)
  return (n < 0 ? '−$' : '$') + number(Math.abs(n), 2)
}

export function tone(value) {
  if (value === null || value === undefined || Number(value) === 0) return ''
  return Number(value) > 0 ? 'positive-change' : 'negative-change'
}

export function metricRows(metrics) {
  if (!metrics) return []
  const pct = value => value === null || value === undefined ? '—' : number(value, 2) + '%'
  const ratio = value => value === null || value === undefined ? '—' : number(value, 2)
  const profitFactor = metrics.profit_factor ?? (metrics.wins > 0 ? '∞' : null)
  return [
    { label: 'Net P&L', value: money(metrics.net_pnl), tone: tone(metrics.net_pnl) },
    { label: 'Gross P&L', value: money(metrics.gross_pnl), tone: tone(metrics.gross_pnl) },
    { label: 'Total costs', value: money(metrics.total_costs) },
    { label: 'Cost drag', value: pct(metrics.cost_drag_pct), hint: 'Costs ÷ |gross P&L|' },
    { label: 'Return', value: pct(metrics.return_pct), tone: tone(metrics.return_pct) },
    { label: 'Max drawdown', value: `${money(metrics.max_drawdown)} (${pct(metrics.max_drawdown_pct)})` },
    { label: 'Profit factor', value: typeof profitFactor === 'string' ? profitFactor : ratio(profitFactor) },
    { label: 'Win rate', value: pct(metrics.win_rate) },
    { label: 'Expectancy', value: metrics.expectancy_r === null || metrics.expectancy_r === undefined
      ? '—' : `${number(metrics.expectancy_r, 2)} R`, tone: tone(metrics.expectancy_r) },
    { label: 'Sharpe', value: ratio(metrics.sharpe) },
    { label: 'Sortino', value: ratio(metrics.sortino) },
    { label: 'Trades', value: String(metrics.trades ?? 0) },
  ]
}

export function equityGeometry(curve, width = 720, height = 180, pad = 6) {
  const points = (curve ?? []).filter(point => Number.isFinite(Number(point.equity)))
  if (points.length < 2) return null
  const values = points.map(point => Number(point.equity))
  let low = Math.min(...values)
  let high = Math.max(...values)
  if (high === low) { high += 1; low -= 1 }
  const x = index => pad + (index / (points.length - 1)) * (width - 2 * pad)
  const y = value => pad + (1 - (value - low) / (high - low)) * (height - 2 * pad)
  const line = values.map((value, index) => `${x(index).toFixed(1)},${y(value).toFixed(1)}`).join(' ')
  const start = values[0]
  return {
    width, height, line, low, high,
    baseline: y(start).toFixed(1),
    first: points[0].time, last: points[points.length - 1].time,
    rising: values[values.length - 1] >= start,
  }
}

export function planSummary(plan) {
  if (!plan) return null
  return {
    source: plan.source === 'model' ? `Model ${plan.model}` : 'Deterministic fallback',
    fallbackReason: plan.fallback_reason || '',
    primary: plan.primary,
    rationale: plan.rationale || '',
    candidates: (plan.candidates ?? []).map(item => ({
      strategy: item.strategy, rationale: item.rationale || '',
      settings: Object.entries(item.settings ?? {})
        .map(([component, values]) => `${component}${Object.keys(values).length
          ? ' ' + Object.entries(values).map(([k, v]) => `${k}=${v}`).join(', ') : ''}`).join('; '),
    })),
    schedule: Object.entries(plan.regime_schedule ?? {}).map(([regime, strategy]) => `${regime} → ${strategy}`),
    risk: plan.risk ?? {},
    adjustments: plan.adjustments ?? [],
    window: plan.training?.window ?? null,
  }
}

export async function pollJob(fetchJob, id, { intervalMs = 800, timeoutMs = 240_000, wait, now = Date.now } = {}) {
  const sleep = wait ?? (ms => new Promise(resolve => setTimeout(resolve, ms)))
  const deadline = now() + timeoutMs
  for (;;) {
    const job = await fetchJob(id)
    if (job.status === 'done') return job.result
    if (job.status === 'error') throw new Error(job.error || 'The backtest failed.')
    if (now() >= deadline) throw new Error('The backtest is still running. Try again shortly.')
    await sleep(intervalMs)
  }
}
