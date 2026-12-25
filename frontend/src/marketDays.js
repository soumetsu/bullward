// The notice of a day on which the market is closed or closes early, and the countdown to the next open or close. The server
// writes the notices and knows the sessions; MarketNotice.vue keeps both fresh, and the browser counts down by itself.
import { reactive } from 'vue'

export const MARKET_DAYS_URL = '/api/market/days'
export const READ_MS = 60_000

// `sessions`: the regular session that runs or comes next and the one after it, as [open, close]. `ahead`: how much the
// server's clock is ahead of this one.
export const marketDays = reactive({ notices: [], day: '', sessions: [], ahead: 0 })

/** The notices of an answer. Anything else in it is left out. */
export function readNotices(answer) {
  const rows = Array.isArray(answer?.notices) ? answer.notices : []
  return rows.filter(row => row && typeof row.text === 'string' && row.text && typeof row.day === 'string')
    .map(({ day, text }) => ({ day, text }))
}

/** The sessions of an answer. Anything unreadable in it is left out. */
export function readSessions(answer) {
  const rows = Array.isArray(answer?.sessions) ? answer.sessions : []
  return rows.filter(row => Array.isArray(row) && row.length === 2 && row.every(Number.isFinite) && row[0] < row[1])
}

const moment = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' })
const weekday = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', weekday: 'short' })

/** "2d 15h", "2h 05m" or, in the last hour, "5m 03s". */
export function countdown(ms) {
  const seconds = Math.max(0, Math.ceil(ms / 1000))
  const [days, hours, minutes] = [Math.floor(seconds / 86400), Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60]
  if (days) return `${days}d ${hours}h`
  if (hours) return `${hours}h ${String(minutes).padStart(2, '0')}m`
  return `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`
}

/** Whether the regular session runs at this moment and when that changes, or null while the sessions are unknown. */
export function marketClock({ sessions, ahead }, now) {
  const at = now + ahead
  const next = sessions.find(([, close]) => at < close)
  if (!next) return null
  const open = at >= next[0]
  const change = next[open ? 1 : 0]
  const day = marketDate(change) === marketDate(at) ? '' : weekday.format(change) + ' '
  return { open, text: `${open ? 'Closes' : 'Opens'} ${day}${moment.format(change)} ET · in ${countdown(change - at)}` }
}

/** The date in New York, where a new day makes the old text wrong ("tomorrow"). */
export function marketDate(now) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(now)
}

/** Read both. A failed read keeps the sessions, and the notices only for the day they were written on. */
export async function refreshMarketDays(request, now = Date.now()) {
  const day = marketDate(now)
  try {
    const answer = await request(MARKET_DAYS_URL)
    marketDays.notices = readNotices(answer)
    marketDays.day = day
    marketDays.sessions = readSessions(answer)
    marketDays.ahead = Number.isFinite(answer?.now) ? answer.now - Date.now() : 0
  } catch {
    if (marketDays.day !== day) marketDays.notices = []
  }
}
