import assert from 'node:assert/strict'
import test from 'node:test'
import { buildExplainQuestion, EXPLAIN_QUESTION_LIMIT, getGlossaryEntry, isExplainQuestion, registeredTerms } from './explain.js'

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

test('every registered term has a terse local definition', () => {
  const terms = registeredTerms()
  assert.ok(terms.length > 30)
  for (const [section, term] of terms) {
    const entry = getGlossaryEntry(term, section)
    assert.ok(entry?.title && entry.summary, `${section}: ${term}`)
    assert.ok(entry.summary.length <= 200, `${term} is too long`)
    assert.doesNotMatch(entry.summary, /\bPython\b|\bLLM\b|Tier-|paid calls?|backend/i, term)
    assert.ok(buildExplainQuestion(term, section), `${section}: ${term} can be asked in chat`)
  }
})

test('the Prompt 93 terms are registered', () => {
  for (const term of ['portfolio heat', 'stop-risk cap', 'minimum hold', 'defensive rotation', 'earnings blackout', 'drift band']) {
    assert.ok(getGlossaryEntry(term, 'Automation setup'), term)
  }
  assert.ok(getGlossaryEntry('drift band', 'Guided Investing'))
})

test('no definition is returned for an unregistered term or section', () => {
  assert.equal(getGlossaryEntry('horizon', 'Replay automation'), null)
  assert.equal(getGlossaryEntry('toString', 'Automation setup'), null)
  assert.equal(getGlossaryEntry('horizon', 'toString'), null)
})
