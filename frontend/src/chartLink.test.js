/** The holdings and watchlist pop-outs: their address, what they show, and the chart of the window that opened them. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { announceChart, answerPopout, chartAnswer, openerChart, showInChart } from './chartLink.js'
import { parseRoute, popoutHref, routeHref } from './routes.js'
import { backend, closeAll, mount, settle, start } from './testkit/mount.mjs'

const origin = 'http://localhost'
const at = search => ({ location: new URL('/' + search, origin), closed: false, posted: [], postMessage(...message) { this.posted.push(message) } })
const popup = opener => ({ location: new URL('/?source=live&panel=holdings', origin), opener, opened: [], open(...args) { this.opened.push(args) } })

test('the list pop-outs belong to the PAPER chart and keep the chosen watchlist', () => {
  for (const panel of ['holdings', 'watchlists']) {
    assert.equal(parseRoute(popoutHref(origin + '/?source=live&symbol=AAPL', { panel, symbol: 'AAPL' })).popout, panel)
    assert.equal(popoutHref(origin + '/?source=live&env=live', { panel }), null)
    assert.equal(parseRoute(origin + '/?source=live&env=live&panel=' + panel).popout, null)
    assert.equal(parseRoute(origin + '/?source=replay&panel=' + panel).popout, null)
    assert.doesNotMatch(routeHref('live', { panel, env: 'live' }), /panel/)
  }
  const list = panel => parseRoute(popoutHref(origin + '/?source=live&list=old', { panel, list: 'list-2' })).list
  assert.deepEqual([list('watchlists'), list('holdings'), list('order')], ['list-2', '', ''])
  assert.equal(parseRoute(origin + '/?source=live&panel=watchlists&list=' + encodeURIComponent('<b>')).list, '')
  assert.doesNotMatch(popoutHref(origin + '/?source=live', { panel: 'watchlists', list: undefined }), /list=/)
  assert.doesNotMatch(popoutHref(origin + '/?source=live', { panel: 'holdings', list: 'list-2' }), /list=/)
})

test('a ticker goes to the PAPER chart that opened the pop-out, and nowhere else', () => {
  const chart = at('?source=live&symbol=SPY'), win = popup(chart)
  assert.equal(openerChart(win).symbol, 'SPY')
  assert.equal(showInChart('AAPL', win), true)
  assert.deepEqual(chart.posted.map(([message, target]) => [message.symbol, target]), [['AAPL', origin]])
  assert.equal(win.opened.length, 0)
  const elsewhere = { closed: false, get location() { throw new Error('another origin') } }
  for (const opener of [null, { ...at('?source=live'), closed: true }, at('?source=analyzer&symbol=SPY'), at('?source=live&env=live'), at('?source=live&feed=paper'),
    at('?source=live&panel=chart'), { ...at(''), location: new URL('https://example.test/?source=live') }, elsewhere]) {
    const other = popup(opener)
    assert.equal(showInChart('AAPL', other), false)
    assert.deepEqual(other.opened, [['/?source=live&symbol=AAPL', 'bullward-chart']])
    assert.equal(opener?.posted?.length ?? 0, 0)
  }
})

test('the chart answers with the ticker it shows, and both sides ignore other messages', () => {
  const chart = at('?source=live&symbol=SPY'), win = popup(chart), asked = []
  showInChart('AAPL', win)
  let shows = 'SPY'
  const ask = (data, from = origin) => answerPopout({ data, origin: from, source: win }, next => { asked.push(next); shows = next }, () => shows, chart)
  win.posted = []
  win.postMessage = (...message) => win.posted.push(message)
  const [request] = chart.posted[0]
  ask(request)
  assert.deepEqual([asked, chartAnswer({ data: win.posted[0][0], origin }, win)], [['AAPL'], 'AAPL'])
  for (const [data, from] of [[request, 'https://example.test'], [{ ...request, symbol: 'not a ticker' }], [{ ...request, symbol: null }], [null], ['AAPL'], [{ symbol: 'AAPL' }]]) ask(data, from)
  assert.deepEqual([asked.length, win.posted.length], [1, 1])
  const answer = win.posted[0][0]
  for (const event of [{ data: answer, origin: 'https://example.test' }, { data: request, origin }, { data: { ...answer, symbol: '<b>' }, origin }, { data: undefined, origin }]) assert.equal(chartAnswer(event, win), '')
  announceChart('AAPL', { setItem() { throw new Error('blocked') } })
})

describe('the pop-out window', () => {
  let kit, ListPopout, page, chart
  const lists = [{ id: 'one', name: 'Metals', rows: [{ symbol: 'GLD', price: 300 }] }, { id: 'two', name: 'Chips', tag: 'book', rows: [{ symbol: 'NVDA', price: 180 }] }]
  const portfolio = { id: 'book', name: 'Default', position_details: [{ symbol: 'AAPL', shares: 2, price: '200', name: 'Apple' }, { symbol: 'B', shares: 6, price: '40', name: 'Barrick' }] }
  before(async () => { kit = await start('/?source=live&panel=holdings'); ListPopout = await kit.component('ListPopout') })
  afterEach(closeAll)
  after(() => kit.stop())
  async function open(own = {}, opener = at('?source=live&symbol=AAPL')) {
    chart = window.opener = opener
    window.opened = []
    window.open = (...args) => { window.opened.push(args); return null }
    backend((method, path) => path.includes('/watchlists') ? lists : [])
    page = mount(ListPopout, { panel: 'holdings', list: '', profile: { id: 'p' }, portfolio, market: 'RTH', ...own })
    await settle()
  }
  const tell = async (type, event) => { for (const listener of window.listeners[type] ?? []) listener(event); await settle() }

  test('each opens on its own tab, and the watchlist that was open is open again', async () => {
    await open()
    assert.deepEqual([page.pressed()[0], document.title], ['Holdings', 'Holdings · Bullward'])
    assert.ok(page.button('AAPL') && page.button('B') && !page.button('↗'))
    page.close()
    await open({ panel: 'watchlists', list: 'one' })
    assert.deepEqual([page.pressed()[0], document.title], ['Watchlists', 'Watchlists · Bullward'])
    assert.ok(page.button('GLD') && !page.button('NVDA'))
    page.close()
    await open({ panel: 'watchlists', list: 'gone' })
    assert.ok(page.button('NVDA'), 'else the list of this portfolio')
  })

  test('a press changes the chart, and the pop-out says when the chart had to stay', async () => {
    await open()
    await page.press('B')
    assert.deepEqual(chart.posted.map(([message]) => message.symbol), ['B'])
    const answer = symbol => tell('message', { origin: location.origin, data: { type: 'bullward-chart-shows', symbol } })
    await answer('B')
    assert.doesNotMatch(page.text(), /stays on/)
    await answer('AAPL')
    assert.match(page.text(), /The chart stays on AAPL while an order, an AI decision or automation is running there/)
    await page.press('B')
    assert.doesNotMatch(page.text(), /stays on/, 'a new try clears it')
    assert.equal(window.opened.length, 0)
  })

  test('without a chart to change, a separate tab opens and nothing else moves', async () => {
    await open({}, at('?source=analyzer&symbol=MSFT'))
    await page.press('B')
    assert.deepEqual([window.opened, chart.posted], [[['/?source=live&symbol=B', 'bullward-chart']], []])
    assert.match(page.text(), /B opened in a separate chart tab/)
  })

  test('a closed pop-out listens no more', async () => {
    await open()
    page.close()
    assert.deepEqual(['message', 'storage', 'focus'].map(type => window.listeners[type]?.length ?? 0), [0, 0, 0])
  })
})
