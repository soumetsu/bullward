import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { collectNewTicketFills, exitAlertRows, ticketFillKey } from './exitAlerts.js'

const alert = { id: 'p1', symbol: 'SPY', contract: 'SPY261221C00500000', code: 'exit_failed', message: 'Exit failed 10 times.', at: '2026-12-15T15:00:00+00:00' }

test('exit alerts are listed newest first until dismissed, and a new alert on the same position shows again', () => {
  const later = { ...alert, code: 'stale_exit', at: '2026-12-15T15:05:00+00:00' }
  const books = [{ name: 'Paper', exit_alerts: [alert, later] }, { name: 'Old server' }]
  const rows = exitAlertRows(books)
  assert.deepEqual(rows.map(row => row.key), ['p1/stale_exit/' + later.at, 'p1/exit_failed/' + alert.at])
  assert.deepEqual([rows[1].name, rows[1].message], ['Paper', 'Exit failed 10 times.'])
  assert.deepEqual(exitAlertRows(books, new Set([rows[1].key])).map(row => row.key), [rows[0].key])
  assert.deepEqual(exitAlertRows(undefined), [])
})

test('the alert stack renders them with the contract and message', () => {
  const source = readFileSync(new URL('./components/FillAlerts.vue', import.meta.url), 'utf8')
  assert.match(source, /v-for="a in exitAlerts"/)
  assert.match(source, /contractLabel\(a\.contract\)[^\n]*a\.message/)
})

test('Webull midnight history rollover and old historical contracts never replay fill notifications', () => {
  const now = Date.parse('2026-12-28T05:05:00Z')
  const state = {}
  const initial = {
    id: 'wb',
    name: 'Webull Paper',
    tickets: [
      { ref: 'ord-dec21', code: 'SLV261223P00039000', side: 'SELL', qty: '300', status: 'filled', submitted: '2026-12-21T18:37:49.123Z' },
      { ref: 'ord-gtc', code: 'SPY', side: 'BUY', qty: '2', status: 'working', submitted: '2026-12-20T15:00:00Z' },
    ],
  }
  assert.deepEqual(collectNewTicketFills(initial, state, now), [])
  assert.equal(ticketFillKey('wb', initial.tickets[0]), 'wb/ref/ord-dec21')

  // Rollover: Webull drops Dec 21 from broker_orders so Bullward falls back to local tickets.submitted (different format),
  // AND an older historical filled ticket without ref surfaces from history pagination. Neither may notify.
  const rolled = {
    id: 'wb',
    name: 'Webull Paper',
    tickets: [
      { ref: 'ord-dec21', code: 'SLV261223P00039000', side: 'SELL', qty: 300, status: 'filled', submitted: '2026-12-21T18:37:49.052838+00:00' },
      { code: 'AAPL261223C00340000', side: 'SELL', qty: 193, status: 'filled', submitted: '2026-12-21T18:16:31.509028+00:00' },
      { ref: 'ord-gtc', code: 'SPY', side: 'BUY', qty: '2', status: 'working', submitted: '2026-12-20T15:00:00Z' },
    ],
  }
  assert.deepEqual(collectNewTicketFills(rolled, state, now), [])

  // Genuine fills DO notify: (1) the multi-day GTC order seen working earlier, and (2) a brand-new fast market fill.
  const filled = {
    id: 'wb',
    name: 'Webull Paper',
    tickets: [
      { ref: 'ord-gtc', code: 'SPY', side: 'BUY', qty: '2', status: 'filled', submitted: '2026-12-20T15:00:00Z' },
      { ref: 'ord-fast', code: 'QQQ', side: 'BUY', qty: '1', status: 'filled', submitted: '2026-12-28T05:04:45Z' },
    ],
  }
  const alerts = collectNewTicketFills(filled, state, now)
  assert.deepEqual(alerts.map(a => a.id), ['wb/ref/ord-gtc', 'wb/ref/ord-fast'])

  // Monotonic seen: disappearing and reappearing later never notifies a second time.
  assert.deepEqual(collectNewTicketFills({ id: 'wb', name: 'Webull Paper', tickets: [] }, state, now + 5000), [])
  assert.deepEqual(collectNewTicketFills(filled, state, now + 10000), [])
})
