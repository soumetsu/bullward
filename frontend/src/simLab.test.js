import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  SIM_AI_MODES,
  SIM_ENGINES,
  SIM_GRANULARITIES,
  TRIM_PRESET_LABELS,
  curveToLines,
  defaultDateSpan,
  formatMoney,
  formatPct,
  formatR,
  formatSignedMoney,
  sortRuns,
  toneOf,
} from './simLab.js'

test('curveToLines shapes equity and SPY curves for BullChart', () => {
  const lines = curveToLines([
    { t: '2026-12-01T15:00:00Z', equity: 25000, spy_equity: 25000 },
    { t: '2026-12-01T16:00:00Z', equity: 25320.5, spy_equity: 25100 },
  ])
  assert.equal(lines.length, 2)
  assert.equal(lines[0].id, 'equity')
  assert.equal(lines[0].points.length, 2)
  assert.equal(lines[0].points[1].value, 25320.5)
  assert.equal(lines[1].id, 'spy')
})

test('sortRuns and formatting helpers handle numbers, nulls, and strings', () => {
  const runs = [
    { id: 'a', start_date: '2026-12-01', net_pnl: -100 },
    { id: 'b', start_date: '2026-12-03', net_pnl: 250 },
    { id: 'c', start_date: '2026-12-02', net_pnl: null },
  ]
  assert.deepEqual(sortRuns(runs, 'net_pnl', true).map(r => r.id), ['b', 'a', 'c'])
  assert.deepEqual(sortRuns(runs, 'start_date', false).map(r => r.id), ['a', 'c', 'b'])
  assert.equal(formatMoney(-42.5), '-$42.50')
  assert.equal(formatSignedMoney(42.5), '+$42.50')
  assert.equal(formatPct(1.234), '+1.23%')
  assert.equal(formatR(0.55), '+0.550 R')
  assert.equal(toneOf(10), 'gain')
  assert.equal(toneOf(-10), 'loss')
  assert.equal(toneOf(0), '')
})

test('defaultDateSpan clamps lookback inside cached Schwab date range', () => {
  const coverage = {
    intervals: {
      '15m': { earliest: '2026-12-10', latest: '2026-12-24' },
      '1d': { earliest: '2020-01-01', latest: '2026-12-24' },
    },
  }
  assert.deepEqual(defaultDateSpan(coverage, '15m'), { start: '2026-12-10', end: '2026-12-24' })
  assert.equal(defaultDateSpan(coverage, '1d').end, '2026-12-24')
  assert.ok(SIM_ENGINES.length >= 5)
  assert.ok(SIM_GRANULARITIES.length >= 3)
  assert.ok(SIM_AI_MODES.length >= 3)
  assert.ok('balanced_runner' in TRIM_PRESET_LABELS)
})

import { points, sampleNotes } from './simLab.js'
test('sample notes warn about overlap within one arm and truncated samples', () => {
  const a = {variant:'a',start_date:'2026-01-01',end_date:'2026-02-28'}
  const b = {...a,variant:'b'}
  assert.deepEqual(sampleNotes({runs:[a,b]}), [])
  const warnings = sampleNotes({runs:[a,{...a,start_date:'2026-02-01'}],config:{end_date:'2026-03-31'}})
  assert.equal(warnings.length,3)
  assert.equal(points(null),'—')
  assert.equal(points(1),'+1.00 pp')
})
