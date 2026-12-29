// Chart trading for local paper portfolios. Every action goes through the existing paper routes, so the backend's
// gates, risk checks and account guards decide; the chart only stages the request and asks for confirmation.
import { postJson } from './api.js'
import { hoursChoices, localModifyBody, localModifyDraft, localOrderPath } from './orderTicket.js'

export const MAX_SHARES = 1_000_000
const SYMBOL = /^[A-Z][A-Z0-9.-]{0,15}$/

export function validShares(value) {
  const text = String(value ?? '').trim()
  return /^\d{1,7}$/.test(text) && Number(text) >= 1 && Number(text) <= MAX_SHARES ? Number(text) : null
}

export const priceText = price => (Math.round(Number(price) * 100) / 100).toFixed(2)

/** The request body for a chart-staged limit or stop order, or an error to show instead. */
export function placeBody({ book, symbol, side, orderType, price, quantity, hours, requestId }) {
  // 'live' is the Default paper portfolio's id (live market data), not real money; the real LIVE environment never passes a book.
  if (!book) return { error: 'Chart orders are for paper portfolios only.' }
  if (!SYMBOL.test(symbol ?? '')) return { error: 'This chart has no single stock ticker to trade.' }
  if (!['buy', 'sell'].includes(side) || !['limit', 'stop'].includes(orderType)) return { error: 'Choose a buy or sell limit or stop order.' }
  const shares = validShares(quantity)
  if (!shares) return { error: 'Enter a whole number of shares, from 1 to 1,000,000.' }
  if (!(Number(price) > 0)) return { error: `Enter a ${orderType} price above zero.` }
  const allowed = hoursChoices(orderType).map(choice => choice.id)
  return {
    error: '',
    body: {
      request_id: requestId, book, symbol, action: side, quantity: shares, order_type: orderType,
      trigger_price: priceText(price), hours: allowed.includes(hours) ? hours : 'regular',
    },
  }
}

export async function placeChartOrder(spec) {
  const { error, body } = placeBody(spec)
  if (error) throw new Error(error)
  return postJson('/api/paper/orders', body)
}

/** Move a working manual paper order to a new limit or stop price with the existing modify route. */
export function moveBody(book, order, price) {
  if (!order?.manual || order.status !== 'pending') return { error: 'Only your own working orders can be moved.', body: null }
  const draft = localModifyDraft(order)
  // Compare at cents, so dropping an order back on its own price ("190" vs "190.00") is not a change.
  const before = { ...draft, price: draft.price === '' ? '' : priceText(draft.price) }
  return localModifyBody(book, before, { ...before, price: priceText(price) })
}

export async function moveChartOrder(book, order, price) {
  const { error, body } = moveBody(book, order, price)
  if (error) throw new Error(error)
  return postJson(localOrderPath(order.id), body)
}

export const cancelChartOrder = (book, order) => postJson(`/api/paper/orders/${encodeURIComponent(order.id)}/cancel`, { book })

export const closeChartPosition = (book, symbol, requestId) =>
  postJson('/api/paper/orders', { request_id: requestId, book, symbol, action: 'close', quantity: null, order_type: 'market' })

/** A plain sentence for the result of a placed or changed order. */
export function orderNotice(result, fallback) {
  if (!result || typeof result !== 'object') return fallback
  if (result.status === 'rejected') return `Paper order #${result.id} was rejected: ${result.reason ?? 'no reason given'}.`
  if (result.status === 'pending') return `Paper order #${result.id} is working${result.trigger_price ? ' at ' + priceText(result.trigger_price) : ''}.`
  if (result.status === 'filled') return `Paper order #${result.id} filled${result.price ? ' at ' + priceText(result.price) : ''}.`
  return fallback
}
