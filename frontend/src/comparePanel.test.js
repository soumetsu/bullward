/** The comparison panel against a fake backend: which result belongs to the choices on the page. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'

describe('the comparison panel', () => {
  let kit, ComparePanel, answers, page
  before(async () => {
    kit = await start('/')
    ComparePanel = await kit.component('ComparePanel')
  })
  afterEach(async () => { await closeAll(); localStorage.clear?.() })
  after(() => kit.stop())

  // Lines without points: the table shows them, and no chart is drawn, which needs a real browser.
  const found = change => ({ range: '3M', interval: '1d', notes: [], message: '', estimated: 0,
    lines: [{ key: 'AAPL', name: null, points: [], change, versus: 1, drawdown: -2, since: null, message: '' }] })
  async function open(props = { symbol: 'AAPL', profile: { id: 'p' } }) {
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')]
    const shown = reactive(props)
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

  const LV = 'lv_' + 'a'.repeat(32)
  const account = { ...found(-4), assumed: 5, cost_level: -20, gain: { percent: 25, amount: 500, cost: 2000, counted: 2, holdings: 3 },
    lines: [{ key: 'portfolio', name: null, points: [], change: -4, versus: null, drawdown: -6, since: null, message: '' }],
    holdings: [
      { symbol: 'AAPL', kind: 'stock', quantity: 10, value: 1900, cost: 1000, average: 100, price: 190, gain: 90, change: 3.25, versus: -1, since: null },
      { symbol: 'AAPL270115C00200000', kind: 'option', quantity: 1, value: null, cost: 500, average: 5, price: null, gain: null, change: null, versus: null, since: null }] }

  test('a portfolio shows its gain since the purchase and every holding', async () => {
    answers = () => account
    const { calls } = await open({ profile: { id: 'p' }, portfolios: [{ id: 'b', name: 'Mine' }] })
    assert.match(calls[0], /^GET \/api\/compare\/portfolio\?book=all&profile=p&range=3M&benchmarks=SPY$/)
    assert.equal(page.id('compare-gain').text, 'Gain since purchase +25.00% (+$500.00) from the average prices of 2 of 3 holdings')
    const table = page.id('compare-holdings').text
    assert.match(table, /AAPL 10 ?\$100\.00 ?\$190\.00 ?\+90\.00% ?\+3\.25% ?-1\.00 pts/)
    assert.match(table, /AAPL \$200 Call · Jan 15, 2027.*?1 ?\$5\.00 ?—/)
    assert.match(page.text(), /Deposits and imports are not counted as gains/)
  })

  test('LIVE accounts have their own address, choice and pace', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    answers = () => account
    const { calls, shown } = await open({ profile: { id: 'p' }, accounts: [{ id: LV, name: 'Schwab' }] })
    assert.equal(calls[0], 'GET /api/live/compare?account=all&range=3M&benchmarks=SPY')
    assert.match(page.text(), /Account against the market/)
    page.id('compare-book').set(LV)
    await settle()
    assert.equal(calls[1], `GET /api/live/compare?account=${LV}&range=3M&benchmarks=SPY`)
    assert.match(page.id('compare-table').text, /Schwab/)
    await page.press('1D')
    t.mock.timers.tick(60_000)
    await settle()
    assert.equal(calls.length, 3, 'the broker is not asked every minute')
    t.mock.timers.tick(240_000)
    await settle()
    assert.equal(calls.length, 4)
    shown.accounts = [{ id: LV, name: 'Renamed' }]
    await settle()
    assert.equal(calls.length, 4, 'a new list with the same accounts asks for nothing')
    shown.version = '2'
    await settle()
    assert.equal(calls.length, 5, 'a holding was added')
  })

  test('a LIVE page hears that the sign-in ended', async () => {
    answers = () => fail(401, 'Sign in again.')
    let lost = 0
    await open({ profile: { id: 'p' }, accounts: [{ id: LV, name: 'Schwab' }], onSessionLost: () => { lost += 1 } })
    assert.equal(lost, 1)
    assert.match(page.text(), /Sign in again/)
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
