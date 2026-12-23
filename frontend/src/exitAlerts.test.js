import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { exitAlertRows } from './exitAlerts.js'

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
