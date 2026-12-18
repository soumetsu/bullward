import { test } from 'node:test'
import assert from 'node:assert/strict'
import { claimLease, readLease, releaseLease } from './pollLease.js'

function memoryStorage() {
  const values = new Map()
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  }
}

test('one tab owns a live lease and another can take over after expiry', () => {
  const storage = memoryStorage()
  assert.equal(claimLease(storage, 'fills', 'tab-a', 100, 1000), true)
  assert.equal(claimLease(storage, 'fills', 'tab-b', 200, 1000), false)
  assert.equal(readLease(storage, 'fills', 1099).owner, 'tab-a')
  assert.equal(claimLease(storage, 'fills', 'tab-b', 1100, 1000), true)
  assert.equal(readLease(storage, 'fills', 1101).owner, 'tab-b')
})

test('only the owner releases a lease and broken storage degrades locally', () => {
  const storage = memoryStorage()
  claimLease(storage, 'presence', 'tab-a', 100, 1000)
  releaseLease(storage, 'presence', 'tab-b')
  assert.equal(readLease(storage, 'presence', 200).owner, 'tab-a')
  releaseLease(storage, 'presence', 'tab-a')
  assert.equal(readLease(storage, 'presence', 200), null)
  assert.equal(claimLease({ getItem: () => { throw new Error('blocked') }, setItem: () => {} }, 'x', 'tab', 1), true)
})
