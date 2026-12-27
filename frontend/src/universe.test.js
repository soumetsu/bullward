import assert from 'node:assert/strict'
import test from 'node:test'

import {
  DEFAULT_UNIVERSE_CATALOG,
  applyPreset,
  buildUniversePayload,
  createUniverseState,
  cycleFocus,
  includeTickers,
  resolveUniverseState,
  setTickerFocus,
  toggleExclude,
  universeStateFromSymbols,
} from './universe.js'
import { buildStartPayload, normalizeAutomationOptions, normalizeSelection } from './automationOptions.js'

test('curated and multi-sleeve presets cover 37 tickers at normal focus', () => {
  const state = createUniverseState({ preset: 'curated' })
  const resolved = resolveUniverseState(state, DEFAULT_UNIVERSE_CATALOG)
  assert.equal(resolved.summary.active, 37)
  assert.equal(DEFAULT_UNIVERSE_CATALOG.max_symbols, 45)
  assert.equal(resolved.summary.high, 0)
  assert.deepEqual(resolved.symbols.slice(0, 3), ['SPY', 'QQQ', 'IWM'])
  assert.deepEqual(resolveUniverseState(applyPreset(state, 'multi_sleeve')).symbols, resolved.symbols)
  for (const sym of ['GLD', 'SLV', 'GDX', 'NEM', 'WPM', 'AEM']) {
    assert.equal(resolved.focusMap[sym], 'normal')
  }
  assert.equal(resolved.focusMap.SPY, 'normal')
})

test('SPY & QQQ preset, include/exclude, and focus cycling behave deterministically', () => {
  let state = createUniverseState({ preset: 'curated' })
  state = applyPreset(state, 'spy_qqq')
  assert.deepEqual(resolveUniverseState(state).symbols, ['SPY', 'QQQ'])

  state = includeTickers(state, ['GLD', 'fcx'])
  let resolved = resolveUniverseState(state)
  assert.deepEqual(resolved.symbols.slice(0, 3), ['SPY', 'QQQ', 'GLD'])
  assert.ok(resolved.symbols.includes('FCX'))

  state = setTickerFocus(state, 'SPY', 'low')
  state = setTickerFocus(state, 'FCX', 'high')
  resolved = resolveUniverseState(state)
  assert.equal(resolved.focusMap.SPY, 'low')
  assert.equal(resolved.focusMap.FCX, 'high')
  assert.equal(resolved.symbols.at(-1), 'SPY')

  state = toggleExclude(state, 'QQQ')
  resolved = resolveUniverseState(state)
  assert.ok(!resolved.activeSet.has('QQQ'))
  assert.ok(resolved.excludedSet.has('QQQ'))

  // Re-including restores excluded ticker.
  state = toggleExclude(state, 'QQQ')
  assert.ok(resolveUniverseState(state).activeSet.has('QQQ'))

  assert.equal(cycleFocus('high'), 'normal')
  assert.equal(cycleFocus('normal'), 'low')
  assert.equal(cycleFocus('low'), 'high')
})

test('open positions always take strictly highest priority and cannot be excluded', () => {
  let state = createUniverseState({ preset: 'curated' })
  state = setTickerFocus(state, 'TLT', 'low')
  const held = ['TLT']

  const resolved = resolveUniverseState(state, DEFAULT_UNIVERSE_CATALOG, held)
  assert.equal(resolved.symbols[0], 'TLT')
  assert.equal(resolved.summary.held, 1)

  // Attempting to exclude held symbol is a no-op.
  const afterExclude = toggleExclude(state, 'TLT', DEFAULT_UNIVERSE_CATALOG, held)
  assert.ok(resolveUniverseState(afterExclude, DEFAULT_UNIVERSE_CATALOG, held).activeSet.has('TLT'))

  // Switching to SPY & QQQ keeps held TLT included until exited.
  const afterPreset = applyPreset(state, 'spy_qqq', DEFAULT_UNIVERSE_CATALOG, held)
  const presetResolved = resolveUniverseState(afterPreset, DEFAULT_UNIVERSE_CATALOG, held)
  assert.equal(presetResolved.symbols[0], 'TLT')
  assert.ok(presetResolved.activeSet.has('SPY'))
  assert.ok(presetResolved.activeSet.has('QQQ'))
})

test('buildStartPayload and normalizeAutomationOptions carry Auto-Horizon, overnight, and universe payload cleanly', () => {
  const opts = normalizeAutomationOptions({
    horizon_mode_default: 'auto',
    allow_overnight_default: true,
    option_expiry_cutoff_default: 'day_before',
    scorecard_coverage: { SPY: { horizons: ['swing'], passing: 1, total: 5, scored: true } },
  })
  assert.equal(opts.horizonModeDefault, 'auto')
  assert.equal(opts.allowOvernightDefault, true)
  assert.equal(opts.optionExpiryCutoffDefault, 'day_before')
  assert.equal(opts.scorecardCoverage.SPY.passing, 1)

  const uniState = createUniverseState({ preset: 'curated' })
  const universePayload = buildUniversePayload(uniState)
  const payload = buildStartPayload(
    { symbol: 'GLD', symbols: universePayload.included.length ? universePayload.included : ['GLD', 'SPY'], book: 'live' },
    {
      selection: 'auto',
      aiReview: true,
      horizon: 'intraday',
      horizonMode: 'auto',
      allowOvernight: true,
      optionExpiryCutoff: 'day_before',
      smallPortfolioOptionsOverride: true,
      universe: universePayload,
    },
  )
  assert.equal(payload.horizon_mode, 'auto')
  assert.equal(payload.horizon, undefined)
  assert.equal(payload.allow_overnight, true)
  assert.equal(payload.option_expiry_cutoff, 'day_before')
  assert.equal(payload.small_portfolio_options_override, true)
  assert.equal(payload.universe.preset, 'curated')
  assert.equal(payload.universe.focus.GLD, 'normal')

  const sel = normalizeSelection({ symbol: 'GLD', horizon: 'swing', interval: '1d', focus: 'high', in_position: true, status: 'active', active: [] })
  assert.equal(sel.horizon, 'swing')
  assert.equal(sel.interval, '1d')
  assert.equal(sel.focus, 'high')
  assert.equal(sel.inPosition, true)

  const restored = universeStateFromSymbols(['SPY', 'QQQ'])
  assert.equal(restored.preset, 'spy_qqq')
})
