import assert from 'node:assert/strict'
import test from 'node:test'
import { formatDuration, normalizeFeasibility, pausedStrategies, pauseSummary, runEventLines, runPhase, statusLabel } from './automationPause.js'

test('paused runs and portfolio status stay visible across views', () => {
  assert.equal(runPhase({ enabled: true, paused_at: '2026-12-18T15:00:00Z' }), 'paused')
  assert.equal(runPhase({ enabled: false, paused: true }), 'stopped')
  assert.equal(statusLabel({ phase: 'paused', otherRunning: true }), 'Paused')
  assert.equal(statusLabel({ phase: 'none', otherPaused: true }), 'Paused')
})

test('resume card shows elapsed time, system reasons and each ticker’s strategies', () => {
  const pausedAt = '2026-12-18T15:00:00Z'
  const summary = pauseSummary({ pause: { paused_by: 'system', paused_at: pausedAt, reason: 'Backend downtime' } },
    Date.parse('2026-12-18T17:30:00Z'))
  assert.equal(summary.elapsed, '2 h 30 min')
  assert.equal(summary.reason, 'Backend downtime')
  assert.equal(summary.by, 'the system')
  assert.equal(formatDuration(90000), '1 d 1 h')
  const strategies = pausedStrategies({ run: { selection: 'auto' }, symbols: [
    { symbol: 'SPY', selection: { active: [{ label: 'EMA crossover' }], source: 'ai' } },
    { symbol: 'MSFT', selection: { status: 'awaiting_confirmation', active: [] } },
  ] })
  assert.deepEqual(strategies.map(({ symbol, strategies, watchOnly }) => [symbol, strategies, watchOnly]), [
    ['SPY', ['EMA crossover'], false], ['MSFT', [], true],
  ])
  assert.deepEqual(pausedStrategies({ run: { symbols: ['SPY'], strategy_name: 'SMA' } })[0].strategies, ['SMA'])
})

test('resume requires an allowed feasibility result and history shows the recorded outcome', () => {
  assert.equal(normalizeFeasibility({ outcome: 'feasible' }).canResume, true)
  const changes = normalizeFeasibility({ outcome: 'feasible_with_changes', changes: ['Wait for the open'] })
  assert.equal(changes.resumeLabel, 'Resume with these changes')
  assert.deepEqual(changes.changes, ['Wait for the open'])
  assert.equal(normalizeFeasibility({ outcome: 'not_feasible' }).canResume, false)
  assert.equal(normalizeFeasibility(null).canResume, false)
  const [event] = runEventLines([{ kind: 'resume', actor: 'owner', elapsed: '20 min', label: 'Feasible' }])
  assert.match(event.text, /Resumed by you after 20 min.*Feasible/)
})
