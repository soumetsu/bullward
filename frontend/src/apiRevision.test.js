import { test } from 'node:test'
import assert from 'node:assert/strict'
import { API_REVISION, backendRevisionProblem } from './apiRevision.js'

const reply = (body, ok = true) => async () => ({ ok, json: async () => body })

test('a matching backend reports no problem', async () => {
  assert.equal(await backendRevisionProblem(reply({ status: 'ok', api_revision: API_REVISION })), null)
})

test('an older backend without a revision is named', async () => {
  const message = await backendRevisionProblem(reply({ status: 'ok' }))
  assert.match(message, /backend is older than this page \(backend unknown/)
})

test('a newer backend is named', async () => {
  assert.match(await backendRevisionProblem(reply({ api_revision: API_REVISION + 1 })), /newer than this page/)
})

test('an unreachable backend is left to the normal unavailable message', async () => {
  assert.equal(await backendRevisionProblem(async () => { throw new TypeError('network') }), null)
  assert.equal(await backendRevisionProblem(reply({}, false)), null)
})
