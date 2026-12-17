import { test } from 'node:test'
import assert from 'node:assert/strict'
import { formatCostProfile } from './scorecardCosts.js'

test('formatCostProfile renders the default table line', () => {
  const line = formatCostProfile({ symbol: 'SPY', half_spread_bps: 0.4, slippage_bps: 1, source: 'default' })
  assert.equal(line, 'Costs assumed: SPY half-spread 0.4 bp + slippage 1.0 bp (default table)')
})

test('formatCostProfile shows measured date and sample count, and flat mode', () => {
  const measured = formatCostProfile({
    symbol: 'NVDA', half_spread_bps: 0.35, slippage_bps: 1, source: 'measured',
    measured_at: '2026-12-17T15:00:00Z', sample_count: 240,
  })
  assert.equal(measured, 'Costs assumed: NVDA half-spread 0.35 bp + slippage 1.0 bp (measured 2026-12-17, 240 quotes)')
  assert.equal(
    formatCostProfile({ half_spread_bps: 1, slippage_bps: 1, source: 'flat' }, 'TSLA'),
    'Costs assumed: TSLA half-spread 1.0 bp + slippage 1.0 bp (flat)',
  )
})

test('formatCostProfile hides the line for old scorecards or bad values', () => {
  assert.equal(formatCostProfile(null), '')
  assert.equal(formatCostProfile(undefined, 'SPY'), '')
  assert.equal(formatCostProfile({ symbol: 'SPY', half_spread_bps: 'x', slippage_bps: 1 }), '')
  assert.equal(formatCostProfile({ symbol: 'SPY', half_spread_bps: -1, slippage_bps: 1 }), '')
})
