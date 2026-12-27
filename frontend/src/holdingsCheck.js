// Pure helpers of the Analyzer's holdings check (HoldingsCheck.vue). Every number and status comes from the backend.
import { percent } from './compare.js'

export const PAPER_CHECK_URL = '/api/analyze/holdings'
export const LIVE_CHECK_URL = '/api/live/analyze/holdings'

export const STATUSES = Object.freeze({
  review: { label: 'Review first', tone: 'bad' },
  watch: { label: 'Watch', tone: 'warn' },
  ok: { label: 'OK', tone: 'good' },
  unknown: { label: 'Not checked', tone: '' },
})

const AI_ERRORS = {
  no_api_key: 'No OpenAI key is set up, so there is no written explanation.',
  timeout: 'OpenAI did not answer in time, so there is no written explanation. Check again to retry.',
  spend_cap: 'The daily AI budget is used up, so there is no written explanation today.',
  invalid_reply: 'The written explanation could not be used. Check again to retry.',
  model_error: 'OpenAI could not be reached, so there is no written explanation. Check again to retry.',
}
/** Why there is no explanation, or ''. The check itself never depends on it. */
export const aiProblem = error => AI_ERRORS[error] ?? ''

/** The first portfolio that holds something and that no automation trades, else the first that holds something. */
export function firstToCheck(portfolios = [], current = null) {
  const held = portfolios.filter(item => item.positions?.length)
  const own = held.filter(item => !item.automation)
  const pick = list => list.find(item => item.id === current) ?? list[0]
  return (pick(own) ?? pick(held) ?? pick(portfolios))?.id ?? ''
}

const plain = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 })
/** A share of the account, without a sign: "12.5%". */
export const share = value => Number.isFinite(value) ? plain.format(value) + '%' : '—'
/** A change in whole percent: "+12%". The closes behind it do not justify more. */
export const whole = value => Number.isFinite(value) ? percent(Math.round(value)).replace('.00', '') : '—'
