/** Keeps an unanswered order request across a page reload, so a retry reuses its request ID and cannot fill twice. */
export const RETRY_MS = 10 * 60_000

export function retryKey(book, symbol) {
  return `bullward-order-retry:${book}:${symbol}`
}

export function keepRetry(storage, payload, now = Date.now()) {
  try { storage?.setItem(retryKey(payload.book, payload.symbol), JSON.stringify({ payload, at: now })) }
  catch { /* storage is optional: the open page still holds the request */ }
}

export function dropRetry(storage, book, symbol) {
  try { storage?.removeItem(retryKey(book, symbol)) } catch { /* storage is optional */ }
}

export function savedRetry(storage, book, symbol, now = Date.now()) {
  try {
    const { payload, at } = JSON.parse(storage?.getItem(retryKey(book, symbol)) ?? 'null') ?? {}
    if (payload?.request_id && payload.book === book && payload.symbol === symbol && now - at >= 0 && now - at < RETRY_MS) return payload
  } catch { /* fall through */ }
  dropRetry(storage, book, symbol)
  return null
}

/** The server answered and took no order. Without this, the outcome is unknown and the request ID must be reused.
 * A sign-in refusal of a repeat says nothing about the first request, so it does not count. */
export function orderRefused(status, repeated = false) {
  if (repeated && [401, 403].includes(status)) return false
  return status >= 400 && status < 500 && ![408, 425, 429].includes(status)
}

// Option and Webull tickets: one record per order, so another order in between never replaces an unanswered one.
export const TICKET_RETRY_MS = 24 * 60 * 60_000
const TICKET = 'bullward-ticket-retry:'
const UNSETTLED = ['unconfirmed', 'uncertain', 'preparing']
const memory = new Map()
const memoryStorage = {
  get length() { return memory.size },
  key: index => [...memory.keys()][index] ?? null,
  getItem: key => memory.get(key) ?? null,
  setItem: (key, value) => memory.set(key, value),
  removeItem: key => memory.delete(key),
}

/** The browser's storage, or this page's memory when storage is blocked or full. */
export function ticketStorage(open = () => globalThis.localStorage) {
  try {
    const storage = open()
    storage.setItem(TICKET + 'probe', '1')
    storage.removeItem(TICKET + 'probe')
    return storage
  } catch { return memoryStorage }
}

function ticketKey({ book, code, option, side, quantity, limit, hours }) {
  return TICKET + JSON.stringify([book, code, Boolean(option), side, Number(quantity), Number(limit), ...(hours && hours !== 'regular' ? [hours] : [])])
}

/** Orders of this portfolio that were sent without a final answer, oldest first. */
export function unansweredTickets(storage, book, now = Date.now()) {
  const keys = Array.from({ length: storage.length }, (_, index) => storage.key(index)).filter(key => key?.startsWith(TICKET))
  const found = []
  for (const key of keys) {
    let record = null
    try { record = JSON.parse(storage.getItem(key)) } catch { /* damaged */ }
    const age = now - record?.at
    if (!record?.request?.request_id || !(age >= 0 && age < TICKET_RETRY_MS)) storage.removeItem(key)
    else if (record.request.book === book) found.push(record)
  }
  return found.sort((a, b) => a.at - b.at).map(record => record.request)
}

export function forgetTicket(storage, order) {
  storage.removeItem(ticketKey(order))
}

/** Send one order. It is saved before it leaves, and the same order keeps its request ID until the server settles it. */
export async function sendTicket(storage, order, post, { now = Date.now(), newId = () => crypto.randomUUID() } = {}) {
  const key = ticketKey(order)
  const saved = unansweredTickets(storage, order.book, now).find(request => ticketKey(request) === key)
  const request = saved ?? { ...order, request_id: newId() }
  if (!saved) storage.setItem(key, JSON.stringify({ request, at: now }))
  try {
    const result = await post(request)
    if (!UNSETTLED.includes(result?.status)) storage.removeItem(key)
    return result
  } catch (cause) {
    if (orderRefused(cause.status, Boolean(saved))) storage.removeItem(key)
    throw cause
  }
}
