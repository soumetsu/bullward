// Pure helpers and API calls of Guided Investing (GuidedInvesting.vue). Weights, drift and trades come from the backend.
import { postJson, putJson, requestJson } from './api.js'

export const SYMBOLS = Object.freeze(['VTI', 'VXUS', 'BND', 'SGOV'])
export const FUNDS = Object.freeze({
  VTI: 'US total stock market', VXUS: 'International stocks',
  BND: 'US investment-grade bonds', SGOV: '0-3 month Treasury bills',
})
/** What a fund is, short enough for a mix card. */
export const KINDS = Object.freeze({ VTI: 'US stocks', VXUS: 'International', BND: 'Bonds', SGOV: 'Treasury bills' })
/** How each mix feels to hold. */
export const FEEL = Object.freeze({
  conservative: 'Smallest ups and downs, least room to grow.', moderate: 'A middle ground between growth and stability.',
  growth: 'Larger ups and downs, more room to grow.', aggressive: 'Largest ups and downs, most room to grow.',
})
// Mirrors GUIDED_TIERS in backend/guided_investing.py (guided.test.js checks the weights).
export const TIERS = Object.freeze([
  { id: 'conservative', label: 'Conservative', description: '40% stocks, 60% bonds and bills.', targets: { VTI: 30, VXUS: 10, BND: 45, SGOV: 15 } },
  { id: 'moderate', label: 'Moderate', description: '60% stocks, 40% bonds and bills.', targets: { VTI: 45, VXUS: 15, BND: 30, SGOV: 10 } },
  { id: 'growth', label: 'Growth', description: '80% stocks, 20% bonds and bills.', targets: { VTI: 60, VXUS: 20, BND: 15, SGOV: 5 } },
  { id: 'aggressive', label: 'Aggressive', description: '95% stocks, 5% bonds.', targets: { VTI: 70, VXUS: 25, BND: 5, SGOV: 0 } },
])
// The fourth cadence of the backend, 'drift_only', has no calendar and is a choice under Advanced.
export const CADENCES = Object.freeze([
  { id: 'quarterly', label: 'Every 3 months' }, { id: 'semiannual', label: 'Every 6 months' }, { id: 'annual', label: 'Once a year' },
])
export const DRIFT_ONLY = 'drift_only'
export const DEFAULT_SETTINGS = Object.freeze({ tier: 'moderate', drift_band_pct: 5, rebalance_cadence: 'quarterly', auto_deploy_cash: true })

const TRIGGERS = {
  drift_band: 'Fund too far from target', cash_deployment: 'Invest idle cash', quarterly: 'Quarterly rebalance',
  semiannual: 'Six-month rebalance', annual: 'Yearly rebalance',
}

export const tierById = id => TIERS.find(tier => tier.id === id) ?? null
export const triggerLabel = reason => TRIGGERS[reason] ?? 'Rebalance'

const known = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value))

/** A weight to one decimal: 47.4%. */
export const weight = value => known(value) ? `${Number(value).toFixed(1)}%` : '—'

/** Current minus target in points of the portfolio: +2.4 pts, -1.8 pts, 0.0 pts. */
export function difference(value) {
  if (!known(value)) return '—'
  const rounded = Number(Number(value).toFixed(1))
  return `${rounded > 0 ? '+' : ''}${(rounded === 0 ? 0 : rounded).toFixed(1)} pts`
}

const DAY = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })
/** 2027-03-23, or a time that starts with it: Mar 23, 2027. */
export const day = value => value ? DAY.format(new Date(`${value.slice(0, 10)}T00:00:00Z`)) : '—'

/** Whether the portfolio holds any of the four funds. */
export const holdsFunds = overview => SYMBOLS.some(symbol => overview?.holdings?.[symbol] > 0)

/** One table row per fund. Without a saved plan the targets are the selected tier's and drift is unknown. */
export function allocationRows(overview, tierId) {
  const plan = overview?.plan, held = holdsFunds(overview)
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
      drift: held ? position?.drift_pct ?? null : null,      // nothing is off target before the first purchase
      outside: Boolean(plan && held && position && Math.abs(position.drift_pct) >= plan.drift_band_pct),
    }
  })
}

/** What the page says about the plan: {title, detail, action}. `action` names the review button, or is null. */
export function planStatus(overview, money) {
  const plan = overview?.plan, check = overview?.check
  if (!plan || !check) return null
  const mix = tierById(plan.tier)?.label
  if (check.state === 'paused') return { title: 'Paused', detail: 'Your funds stay as they are. Resume to get rebalance suggestions again.', action: null }
  if (check.state === 'no_price') {
    return { title: 'Waiting for prices', detail: `No price yet for ${overview.missing_prices.join(', ')}. This page updates by itself.`, action: null }
  }
  if (check.state === 'not_funded') {
    return check.needs_action
      ? { title: 'Not funded yet', detail: `${money(Number(overview.cash))} in paper cash is ready to go into the ${mix} mix.`, action: 'Review first purchase' }
      : { title: 'Not funded yet', detail: 'There is not enough paper cash in this portfolio to buy a share.', action: null }
  }
  if (check.state === 'cash_ready') {
    return { title: 'Cash ready to invest', detail: `About ${money(Number(check.buy_total))} of idle cash can go into funds below their target.`, action: 'Review purchase' }
  }
  if (check.state === 'rebalance') return { title: 'Rebalance suggested', detail: rebalanceReason(overview), action: 'Review rebalance' }
  if (check.state === 'no_trade') {
    return { title: 'No trade fits yet', detail: `${furthest(overview)}, but the plan trades whole shares only and none fits yet. Adding cash would help.`, action: null }
  }
  return { title: 'On target', detail: 'Your funds are close to their targets. There is nothing to do.', action: null }
}

function rebalanceReason(overview) {
  const { plan, check } = overview
  if (check.trigger === 'drift_band') return `${furthest(overview)}.`
  return plan.last_rebalanced_at ? `Your scheduled rebalance was due ${day(check.next_rebalance_on)}.`
    : `Your funds do not match the ${tierById(plan.tier)?.label} mix yet.`
}

/** The fund furthest from its target: VTI is 6.1 points above its 60% target */
function furthest({ drift: weights }) {
  const [symbol, worst] = Object.entries(weights.positions)
    .reduce((most, item) => Math.abs(item[1].drift_pct) > Math.abs(most[1].drift_pct) ? item : most)
  return `${symbol} is ${Math.abs(worst.drift_pct).toFixed(1)} points ${worst.drift_pct > 0 ? 'above' : 'below'} its ${Number(worst.target_pct)}% target`
}

/** When the calendar asks for the next rebalance, in words. */
export function nextRebalance(overview) {
  const plan = overview?.plan, check = overview?.check
  if (!plan || !check) return '—'
  if (check.state === 'paused') return 'Paused'
  if (!holdsFunds(overview)) return 'After first purchase'
  if (check.state === 'rebalance') return 'Now'
  if (check.state === 'no_trade') return 'When a trade fits'
  if (plan.rebalance_cadence === DRIFT_ONLY) return 'When off target'
  if (check.rebalance_due) return check.state === 'no_price' ? 'When prices arrive' : 'Due, no trades needed'
  return day(check.next_rebalance_on)
}

export function proposalSummary(proposal, first = false) {
  const trades = proposal?.trades ?? []
  if (!trades.length) return 'No trades needed.'
  const part = (side, word) => {
    const count = trades.filter(trade => trade.side === side).length
    return count ? `${count} ${word}${count === 1 ? '' : 's'}` : ''
  }
  return [first ? 'First purchase' : triggerLabel(proposal.trigger_reason), part('sell', 'sell'), part('buy', 'buy')].filter(Boolean).join(' · ')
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

/** What the funds are worth together, or null while one that is held has no price. */
export function investedValue(rows) {
  return rows.some(row => row.shares && row.value === null) ? null : rows.reduce((sum, row) => sum + (row.value ?? 0), 0)
}

/** The stored review the backend still offers: one that fits what the plan needs now and that can be applied. */
export function openProposal(overview) {
  const id = overview?.check?.open_review
  return id ? overview.proposals?.find(item => item.id === id) ?? null : null
}

const path = (kind, id) => `/api/guided/${kind}/${encodeURIComponent(id)}`

export const fetchGuidedPlan = (book, signal) => requestJson(path('plan', book), { signal })
export const saveGuidedPlan = (book, settings) => putJson(path('plan', book), {
  tier: settings.tier, drift_band_pct: Number(settings.drift_band_pct),
  rebalance_cadence: settings.rebalance_cadence, auto_deploy_cash: Boolean(settings.auto_deploy_cash),
})
export const pauseGuidedPlan = book => postJson(`${path('plan', book)}/pause`, {})
export const proposeRebalance = book => postJson(`${path('plan', book)}/propose`, {})
export const executeRebalance = proposalId => postJson(`${path('proposals', proposalId)}/execute`, {})
