import { test } from 'node:test'
import assert from 'node:assert/strict'
import { startTargetChanged } from './startGuard.js'

const fixed = { book: 'local-book', context: '["local-book","auto"]' }
const same = { book: 'local-book', context: '["local-book","auto"]', ready: true, disposed: false }

test('an unchanged desk may post', () => {
  assert.equal(startTargetChanged(fixed, same), false)
})

test('a portfolio switched from the header or another tab during the revision check blocks the post', () => {
  assert.equal(startTargetChanged(fixed, { ...same, book: 'linked-book', context: '["linked-book","auto"]' }), true)
})

test('changed settings, a preview no longer ready, or a closed desk block the post', () => {
  assert.equal(startTargetChanged(fixed, { ...same, context: '["local-book","pinned"]' }), true)
  assert.equal(startTargetChanged(fixed, { ...same, ready: false }), true)
  assert.equal(startTargetChanged(fixed, { ...same, disposed: true }), true)
})
