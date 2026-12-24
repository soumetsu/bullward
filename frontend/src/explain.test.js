import assert from 'node:assert/strict'
import test from 'node:test'
import { buildExplainQuestion, EXPLAIN_QUESTION_LIMIT, isExplainQuestion } from './explain.js'

test('builds a short app-specific question from a registered term and section', () => {
  const question = buildExplainQuestion('expectancy margin', 'Standing automation settings')
  assert.equal(question, "Explain 'expectancy margin' in Bullward's Standing automation settings, briefly, for this app.")
  assert.ok(question.length <= EXPLAIN_QUESTION_LIMIT)
})

test('drops extra values and rejects unregistered labels instead of forwarding private text', () => {
  const term = 'daily loss limit'
  const section = 'Standing automation settings'
  const privateValues = { account: 'Personal account', id: '1234', email: 'owner@example.test', quantity: 20, price: 123, pnl: -200 }
  assert.equal(buildExplainQuestion(term, section, privateValues), buildExplainQuestion(term, section))
  assert.equal(buildExplainQuestion(term + ' $123', section), '')
  assert.equal(buildExplainQuestion(term, section + ' owner@example.test'), '')
  assert.equal(buildExplainQuestion(privateValues, section), '')
  assert.equal(buildExplainQuestion(term, 'toString'), '')
  assert.equal(buildExplainQuestion('horizon', 'Replay automation'), '')
})

test('recognizes a restored explanation draft without matching arbitrary chat messages', () => {
  const draft = buildExplainQuestion('SMA crossover', 'Replay automation')
  assert.equal(isExplainQuestion(JSON.parse(JSON.stringify(draft))), true)
  assert.equal(isExplainQuestion(draft + ' My position is 20 shares.'), false)
  assert.equal(isExplainQuestion(''), false)
})

test('LIVE terms are registered for the explain-only chat', () => {
  for (const term of ['buying power', 'settled cash', 'connection state', 'partial total', 'price source']) {
    assert.equal(isExplainQuestion(buildExplainQuestion(term, 'LIVE accounts')), true, term)
  }
  for (const term of ['protective order', 'kill switch']) assert.equal(isExplainQuestion(buildExplainQuestion(term, 'LIVE orders')), true, term)
  for (const term of ['observing', 'arming', 'evidence bar', 'risk per trade', 'software stop', 'hand-over']) assert.equal(isExplainQuestion(buildExplainQuestion(term, 'Live Automation')), true, term)
})
