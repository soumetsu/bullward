/** The Watch button of the chart and the movers of the dashboard, against a fake backend. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'
import { announceWatchlists } from './watchlists.js'

const list = (id, name, ...rows) => ({ id, name, tag: null, rows: rows.map(row => typeof row === 'string' ? { symbol: row } : row) })
const LISTS = '/api/profiles/p/watchlists'

describe('watchlist parts', () => {
  let kit, WatchButton, WatchlistMovers, Watchlists
  before(async () => {
    kit = await start('/')
    WatchButton = await kit.component('WatchButton')
    WatchlistMovers = await kit.component('WatchlistMovers')
    Watchlists = await kit.component('Watchlists')
  })
  afterEach(closeAll)
  after(() => kit.stop())

  /** A backend that keeps lists as the real one does. */
  function desk(lists) {
    let refusal = null
    const fake = backend((method, path, body) => {
      if (refusal && method !== 'GET') return refusal
      if (method === 'POST') { lists.push(list('new', body.name, ...body.symbols)); return { id: 'new' } }
      const [, id, , symbol] = path.slice(LISTS.length).split('/')
      const found = lists.find(item => item.id === id)
      if (method === 'PUT') found.rows.push({ symbol })
      if (method === 'DELETE') found.rows = found.rows.filter(row => row.symbol !== symbol)
      return method === 'GET' ? lists : {}
    })
    return { ...fake, refuse: answer => { refusal = answer }, changes: () => fake.calls.filter(call => !call.startsWith('GET')) }
  }
  async function button(lists, symbol = 'AAPL') {
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')]
    const fake = desk(lists), shown = reactive({ profile: { id: 'p' }, symbol })
    const page = mount({ render: () => h(WatchButton, shown) })
    await settle()
    return { ...fake, page, shown }
  }

  test('one press adds the ticker, another takes it off again', async () => {
    const { page, changes } = await button([list('a', 'Tech', 'MSFT'), list('b', 'Funds', 'SPY', 'QQQ')])
    assert.match(page.id('watch-toggle').text, /☆ Watch$/)
    await page.press('watch-toggle')
    await page.press('+Tech')
    assert.deepEqual(changes(), [`PUT ${LISTS}/a/symbols/AAPL`])
    assert.match(page.id('watch-done').text, /AAPL added to Tech/)
    assert.match(page.id('watch-toggle').text, /★ Watching/)
    assert.equal(page.pressed().length, 1)
    await page.press('✓Tech')
    assert.deepEqual(changes().slice(1), [`DELETE ${LISTS}/a/symbols/AAPL`])
    assert.match(page.id('watch-toggle').text, /☆ Watch$/)
  })

  test('imported holdings and the only ticker of a list are not removed here', async () => {
    const { page, changes } = await button([list('a', 'Desk', { symbol: 'AAPL', shares: '2' }, 'SPY'), list('b', 'One', 'AAPL')])
    await page.press('watch-toggle')
    await page.press('✓Desk')
    assert.match(page.id('watch-done').text, /AAPL has imported holdings/)
    await page.press('✓One')
    assert.match(page.id('watch-done').text, /AAPL is the only ticker/)
    assert.deepEqual(changes(), [])
  })

  test('without a watchlist it makes one', async () => {
    const { page, changes } = await button([])
    await page.press('watch-toggle')
    await page.press('+New watchlist with AAPL')
    assert.deepEqual(changes(), ['POST ' + LISTS])
    assert.match(page.text(), /★ Watching/)
  })

  test('a refused change says so and changes nothing', async () => {
    const { page, refuse, shown } = await button([list('a', 'Tech', 'MSFT')])
    await page.press('watch-toggle')
    refuse(fail(409, 'This watchlist is full. It holds 500 tickers.'))
    await page.press('+Tech')
    assert.match(page.text(), /This watchlist is full/)
    assert.match(page.id('watch-toggle').text, /☆ Watch$/)
    shown.symbol = 'MSFT'
    await settle()
    assert.doesNotMatch(page.text(), /full/)
    assert.match(page.id('watch-toggle').text, /★ Watching/)
  })

  const quote = (symbol, percent, time = Date.parse('2026-12-24T18:00:00Z')) => ({ symbol, last: 100, percent, time })
  const wanted = path => new URL(path, 'http://x').searchParams.get('symbols').split(',')

  test('the movers ask in groups of 40, at most 120 tickers, each once', async () => {
    const many = Array.from({ length: 130 }, (_, index) => 'T' + index)
    const { calls } = backend((method, path) => path === LISTS ? [list('a', 'Many', ...many), list('b', 'Again', 'T1', 'T2')]
      : { items: wanted(path).map(symbol => quote(symbol, Number(symbol.slice(1)) - 60)) })
    const page = mount(WatchlistMovers, { profile: { id: 'p' } })
    await settle()
    const asked = calls.filter(call => call.includes('/tape')).map(call => wanted(call.split(' ')[1]))
    assert.deepEqual(asked.map(group => group.length), [40, 40, 40])
    assert.equal(new Set(asked.flat()).size, 120)
    assert.match(page.text(), /120 of 120 tickers traded/)
    assert.match(page.text(), /The first 120 of 130 tickers are checked/)
    assert.match(page.text(), /T119 ?\$100\.00 ?\+59\.00%/)
    assert.match(page.text(), /T0 ?\$100\.00 ?-60\.00%/)
  })

  test('a failed refresh keeps the last values and says so', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    let answer = { items: [quote('AAPL', 2), quote('MSFT', -1)] }
    backend((method, path) => path === LISTS ? [list('a', 'Tech', 'AAPL', 'MSFT')] : answer)
    const page = mount(WatchlistMovers, { profile: { id: 'p' } })
    await settle()
    assert.match(page.text(), /AAPL ?\$100\.00 ?\+2\.00%/)
    answer = DOWN
    t.mock.timers.tick(60_000)
    await settle()
    assert.match(page.text(), /Some quotes could not refresh/)
    assert.match(page.text(), /AAPL ?\$100\.00 ?\+2\.00%/)
    answer = { items: [quote('MSFT', 4)] }
    t.mock.timers.tick(60_000)
    await settle()
    assert.doesNotMatch(page.text(), /could not refresh/)
    assert.match(page.text(), /MSFT ?\$100\.00 ?\+4\.00%/)
    assert.match(page.text(), /AAPL ?\$100\.00 ?\+2\.00%/)
  })

  test('a ticker pushed past the limit keeps no old quote', async () => {
    const lists = [list('m', 'Many', ...Array.from({ length: 120 }, (_, index) => 'T' + index))]
    backend((method, path) => path === LISTS ? lists : { items: wanted(path).map(symbol => quote(symbol, symbol === 'T119' ? 90 : 1)) })
    const page = mount(WatchlistMovers, { profile: { id: 'p' } })
    await settle()
    assert.match(page.text(), /T119/)
    lists.unshift(list('a', 'First', 'NEW'))
    announceWatchlists()
    await settle()
    assert.doesNotMatch(page.text(), /T119/)
    assert.match(page.text(), /120 of 120 tickers traded/)
  })

  test('the list editor says which tickers it started from, and reads the list again when refused', async () => {
    const lists = [list('a', 'Mine', 'SPY', 'QQQ')], sent = []
    const { calls } = backend((method, path, body) => {
      if (path !== LISTS) return { items: [] }
      if (method === 'POST') { sent.push(body); return fail(409, 'This watchlist was changed in another window.') }
      return lists
    })
    const page = mount(Watchlists, { profile: { id: 'p' }, portfolios: [] })
    await settle()
    await page.press('Edit watchlist')
    lists[0] = list('a', 'Mine', 'SPY', 'QQQ', 'NVDA')
    await page.press('Save')
    assert.deepEqual([sent[0].id, sent[0].base, sent[0].symbols], ['a', ['SPY', 'QQQ'], ['SPY', 'QQQ']])
    assert.match(page.text(), /changed in another window/)
    assert.equal(calls.filter(call => call === 'GET ' + LISTS).length, 2)
    await page.press('Cancel')
    await page.press('Edit watchlist')
    await page.press('Save')
    assert.deepEqual(sent[1].base, ['SPY', 'QQQ', 'NVDA'])
  })

  test('the movers say when there is nothing to show', async () => {
    const { release } = backend(() => HOLD)
    const page = mount(WatchlistMovers, { profile: { id: 'p' } })
    await settle()
    assert.match(page.text(), /Loading watchlist quotes/)
    await release([])
    assert.match(page.text(), /no tickers yet/)
  })
})
