/** The comparison panel against a fake backend: which result belongs to the choices on the page. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { DOWN, HOLD, backend, closeAll, mount, settle, start } from './testkit/mount.mjs'

describe('the comparison panel', () => {
  let kit, ComparePanel, answers, page
  const observer = globalThis.MutationObserver
  before(async () => {
    globalThis.MutationObserver = class { observe() {} disconnect() {} }
    kit = await start('/')
    ComparePanel = await kit.component('ComparePanel')
  })
  afterEach(async () => { await closeAll(); localStorage.clear?.() })
  after(() => { kit.stop(); globalThis.MutationObserver = observer })

  // Lines without points: the table shows them, and no chart is drawn, which needs a real browser.
  const found = change => ({ range: '3M', interval: '1d', notes: [], message: '', estimated: 0,
    lines: [{ key: 'AAPL', name: null, points: [], change, versus: 1, drawdown: -2, since: null, message: '' }] })
  async function open() {
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')]
    const shown = reactive({ symbol: 'AAPL', profile: { id: 'p' } })
    const fake = backend((method, path) => answers(path))
    page = mount({ render: () => h(ComparePanel, shown) })
    await settle()
    return { ...fake, shown }
  }

  test('a failed new choice never leaves the old lines under it, and a failed refresh keeps them', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    let up = true
    answers = () => up ? found(12.34) : DOWN
    await open()
    assert.match(page.id('compare-table').text, /\+12\.34%/)
    up = false
    await page.press('1Y')
    assert.match(page.text(), /The comparison could not load/)
    assert.equal(page.has('compare-table'), false)
    up = true
    await page.press('Retry')
    assert.match(page.id('compare-table').text, /\+12\.34%/)
    assert.doesNotMatch(page.text(), /could not load/)
    up = false
    t.mock.timers.tick(600_000)
    await settle()
    assert.match(page.text(), /could not load/)
    assert.match(page.id('compare-table').text, /\+12\.34%/, 'the same choice, ten minutes older')
  })

  test('nothing keeps loading when there is no ticker any more', async () => {
    answers = () => HOLD
    const { shown } = await open()
    assert.match(page.text(), /Loading comparison/)
    shown.symbol = ''
    await settle()
    assert.doesNotMatch(page.text(), /Loading comparison/)
  })
})
