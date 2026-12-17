import { test } from 'node:test'
import assert from 'node:assert/strict'

import { requestJson, responseErrorMessage } from './api.js'


test('responseErrorMessage preserves backend validation messages', () => {
  const data = { detail: [
    { loc: ['body'], msg: 'Value error, Unknown params for rsi: mystery. Allowed: period, bullish, bearish.' },
    { loc: ['body'], msg: 'Value error, Unknown params for rsi: mystery. Allowed: period, bullish, bearish.' },
  ] }
  assert.equal(responseErrorMessage(data, 422),
    'Unknown params for rsi: mystery. Allowed: period, bullish, bearish.')
  assert.equal(responseErrorMessage({ detail: 'The strategy failed the gate.' }, 409),
    'The strategy failed the gate.')
  assert.equal(responseErrorMessage({}, 500), 'Request failed (HTTP 500).')
})

test('requestJson throws the backend validation message instead of a generic 422', async () => {
  const original = globalThis.fetch
  globalThis.fetch = async () => ({
    ok: false,
    status: 422,
    json: async () => ({ detail: [{ msg: 'Value error, params fast must be smaller than slow.' }] }),
  })
  try {
    await assert.rejects(requestJson('/api/paper/automation/start'),
      /params fast must be smaller than slow/)
  } finally {
    globalThis.fetch = original
  }
})
