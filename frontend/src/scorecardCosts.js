// One muted line under a strategy scorecard: the cost assumptions its backtest charged
// (backend/costs.py CostProfile, recorded per scorecard by the sweep). Pure, no I/O.

const SOURCE_LABELS = {
  default: 'default table',
  measured: 'measured',
  flat: 'flat',
  override: 'override',
}

function bp(value) {
  const number = Number(value)
  if (!Number.isFinite(number) || number < 0) return null
  const text = number.toFixed(2).replace(/0$/, '')
  return text.endsWith('.') ? `${text}0` : text
}

export function formatCostProfile(profile, fallbackSymbol = '') {
  if (!profile || typeof profile !== 'object') return ''
  const half = bp(profile.half_spread_bps)
  const slip = bp(profile.slippage_bps)
  if (half === null || slip === null) return ''
  const symbol = String(profile.symbol || fallbackSymbol || '').trim()
  let source = SOURCE_LABELS[profile.source] || String(profile.source || 'unknown source')
  if (profile.source === 'measured') {
    const day = typeof profile.measured_at === 'string' ? profile.measured_at.slice(0, 10) : ''
    const count = Number.isInteger(profile.sample_count) ? `${profile.sample_count} quotes` : ''
    const detail = [day, count].filter(Boolean).join(', ')
    if (detail) source = `${source} ${detail}`
  }
  return `Costs assumed: ${symbol ? `${symbol} ` : ''}half-spread ${half} bp + slippage ${slip} bp (${source})`
}
