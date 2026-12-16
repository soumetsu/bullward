import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  DEFAULT_THRESHOLD, THRESHOLD_KEY, clampThreshold, dueForCheck, exitItems, exitTotal, formatAway, formatMoney,
  pnlTone, presenceUrl, readThreshold, runLabel, runTone, severityClass, toneClass, welcomeUrl, writeThreshold,
} from './welcomeBack.js'

function memoryStorage(initial = {}) {
  const data = { ...initial }
  return { getItem: key => (key in data ? data[key] : null), setItem: (key, value) => { data[key] = String(value) }, data }
}

test('threshold clamps to 5..1440 and falls back to 30 minutes', () => {
  assert.equal(clampThreshold(1), 5)
  assert.equal(clampThreshold(99999), 1440)
  assert.equal(clampThreshold('45'), 45)
  assert.equal(clampThreshold(12.6), 13)
  assert.equal(clampThreshold('abc'), DEFAULT_THRESHOLD)
  assert.equal(clampThreshold(''), DEFAULT_THRESHOLD)
  assert.equal(clampThreshold(null), DEFAULT_THRESHOLD)
})

test('threshold persists in storage and survives broken storage', () => {
  const storage = memoryStorage()
  assert.equal(readThreshold(storage), 30)
  assert.equal(writeThreshold(storage, 2), 5)
  assert.equal(storage.data[THRESHOLD_KEY], '5')
  assert.equal(readThreshold(storage), 5)
  assert.equal(readThreshold(memoryStorage({ [THRESHOLD_KEY]: 'junk' })), 30)
  const broken = { getItem() { throw new Error('denied') }, setItem() { throw new Error('denied') } }
  assert.equal(readThreshold(broken), 30)
  assert.equal(writeThreshold(broken, 60), 60)
})

test('urls encode the profile and send the clamped threshold', () => {
  assert.equal(welcomeUrl('a b', 2), '/api/profiles/a%20b/welcome-back?threshold_minutes=5')
  assert.equal(presenceUrl('p'), '/api/profiles/p/presence')
  assert.equal(presenceUrl('p', true), '/api/profiles/p/presence/dismiss')
})

test('visibility check is due only after a full threshold without heartbeat', () => {
  const minute = 60_000
  assert.equal(dueForCheck(undefined, 0, 30), true)
  assert.equal(dueForCheck(0, 29 * minute, 30), false)
  assert.equal(dueForCheck(0, 30 * minute, 30), true)
  assert.equal(dueForCheck(0, 5 * minute, 1), true)   // clamped to 5
})

test('severity and P&L tones map to color classes', () => {
  assert.deepEqual(['good', 'warn', 'bad', 'info', 'odd'].map(severityClass), ['good', 'warn', 'bad', 'info', 'info'])
  assert.deepEqual(['12.5', '-0.01', '0.00', 'x'].map(pnlTone), ['positive', 'negative', 'neutral', 'neutral'])
  assert.deepEqual(['1', '-1', '0'].map(toneClass), ['positive-change', 'negative-change', ''])
})

test('money and away duration formatting', () => {
  assert.equal(formatMoney('1234.5'), '+$1,234.50')
  assert.equal(formatMoney('-3'), '−$3.00')
  assert.equal(formatMoney('0.00'), '$0.00')
  assert.equal(formatAway(45), '45 min')
  assert.equal(formatAway(125), '2 h 5 min')
  assert.equal(formatAway(120), '2 h')
  assert.equal(formatAway(1440 * 2 + 180), '2 d 3 h')
})

test('exit items keep only non-zero counts with tones', () => {
  const exits = { stops: 2, take_profits: 1, trailing: 0, zero_dte_flatten: 1, time_cutoff: 0, manual: 0 }
  assert.deepEqual(exitItems(exits).map(item => [item.label, item.count, item.tone]),
    [['Stop loss', 2, 'warn'], ['Take profit', 1, 'good'], ['0DTE flatten', 1, 'info']])
  assert.equal(exitTotal(exits), 4)
  assert.deepEqual(exitItems(), [])
})

test('run status tones and labels', () => {
  const run = { symbols: ['AAPL', 'SPY'], strategy: 'SMA', status: 'running', resumed_after_restart: false }
  assert.equal(runTone(run), 'good')
  assert.equal(runTone({ ...run, resumed_after_restart: true }), 'info')
  assert.equal(runTone({ ...run, status: 'stopped' }), 'warn')
  assert.equal(runLabel({ ...run, resumed_after_restart: true }), 'AAPL, SPY · SMA · Running · resumed after restart')
})
