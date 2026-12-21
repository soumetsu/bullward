import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  askBlockedReason, assessmentCard, assessmentSummaryText, compareAssessments, freshness, recentAssessments,
  rememberAssessment, stepRows, RECENT_KEY,
} from './assessmentView.js'

function memoryStorage() {
  const data = new Map()
  return { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, String(value)), data }
}

const decision = (id, proposal, probability, extra = {}) => ({
  id, proposal, probability, status: 'valid', eligible_for_paper_order: false,
  facts: { symbol: 'SPY', interval: '1m', decision_time: '2026-12-18T14:31:00Z', market_data: 'recorded',
    signal: { strategy: 'sma' } },
  analyst: { explanation: 'SPY 1m closed at 600 with short/long SMA 599/598 and up crossover. Paper cash was 1000.' },
  reviewer: { status: 'valid', answers: { verdict: 'accept' } },
  explanation: 'SPY 1m closed at 600.', ...extra,
})

test('the card shows proposal, probability, verdict, strategy, evidence and freshness', () => {
  const now = Date.parse('2026-12-18T14:32:30Z')
  const card = assessmentCard(decision('d1', 'buy', 0.715, { supervisor: { strategy: 'rsi', regime: 'trend' } }), now)
  assert.deepEqual([card.symbol, card.proposal, card.probability, card.verdict, card.strategy, card.regime, card.cutoff],
    ['SPY', 'buy', '71.5%', 'accept', 'rsi', 'trend', '2026-12-18 14:31 UTC'])
  assert.match(card.evidence, /^SPY 1m closed at 600/)
  assert.deepEqual(card.freshness, { state: 'fresh', text: 'cutoff 1 min ago' })
  assert.equal(assessmentCard(decision('d2', 'wait', null)).strategy, 'sma')
  assert.equal(freshness(decision('d3', 'wait', 0.5), Date.parse('2026-12-18T15:31:00Z')).state, 'stale')
  const constructed = decision('d4', 'wait', 0.5)
  constructed.facts.market_data = 'constructed'
  assert.deepEqual(freshness(constructed), { state: 'test', text: 'constructed data' })
})

test('comparison wording matches the chat agent', () => {
  assert.equal(compareAssessments({ proposal: 'hold', probability: 0.64 }, { proposal: 'wait', probability: 0.82 }),
    'The choice changed from hold to wait. The returned probability rose by 18.0 percentage points.')
  assert.equal(compareAssessments({ proposal: 'wait', probability: 0.5 }, { proposal: 'wait', probability: 0.5 }),
    'The choice stayed at wait. The returned probability stayed the same.')
  assert.match(compareAssessments(null, { proposal: 'wait' }), /no earlier assessment/)
  assert.match(compareAssessments({ proposal: null }, { proposal: 'wait' }), /need a returned choice/)
})

test('recent history keeps summaries per ticker and returns the previous one', () => {
  const storage = memoryStorage()
  assert.equal(rememberAssessment(storage, decision('d1', 'hold', 0.64), 1000).previous, null)
  const second = rememberAssessment(storage, decision('d2', 'wait', 0.82), 2000)
  assert.equal(second.previous.id, 'd1')
  assert.equal(rememberAssessment(storage, decision('d2', 'wait', 0.82), 3000).previous.id, 'd1', 'idempotent')
  for (let index = 3; index < 10; index++) rememberAssessment(storage, decision('d' + index, 'wait', 0.5), index * 1000)
  const recent = recentAssessments(storage, 'SPY')
  assert.equal(recent.length, 6)
  assert.equal(recent[0].id, 'd9')
  const stored = storage.data.get(RECENT_KEY)
  assert.doesNotMatch(stored, /Paper cash|image_url|book/)
  assert.deepEqual(rememberAssessment(storage, { id: 'x' }), { previous: null, recent: [] })
  assert.deepEqual(recentAssessments({ getItem: () => '{bad' }, 'SPY'), [])
})

test('summary text is plain and complete', () => {
  const text = assessmentSummaryText(decision('d1', 'buy', 0.715), Date.parse('2026-12-18T14:32:00Z'))
  assert.equal(text.split('\n')[0], 'Ask about chart · SPY 1m · cutoff 2026-12-18 14:31 UTC')
  assert.match(text, /Choice: buy · returned probability 71\.5%/)
  assert.match(text, /Final check: valid · reviewer accept · not eligible for a paper order/)
  assert.match(text, /Authorizing strategy: sma/)
  assert.doesNotMatch(text, /Decision d1/)
})

test('history keeps replay and separate profiles out of live comparisons', () => {
  const storage = memoryStorage()
  rememberAssessment(storage, decision('live', 'hold', 0.6), 1000, 'profile-a:live')
  rememberAssessment(storage, decision('replay', 'wait', 0.8), 2000, 'profile-a:replay')
  assert.equal(rememberAssessment(storage, decision('next', 'buy', 0.7), 3000, 'profile-a:live').previous.id, 'live')
  assert.deepEqual(recentAssessments(storage, 'SPY', 'profile-a:replay').map(row => row.id), ['replay'])
  assert.deepEqual(recentAssessments(storage, 'SPY', 'profile-b:live'), [])
})

test('disabled reasons cover running, replay, portfolio, candle and key', () => {
  assert.match(askBlockedReason({ busy: true }), /already running/)
  assert.match(askBlockedReason({ replay: true }), /replay session/)
  assert.match(askBlockedReason({ portfolio: null }), /paper portfolio/)
  assert.match(askBlockedReason({ portfolio: {}, candle: null }), /completed candle/)
  assert.match(askBlockedReason({ portfolio: {}, candle: {}, keyMissing: true }), /OPENAI_API_KEY/)
  assert.equal(askBlockedReason({ portfolio: {}, candle: {} }), '')
  assert.equal(askBlockedReason({ replay: true, replayContext: {}, candle: {} }), '')
})

test('progress rows time each step', () => {
  const rows = stepRows({ snapshot: 0, capture: 150, decision: 600 }, 2600)
  assert.deepEqual(rows.map(row => [row.key, row.state, row.time]),
    [['snapshot', 'done', '0.1 s'], ['capture', 'done', '0.5 s'], ['decision', 'active', '2.0 s']])
  const done = stepRows({ snapshot: 0, capture: 100, decision: 200, done: 5200 })
  assert.equal(done[2].state, 'done')
  assert.equal(done[2].time, '5.0 s')
  const failed = stepRows({ snapshot: 0, capture: 100, failed: 400 }, 9000)
  assert.deepEqual(failed.map(row => row.state), ['done', 'failed', 'pending'])
  const retry = stepRows({ reused: true, decision: 0, done: 1000 })
  assert.deepEqual(retry.map(row => row.state), ['reused', 'reused', 'done'])
})
