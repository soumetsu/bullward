import { test } from 'node:test'
import assert from 'node:assert/strict'
import { focusTickerSearch } from './tickerKey.js'

function press(event, { field = { disabled: false }, windows = [], typing = false } = {}) {
  let focused = 0, prevented = 0
  if (field) field.focus = () => { focused += 1 }
  const page = { getElementById: id => id === 'chart-ticker' ? field : null,
    querySelectorAll: () => windows.map(shown => ({ getClientRects: () => shown ? [{}] : [] })) }
  const done = focusTickerSearch({ key: '', altKey: false, ctrlKey: false, metaKey: false, shiftKey: false, repeat: false,
    defaultPrevented: false, target: { closest: () => typing ? {} : null }, preventDefault: () => { prevented += 1 }, ...event }, page)
  assert.deepEqual([focused, prevented], done ? [1, 1] : [0, 0])
  return done
}

test('slash and Ctrl+K go to the ticker search', () => {
  assert.equal(press({ key: '/' }), true)
  assert.equal(press({ key: '/', shiftKey: true }), true)       // a keyboard on which / needs Shift
  assert.equal(press({ key: 'k', ctrlKey: true }), true)
  assert.equal(press({ key: 'K', metaKey: true }), true)
  assert.equal(press({ key: 'k', ctrlKey: true }, { typing: true }), true)
})

test('the keys keep their meaning everywhere else', () => {
  assert.equal(press({ key: '/' }, { typing: true }), false)
  for (const event of [{ key: 'k' }, { key: 'K', shiftKey: true, ctrlKey: true }, { key: '/', ctrlKey: true }, { key: '/', altKey: true },
    { key: 'k', ctrlKey: true, metaKey: true }, { key: '/', repeat: true }, { key: '/', defaultPrevented: true }, { key: 'a' }, {}]) {
    assert.equal(press(event), false, JSON.stringify(event))
  }
  assert.equal(press({ key: '/' }, { field: null }), false)
  assert.equal(press({ key: '/' }, { field: { disabled: true } }), false)
  assert.equal(press({ key: '/' }, { windows: [false, true] }), false)
})

test('a closed drawer that stays in the page does not block the key', () => {
  assert.equal(press({ key: '/' }, { windows: [false] }), true)
})
