// The notice of a day on which the market is closed or closes early. The server writes the text; MarketNotice.vue keeps it
// fresh, and the Welcome back window shows the same notices.
import { reactive } from 'vue'

export const MARKET_DAYS_URL = '/api/market/days'
export const READ_MS = 60_000

export const marketDays = reactive({ notices: [], day: '' })

/** The notices of an answer. Anything else in it is left out. */
export function readNotices(answer) {
  const rows = Array.isArray(answer?.notices) ? answer.notices : []
  return rows.filter(row => row && typeof row.text === 'string' && row.text && typeof row.day === 'string')
    .map(({ day, text }) => ({ day, text }))
}

/** The date in New York, where a new day makes the old text wrong ("tomorrow"). */
export function marketDate(now) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(now)
}

/** Read the notices. A failed read keeps them, but only for the day they were written on. */
export async function refreshMarketDays(request, now = Date.now()) {
  const day = marketDate(now)
  try {
    marketDays.notices = readNotices(await request(MARKET_DAYS_URL))
    marketDays.day = day
  } catch {
    if (marketDays.day !== day) marketDays.notices = []
  }
}
