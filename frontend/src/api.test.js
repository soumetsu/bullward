import { test } from 'node:test'
import assert from 'node:assert/strict'

import { patchJson, postJson, putJson, requestJson, responseErrorMessage } from './api.js'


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

test('requestJson turns a network outage into a calm recoverable state', async () => {
  const original = globalThis.fetch
  globalThis.fetch = async () => { throw new TypeError('fetch failed') }
  try {
    await assert.rejects(requestJson('/api/health'), error =>
      error.code === 'backend_unavailable' && error.message === 'Backend unavailable (restarting or stopped). Try again shortly.')
  } finally {
    globalThis.fetch = original
  }
})

test('requestJson turns a Vite 502/503/504 non-JSON proxy outage into a calm recoverable state', async () => {
  const original = globalThis.fetch
  for (const status of [502, 503, 504]) {
    globalThis.fetch = async () => ({
      ok: false,
      status,
      json: async () => { throw new SyntaxError('Unexpected end of JSON input') },
    })
    try {
      await assert.rejects(requestJson('/api/paper'), error =>
        error.code === 'backend_unavailable' && error.status === status
        && error.message === 'Backend unavailable (restarting or stopped). Try again shortly.')
    } finally {
      globalThis.fetch = original
    }
  }
})

test('requestJson marks LIVE requests, and only those, in one place', async () => {
  const original = globalThis.fetch
  const seen = []
  globalThis.fetch = async (url, options) => {
    seen.push([url, new Headers(options.headers).get('X-Bullward-Environment'), options.method ?? 'GET'])
    return { ok: true, status: 200, json: async () => ({}) }
  }
  try {
    await requestJson('/api/live/accounts')
    await postJson('/api/live/accounts', { name: 'A' })
    await putJson('/api/live/accounts/lv_' + '0'.repeat(32) + '/cash', { amount: '1' })
    await patchJson('/api/live/accounts/lv_' + '0'.repeat(32), { name: 'B' })
    await requestJson('/api/workspace')
    await postJson('/api/paper/orders', { book: 'live' })
    assert.deepEqual(seen.map(([, header, method]) => [header, method]),
      [['live', 'GET'], ['live', 'POST'], ['live', 'PUT'], ['live', 'PATCH'], [null, 'GET'], [null, 'POST']])
    await assert.rejects(postJson('/api/paper/orders', { book: 'lv_' + '0'.repeat(32) }), /LIVE account/)
    assert.equal(seen.length, 6)
  } finally {
    globalThis.fetch = original
  }
})

test('an answer without content is a success, not unreadable JSON', async () => {
  const original = globalThis.fetch
  globalThis.fetch = async () => new Response(null, { status: 204 })
  try { assert.equal(await requestJson('/api/profiles/p/watchlists/w', { method: 'DELETE' }), null) }
  finally { globalThis.fetch = original }
})
