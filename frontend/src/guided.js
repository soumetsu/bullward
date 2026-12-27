// Pure helpers and API calls of Guided Investing (GuidedInvesting.vue). Weights, drift and trades come from the backend.
import { postJson, putJson, requestJson } from './api.js'

export const SYMBOLS = Object.freeze(['VTI', 'VXUS', 'BND', 'SGOV'])
export const FUNDS = Object.freeze({
  VTI: 'US total stock market', VXUS: 'International stocks',
  BND: 'US investment-grade bonds', SGOV: '0-3 month Treasury bills',
})
// Mirrors GUIDED_TIERS in backend/guided_investing.py (guided.test.js checks the weights).
export const TIERS = Object.freeze([
  { id: 'conservative', label: 'Conservative', description: '40% stocks, 60% bonds and bills.', targets: { VTI: 30, VXUS: 10, BND: 45, SGOV: 15 } },
  { id: 'moderate', label: 'Moderate', description: '60% stocks, 40% bonds and bills.', targets: { VTI: 45, VXUS: 15, BND: 30, SGOV: 10 } },
  { id: 'growth', label: 'Growth', description: '80% stocks, 20% bonds and bills.', targets: { VTI: 60, VXUS: 20, BND: 15, SGOV: 5 } },
  { id: 'aggressive', label: 'Aggressive', description: '95% stocks, 5% bonds.', targets: { VTI: 70, VXUS: 25, BND: 5, SGOV: 0 } },
])
export const CADENCES = Object.freeze([
  { id: 'quarterly', label: 'Quarterly' }, { id: 'semiannual', label: 'Every 6 months' },
  { id: 'annual', label: 'Yearly' }, { id: 'drift_only', label: 'Drift only' },
])
export const DEFAULT_SETTINGS = Object.freeze({ tier: 'moderate', drift_band_pct: 5, rebalance_cadence: 'quarterly', auto_deploy_cash: true })

const TRIGGERS = {
  drift_band: 'Drift outside band', cash_deployment: 'Cash deployment', quarterly: 'Quarterly rebalance',
  semiannual: 'Six-month rebalance', annual: 'Yearly rebalance',
}

export const tierById = id => TIERS.find(tier => tier.id === id) ?? null
export const triggerLabel = reason => TRIGGERS[reason] ?? 'Rebalance'

const known = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value))

/** A weight to one decimal: 47.4%. */
export const weight = value => known(value) ? `${Number(value).toFixed(1)}%` : '—'

/** Current minus target: +2.4%, -1.8%, 0.0%. */
export function drift(value) {
  if (!known(value)) return '—'
  const rounded = Number(Number(value).toFixed(1))
  return `${rounded > 0 ? '+' : ''}${(rounded === 0 ? 0 : rounded).toFixed(1)}%`
}

export const bandLabel = band => known(band) ? `±${Number(band).toFixed(1)}%` : '—'

/** One table row per fund. Without a saved plan the targets are the selected tier's and drift is unknown. */
export function allocationRows(overview, tierId) {
  const plan = overview?.plan
  const targets = plan?.targets ?? tierById(tierId)?.targets ?? {}
  return SYMBOLS.map(symbol => {
    const position = overview?.drift?.positions?.[symbol]
    const price = overview?.quotes?.[symbol]?.price ?? null
    const shares = overview?.holdings?.[symbol] ?? 0
    return {
      symbol, name: FUNDS[symbol], shares, price,
      value: position ? Number(position.value) : price === null ? null : shares * Number(price),
      current: position?.current_pct ?? null,
      target: targets[symbol] ?? 0,
      drift: position?.drift_pct ?? null,
      outside: Boolean(plan && position && Math.abs(position.drift_pct) >= plan.drift_band_pct),
    }
  })
}

export function proposalSummary(proposal) {
  const trades = proposal?.trades ?? []
  if (!trades.length) return 'No trades needed.'
  const part = (side, word) => {
    const count = trades.filter(trade => trade.side === side).length
    return count ? `${count} ${word}${count === 1 ? '' : 's'}` : ''
  }
  return [triggerLabel(proposal.trigger_reason), part('sell', 'sell'), part('buy', 'buy')].filter(Boolean).join(' · ')
}

export function proposalTotals(proposal) {
  const total = side => (proposal?.trades ?? []).filter(trade => trade.side === side)
    .reduce((sum, trade) => sum + Number(trade.estimated_value), 0)
  const after = proposal?.drift?.cash_after
  return { bought: total('buy'), sold: total('sell'), cashAfter: known(after) ? Number(after) : null }
}

/** The funds in a proposal that have no trade recent enough to fill at. */
export const staleSymbols = (proposal, quotes) =>
  (proposal?.trades ?? []).map(trade => trade.symbol).filter(symbol => !quotes?.[symbol]?.fresh)

/** The newest stored review that can still be applied. */
export const openProposal = overview => overview?.proposals?.find(item => item.status === 'proposed') ?? null

const path = (kind, id) => `/api/guided/${kind}/${encodeURIComponent(id)}`

export const fetchGuidedPlan = (book, signal) => requestJson(path('plan', book), { signal })
export const saveGuidedPlan = (book, settings) => putJson(path('plan', book), {
  tier: settings.tier, drift_band_pct: Number(settings.drift_band_pct),
  rebalance_cadence: settings.rebalance_cadence, auto_deploy_cash: Boolean(settings.auto_deploy_cash),
})
export const pauseGuidedPlan = book => postJson(`${path('plan', book)}/pause`, {})
export const proposeRebalance = book => postJson(`${path('plan', book)}/propose`, {})
export const executeRebalance = proposalId => postJson(`${path('proposals', proposalId)}/execute`, {})
