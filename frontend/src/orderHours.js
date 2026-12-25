/** Trading hours of a paper stock order. The rules are in backend/order_hours.py; this is what the order window says about them. */
const ALL = ['PRE', 'RTH', 'ATH', 'OVN']
export const ORDER_HOURS = Object.freeze([
  { id: 'regular', label: 'Regular hours', span: '9:30 AM–4 PM ET', phases: ['RTH'] },
  { id: 'extended', label: 'Extended hours', span: '4 AM–8 PM ET', phases: ['PRE', 'RTH', 'ATH'] },
  { id: 'all_day', label: '24 hours', span: '8 PM–8 PM ET', phases: ALL },
])
const NOW = { PRE: 'It is premarket now.', ATH: 'It is after hours now.', OVN: 'It is the overnight session now.' }
// Bullward receives no overnight prices, so a simulated order cannot fill during the night.
const FIRST_TRADE = 'the first new trade, usually after 3 AM ET on a trading day'
const WAITS = { regular: 'the next regular session', extended: 'the next premarket at 4 AM ET', all_day: 'the next trading day, which starts at 8 PM ET the evening before' }

/** The hours a new limit order starts with: the shortest ones that trade in this market phase. */
export const hoursFor = phase => ORDER_HOURS.find(item => item.phases.includes(phase))?.id ?? 'regular'

/**
 * What to know about a simulated market order in the current market phase, and the hours of the limit order to use instead.
 * Such an order fills in regular hours only, and so does a stop, which becomes a market order when it triggers.
 */
export function marketNote(phase, stop = false) {
  if (phase !== 'closed' && !NOW[phase]) return { text: '', offer: null }
  return { text: `${NOW[phase] ?? 'The market is closed now.'} ${stop ? 'A stop order works' : 'A market order fills'} in regular hours only, so this one waits for the next regular open.`,
    // A limit order at the price of a stop would trade at once, so it is no replacement for one.
    offer: stop ? null : ORDER_HOURS.find(item => item.id === (phase === 'closed' ? 'extended' : hoursFor(phase))) }
}

/** The name of an order's hours, or '' for an order without them. Webull also knows orders for the night only. */
export const hoursLabel = id => ORDER_HOURS.find(item => item.id === id)?.label ?? (id === 'overnight' ? 'Overnight only' : '')

/**
 * What to know about these hours in the current market phase (`RTH`, `PRE`, `ATH`, `OVN` or `closed`), and the hours that would
 * trade now when the chosen ones do not. Says nothing while the phase is unknown.
 */
export function hoursNote(id, phase, remote = false) {
  const hours = ORDER_HOURS.find(item => item.id === id)
  if (hours && phase === 'closed') return { text: `The market is closed now. This order waits for ${id === 'all_day' && !remote ? FIRST_TRADE : WAITS[id]}.`, offer: null }
  if (!hours || !ALL.includes(phase) || phase === 'RTH') return { text: '', offer: null }
  if (!hours.phases.includes(phase)) {
    return { text: `${NOW[phase]} This order waits for ${WAITS[id]}.`,
      offer: ORDER_HOURS.find(item => item.phases.includes(phase)) }
  }
  if (phase !== 'OVN') return { text: 'Fewer shares trade outside regular hours. Spreads are wider and prices can jump.', offer: null }
  return { text: 'Bullward receives no overnight prices, so the bid and ask here can be old. ' + (remote
    ? 'Check the price in Webull before you send this.'
    : `A simulated order waits for ${FIRST_TRADE}.`), offer: null }
}
