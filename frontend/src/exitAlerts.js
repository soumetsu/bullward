/** Protective-exit alerts raised by the server, one row per position alert that was not dismissed. */
export function exitAlertRows(portfolios, dismissed = new Set()) {
  return (portfolios ?? []).flatMap(book => (book.exit_alerts ?? []).map(alert => ({
    key: [alert.id, alert.code, alert.at].join('/'), name: book.name, symbol: alert.symbol,
    contract: alert.contract, message: alert.message, at: Date.parse(alert.at),
  }))).filter(row => !dismissed.has(row.key)).sort((a, b) => b.at - a.at)
}

const TERMINAL_TICKET = new Set(['filled', 'cancelled', 'canceled', 'rejected', 'expired', 'failed'])
export const TICKET_FILL_MAX_AGE_MS = 2 * 60 * 60 * 1000

/** Stable key for a ticket fill: prefer broker ref so Webull history rollovers never change an order's identity. */
export function ticketFillKey(bookId, ticket) {
  return ticket?.ref
    ? `${bookId}/ref/${ticket.ref}`
    : [bookId, ticket?.submitted, ticket?.code, ticket?.side, ticket?.qty].join('/')
}

/**
 * Returns newly filled tickets for a book that should alert the user.
 * - Uses stable `ref` keys and accumulates seen fills monotonically so Webull 7-day history rollovers or transient
 *   snapshot changes never replay historical orders.
 * - Alerts only when a ticket was either seen open in this session (e.g. a multi-day GTC order filling now) or
 *   submitted within `TICKET_FILL_MAX_AGE_MS`, preventing old historical contracts from firing notifications.
 */
export function collectNewTicketFills(book, state, nowMs = Date.now()) {
  const seen = state.seen ?? (state.seen = new Map())
  const open = state.open ?? (state.open = new Map())
  const tickets = book?.tickets ?? []
  const previous = seen.get(book.id)
  const bookSeen = previous ?? new Set()
  const bookOpen = open.get(book.id) ?? new Set()
  const alerts = []
  for (const ticket of tickets) {
    const id = ticketFillKey(book.id, ticket)
    const status = String(ticket.status || '').toLowerCase()
    if (!TERMINAL_TICKET.has(status)) {
      bookOpen.add(id)
      continue
    }
    if (status !== 'filled') continue
    if (previous && !bookSeen.has(id)) {
      const submittedMs = Date.parse(ticket.submitted)
      const recent = Number.isFinite(submittedMs) && nowMs - submittedMs <= TICKET_FILL_MAX_AGE_MS
      if (bookOpen.has(id) || recent) alerts.push({ id, ticket })
    }
    bookSeen.add(id)
    bookOpen.delete(id)
  }
  seen.set(book.id, bookSeen)
  open.set(book.id, bookOpen)
  return alerts
}
