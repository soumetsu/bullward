// US equity sessions in New York time, for shading pre-market, after-hours and overnight bars.
// Intl is slow per call, so the UTC offset is read once per UTC day (at 12:00 UTC, after the 02:00 ET switch).

export const REGULAR = 0, PRE = 1, POST = 2, OVERNIGHT = 3

const offsetFormat = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hourCycle: 'h23', hour: '2-digit', minute: '2-digit' })
const offsets = new Map()

/** Minutes to add to UTC to get New York time on that UTC day (-300 in winter, -240 in summer). */
export function easternOffset(seconds) {
  const day = Math.floor(seconds / 86400)
  let offset = offsets.get(day)
  if (offset === undefined) {
    const noon = day * 86400 + 12 * 3600
    const parts = Object.fromEntries(offsetFormat.formatToParts(new Date(noon * 1000)).map(p => [p.type, p.value]))
    offset = (Number(parts.hour) * 60 + Number(parts.minute)) - 12 * 60
    if (offsets.size > 4000) offsets.clear()
    offsets.set(day, offset)
  }
  return offset
}

/** The session a bar starting at `seconds` belongs to. Weekends count as overnight. */
export function sessionOf(seconds) {
  const local = seconds + easternOffset(seconds) * 60
  const weekday = (Math.floor(local / 86400) + 4) % 7          // 1970-01-01 was a Thursday; 0 = Sunday
  const minutes = Math.floor((((local % 86400) + 86400) % 86400) / 60)
  if (weekday === 0 || weekday === 6) return OVERNIGHT
  if (minutes >= 570 && minutes < 960) return REGULAR
  if (minutes >= 240 && minutes < 570) return PRE
  if (minutes >= 960 && minutes < 1200) return POST
  return OVERNIGHT
}

/** Session per bar, or null for daily and longer bars where shading means nothing. */
export function sessionFlags(times, step) {
  if (!times.length || step >= 86400) return null
  const flags = new Uint8Array(times.length)
  let any = false
  for (let i = 0; i < times.length; i++) {
    flags[i] = sessionOf(times[i])
    if (flags[i]) any = true
  }
  return any ? flags : null
}
