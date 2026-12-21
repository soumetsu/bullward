import assert from 'node:assert/strict'
import test from 'node:test'
import { DATA_DISCLOSURE, breakerText, deepseekHealthLine, fallbackChoices, providerName, replyLabel, spendLine } from './aiProviders.js'

test('reply labels name the provider that answered', () => {
  assert.equal(replyLabel({ provider: 'deepseek', fallback: false }), 'DeepSeek')
  assert.equal(replyLabel({ provider: 'openai', fallback: true }), 'OpenAI (fallback)')
  assert.equal(replyLabel({ provider: 'openai' }), 'OpenAI')
  assert.equal(replyLabel({ answer: 'saved before routing' }), 'Assistant')
  assert.equal(replyLabel({ provider: 'none' }), 'Assistant')
})

test('earlier voice turns keep a neutral label', () => {
  assert.equal(replyLabel({ voice: true, provider: 'deepseek' }), 'Voice (earlier)')
  assert.doesNotMatch(replyLabel({ voice: true }), /Gemini/)
})

test('fallback choices exclude the primary provider', () => {
  assert.deepEqual(fallbackChoices('deepseek'), ['openai', 'none'])
  assert.deepEqual(fallbackChoices('openai'), ['deepseek', 'none'])
  assert.equal(providerName('none'), 'None (deterministic)')
})

test('spend line shows the estimate against the cap', () => {
  assert.equal(spendLine({ spent_usd: 0.0123, daily_usd: 5, reached: false }), '$0.0123 of $5.00 today (estimate)')
  assert.match(spendLine({ spent_usd: 5.2, daily_usd: 5, reached: true }), /CAP REACHED$/)
  assert.equal(spendLine(null), 'Spend unavailable')
})

test('breaker text explains pauses', () => {
  assert.equal(breakerText({ open: false }), 'Ready')
  assert.equal(breakerText({ open: true, reason: 'rate_limit', retry_in_s: 30 }), 'Paused · rate limited · retry in 30 s')
  assert.equal(breakerText({ open: true, reason: 'balance', retry_in_s: 1800, needs_balance: true }), 'Paused · no balance · retry in 30 min')
  assert.equal(breakerText({ open: true, reason: 'balance', retry_in_s: 0, needs_balance: true }), 'Paused · no balance · waiting for credit')
})

test('DeepSeek health line says where routed calls go', () => {
  assert.equal(deepseekHealthLine({ deepseek: { configured: false } }), 'No DeepSeek key')
  assert.equal(deepseekHealthLine({ deepseek: { configured: true, models: [], balance: { is_available: false, balances: [] } } }),
    'No DeepSeek credits')
  assert.equal(deepseekHealthLine({ deepseek: { configured: true, error: 'unauthorized', balance: null } }),
    'DeepSeek unauthorized')
  assert.equal(deepseekHealthLine({ deepseek: { configured: true, models: ['deepseek-flash'],
    balance: { is_available: true, balances: [{ currency: 'USD', total_balance: '5.00' }] } } }),
  'DeepSeek ready · balance USD 5.00 · deepseek-flash')
  assert.equal(deepseekHealthLine(null), 'DeepSeek status unavailable')
  assert.equal(deepseekHealthLine(null, true), 'Checking DeepSeek status…')
})

test('data disclosure names the host country and what is and is not sent', () => {
  assert.equal(DATA_DISCLOSURE, 'DeepSeek is hosted in China. Routed calls send tickers, indicator values, headlines and chat text, never account IDs, emails or keys.')
})
