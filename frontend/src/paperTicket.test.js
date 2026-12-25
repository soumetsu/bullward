/** The mounted paper order window against a fake backend: shares owned, prices to pick, and what looks selected. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { backend, closeAll, mount, settle, start } from './testkit/mount.mjs'

const CODE = 'SPY261231C00740000'
const contract = { symbol: CODE, kind: 'CALL', strike: 740, expiry: '2026-12-31', bid: '1.90', ask: '2.00', time: 1_800_000_000_000, delay: 15, source: 'Webull sandbox' }
const later = { ...contract, symbol: 'SPY270108C00740000', expiry: '2027-01-08', ask: '3.00' }

describe('the paper order window', () => {
  let kit, PaperAccount, page, quote, sent, inSession
  before(async () => { kit = await start('/?env=paper'); PaperAccount = await kit.component('PaperAccount') })
  afterEach(closeAll)
  after(() => kit.stop())

  function answer(method, path, body) {
    if (method === 'POST') { sent.push(body); return { id: 7, status: 'pending', trigger_price: body.trigger_price, order_type: body.order_type, message: 'ok' } }
    if (path.startsWith('/api/paper/closed')) return { positions: [] }
    if (path.startsWith('/api/paper')) return { account: { symbol: 'SPY', cash: '9000', shares: 2 }, orders: [], pnl: [], replays: [], last_trade: { id: 1, price: 740.4, in_session: inSession } }
    if (path.startsWith('/api/stocks/details')) return { quote }
    const next = path.includes('expiry=2027')
    return { spot: 740, dates: ['2026-12-31', '2027-01-08'], expiry: next ? '2027-01-08' : '2026-12-31', contracts: [next ? later : contract] }
  }
  async function open(own = {}, others = [{ id: 'b', position_details: [{ symbol: 'SPY', shares: 3 }] }], market = 'RTH') {
    sent = []
    inSession = market === 'RTH'
    quote = { price: 740.39, bid: 740.38, ask: 740.41, source: 'schwab', delayed: false, quote_time_ms: 1_800_000_000_000 }
    const venue = { id: 'a', name: 'Default', cash: '9000', position_details: [{ symbol: 'SPY', shares: 2 }], ...own }
    const { calls } = backend(answer)
    page = mount(PaperAccount, { live: true, ordersOnly: true, book: 'a', symbol: 'SPY', portfolioName: 'Default', venue, portfolios: [venue, ...others], market })
    await settle()
    return calls
  }
  const pressed = () => page.pressed()
  const quotes = calls => calls.filter(call => call.includes('/api/stocks/details')).length

  test('shares in this account and in all paper accounts, also while the chain is open and on Webull paper', async () => {
    await open()
    const owned = /You own 2 shares of SPY in this account ?5 shares in all 2 paper accounts/
    assert.match(page.id('held-shares').text, owned)
    await page.press('Options chain')
    assert.match(page.id('held-shares').text, owned)
    page.close()
    await open({ webull: true })
    assert.match(page.id('held-shares').text, owned)
    page.close()
    await open({ webull: true, position_details: [] }, [])
    assert.equal(page.id('held-shares').text, 'You own 0 shares of SPY in this account')
  })

  test('only the instrument that is open looks selected, and in the chain only the price the order uses', async () => {
    await open()
    assert.deepEqual(pressed(), ['Shares', 'Buy'])
    await page.press('Options chain')
    assert.deepEqual(pressed(), ['Options chain'])
    await page.press('2.00')
    assert.deepEqual(pressed(), ['Options chain', '2.00', 'Ask 2.00'])
    await page.press('Mid')
    assert.deepEqual(pressed(), ['Options chain', 'Mid 1.95'])
  })

  test('bid, mid and ask fill a limit and a stop price; a market order has none', async () => {
    await open()
    assert.equal(page.has('price-picks'), false)
    for (const [type, pick, price] of [['limit', 'Mid', '740.39'], ['stop', 'Bid', '740.38'], ['limit', 'Ask', '740.41']]) {
      await page.type('Order type', type)
      await page.press(pick)
      assert.equal(String(page.field(type === 'limit' ? 'Limit price' : 'Stop price').value), price)
      assert.equal(/can trigger at once/.test(page.id('price-picks').text), type === 'stop')
      await page.press('Review Buy')
      await page.press('order-confirm-submit')
      assert.deepEqual([sent.at(-1).order_type, sent.at(-1).trigger_price], [type, price])
    }
    await page.press('Sell')
    await page.press('Mid')
    assert.equal(String(page.field('Limit price').value), '740.40', 'a sale rounds up')
  })

  test('without a quote nothing can be picked and the price is typed', async () => {
    await open()
    quote = { price: 740.39, source: 'webull' }
    await page.type('Order type', 'limit')
    assert.ok(['Bid', 'Mid', 'Ask'].every(name => page.button(name).disabled))
    assert.match(page.id('price-picks').text, /No usable bid and ask right now/)
  })

  test('quotes are read every 3 seconds while a price is chosen, and every 30 otherwise', async t => {
    t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: 1_800_000_000_000 })
    const pass = async ms => { t.mock.timers.tick(ms); await settle() }
    const calls = await open()
    await pass(3000)
    assert.equal(quotes(calls), 1)
    await page.type('Order type', 'limit')
    assert.equal(quotes(calls), 2, 'at once')
    await pass(3000)
    assert.equal(quotes(calls), 3)
    await page.press('Bid')
    quote = { ...quote, bid: 740.4 }
    await pass(3000)
    assert.match(page.button('Bid').text, /740\.40/)
    assert.equal(String(page.field('Limit price').value), '740.38', 'the chosen price does not follow the quote')
    await page.type('Order type', 'market')
    const before = quotes(calls)
    await pass(6000)
    assert.equal(quotes(calls), before)
    // The chain replaces the ticket, which comes back with a market order.
    await page.type('Order type', 'limit')
    await page.press('Options chain')
    const chain = quotes(calls)
    await pass(6000)
    assert.equal(quotes(calls), chain, 'not while the chain is open')
    await page.press('Shares')
    const back = quotes(calls)
    await pass(6000)
    assert.equal(quotes(calls), back, 'not for the new market order')
  })

  test('a tab that is shown again reads the quote at once, and a closed window listens no more', async () => {
    const listeners = new Set(), { addEventListener, removeEventListener } = document
    Object.assign(document, { addEventListener: (type, listener) => type === 'visibilitychange' && listeners.add(listener), removeEventListener: (_, listener) => listeners.delete(listener) })
    try {
      const calls = await open(), tell = async hidden => { document.hidden = hidden; listeners.forEach(listener => listener()); await settle() }
      await tell(true)
      assert.equal(quotes(calls), 1)
      await tell(false)
      assert.equal(quotes(calls), 2)
      page.close()
      assert.equal(listeners.size, 0)
    } finally { Object.assign(document, { hidden: false, addEventListener, removeEventListener }) }
  })

  test('Webull paper shares take the stock quote; a local contract warns when the order would be declined', async () => {
    await open({ webull: true })
    await page.press('Ask')
    assert.match(page.text(), /\$740\.41 at limit/)
    assert.match(page.id('price-picks').text, /Schwab real-time · quote/)
    await page.press('BUY · Webull paper')
    assert.deepEqual([sent[0].code, sent[0].side, sent[0].limit], ['SPY', 'BUY', '740.41'])
    page.close()
    await open()
    await page.press('Options chain')
    await page.press('2.00')
    assert.equal(page.has('limit-misses'), false)
    await page.press('Mid')
    assert.match(page.id('limit-misses').text, /Below the ask of \$2\.00 from .*at that ask it is declined/)
    assert.match(page.id('price-picks').text, /15 min delay/)
    await page.press('1.90')
    assert.equal(page.has('limit-misses'), false, 'a sale at the bid')
    await page.press('Ask')
    assert.match(page.id('limit-misses').text, /Above the bid of \$1\.90 from .*at that bid it is declined/)
    page.close()
    await open({ webull: true })
    await page.press('Options chain')
    await page.press('2.00')
    await page.press('Mid')
    assert.equal(page.has('limit-misses'), false, 'a Webull order can wait')
    page.close()
    contract.ask = null
    try {
      await open()
      await page.press('Options chain')
      await page.press('1.90')
      await page.type('Side', 'BUY')
      assert.match(page.id('limit-misses').text, /No ask is quoted now/)
    } finally { contract.ask = '2.00' }
  })

  test('a contract of a later expiry stays chosen when the chain refreshes', async t => {
    t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: 1_800_000_000_000 })
    await open()
    await page.press('Options chain')
    await page.press('Next expiration')
    await page.press('3.00')
    t.mock.timers.tick(30_000)
    await settle()
    assert.match(page.id('chosen-contract').text, /^CALL · 740 · Fri, Jan 8, 2027/)
    assert.ok(page.has('price-picks'))
  })

  const send = async () => { await page.press('Review Buy'); await page.press('order-confirm-submit'); return sent.at(-1) }

  test('a limit order gets its trading hours, a stop stays in regular hours and a market order has none', async () => {
    await open()
    assert.equal(page.has('Trading hours'), false)
    assert.equal('hours' in await send(), false)
    await page.type('Order type', 'limit')
    assert.deepEqual([page.field('Trading hours').value, page.has('hours-note')], ['regular', false])
    await page.press('Ask')
    assert.equal((await send()).hours, 'regular')
    await page.type('Trading hours', 'all_day')
    await page.press('Review Buy')
    assert.match(page.id('order-confirm-box').text, /BUY 1 SPY · LIMIT @ \$740\.41 · 24 hours · Est\. cost/)
    await page.type('Trading hours', 'extended')
    assert.equal(page.has('order-confirm-box'), false, 'another choice needs another look')
    assert.equal((await send()).hours, 'extended')
    await page.type('Order type', 'stop')
    assert.equal(page.has('Trading hours'), false)
    assert.match(page.text(), /Stops work in regular hours only/)
    await page.press('Ask')
    assert.equal((await send()).hours, 'regular')
  })

  test('a market order takes the displayed trade in regular hours only', async () => {
    await open()
    assert.equal(page.has('market-note'), false)
    await page.type('Execution', 'now')
    await page.press('Review Buy')
    assert.match(page.id('order-confirm-box').text, /BUY 1 SPY · MARKET @ \$740\.40 \(last\)/)
    await page.press('order-confirm-submit')
    assert.equal(sent.at(-1).quote_id, 1)
    page.close()
    await open({}, [], 'ATH')
    assert.match(page.id('market-note').text, /^It is after hours now\. A market order fills in regular hours only, so this one waits for the next regular open\./)
    assert.deepEqual(page.field('Execution').options, ['Last recorded trade unavailable', 'First trade after the next regular open'])
    await page.press('Review Buy')
    assert.match(page.id('order-confirm-box').text, /MARKET \(next regular open\)/)
    await page.press('order-confirm-submit')
    assert.deepEqual([sent.at(-1).order_type, sent.at(-1).quote_id, 'hours' in sent.at(-1)], ['market', null, false])
  })

  for (const [phase, hours, label] of [['PRE', 'extended', 'extended hours'], ['ATH', 'extended', 'extended hours'], ['OVN', 'all_day', '24 hours'], ['closed', 'extended', 'extended hours']]) {
    test(`market phase ${phase}: one press turns the market order into a limit order that can trade`, async () => {
      await open({}, [], phase)
      await page.press(`Use a limit order in ${label}`)
      assert.deepEqual([page.field('Order type').value, page.field('Trading hours').value, page.has('market-note')], ['limit', hours, false])
      await page.press('Ask')
      const order = await send()
      assert.deepEqual([order.order_type, order.hours, order.trigger_price], ['limit', hours, '740.41'])
    })
  }

  test('a limit order starts with the hours that trade now until another choice is made', async () => {
    for (const [phase, hours] of [['RTH', 'regular'], ['PRE', 'extended'], ['ATH', 'extended'], ['OVN', 'all_day'], ['closed', 'regular'], [undefined, 'regular']]) {
      await open({}, [], phase)
      await page.type('Order type', 'limit')
      assert.equal(page.field('Trading hours').value, hours, String(phase))
      page.close()
    }
  })

  test('the hours of a limit order never change by themselves while it is written', async () => {
    await open()
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')]
    const venue = { id: 'a', name: 'Default', cash: '9000', position_details: [] }
    const shown = reactive({ live: true, ordersOnly: true, book: 'a', symbol: 'SPY', portfolioName: 'Default', venue, portfolios: [venue], market: undefined })
    page.close()
    page = mount({ render: () => h(PaperAccount, shown) })
    await settle()
    const phase = async name => { shown.market = name; await settle(); return page.field('Trading hours')?.value }
    await page.type('Order type', 'limit')
    assert.equal(await phase('RTH'), 'regular', 'the phase was not known before')
    assert.equal(await phase('ATH'), 'regular', 'the market closed meanwhile')
    await page.type('Order type', 'market')
    await page.type('Order type', 'limit')
    assert.equal(page.field('Trading hours').value, 'extended', 'a new limit order starts with the hours of now')
    await page.type('Trading hours', 'all_day')
    assert.equal(await phase('RTH'), 'all_day')
  })

  test('a stop outside regular hours says that it waits and offers no limit order at its price', async () => {
    await open({}, [], 'ATH')
    await page.type('Order type', 'stop')
    assert.match(page.id('market-note').text, /A stop order works in regular hours only, so this one waits for the next regular open\.$/)
    assert.doesNotMatch(page.text(), /Use a limit order/)
    await page.press('Bid')
    assert.equal((await send()).hours, 'regular')
  })

  test('after hours, one press changes a waiting order to the hours that trade now', async () => {
    await open({}, [], 'ATH')
    await page.type('Order type', 'limit')
    await page.type('Trading hours', 'regular')
    assert.match(page.id('hours-note').text, /waits for the next regular session/)
    await page.press('Use extended hours')
    assert.equal(page.field('Trading hours').value, 'extended')
    assert.match(page.id('hours-note').text, /Spreads are wider/)
    await page.press('Ask')
    assert.equal((await send()).hours, 'extended')
  })

  test('Webull paper shares take trading hours, contracts and local shares in the chain do not', async () => {
    await open({ webull: true }, [], 'OVN')
    await page.press('Ask')
    await page.press('BUY · Webull paper')
    assert.equal('hours' in sent.at(-1), false, 'regular hours are the default')
    await page.press('Use 24 hours')
    assert.match(page.id('hours-note').text, /Check the price in Webull/)
    assert.match(page.text(), /only for the stocks and ETFs that it trades overnight/)
    await page.press('Ask')
    await page.press('BUY · Webull paper')
    assert.equal(sent.at(-1).hours, 'all_day')
    await page.press('Options chain')
    await page.press('2.00')
    assert.deepEqual([page.has('Contracts'), page.has('Trading hours')], [true, false])
    assert.match(page.text(), /Options trade in regular hours only/)
    assert.doesNotMatch(page.text(), /24-hour orders/)
    await page.press('BUY · Webull paper')
    assert.deepEqual([sent.at(-1).option, 'hours' in sent.at(-1)], [true, false])
  })

  test('each expiration of the chain starts with its day and the days left', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-24T18:00:00Z') })
    await open()
    await page.press('Options chain')
    assert.equal(page.id('chain-expiry').text, 'Thu, Dec 31, 2026 7 DTE Webull sandbox · 15 min delay')
    assert.deepEqual(page.field('Expiration').options, ['Thu, Dec 31, 2026 · 7 DTE', 'Fri, Jan 8, 2027 · 15 DTE'])
    assert.equal(page.field('Expiration').value, '2026-12-31')
    assert.ok(page.button('Next expiration · Fri, Jan 8, 2027 · 15 DTE'))
    await page.press('2.00')
    assert.equal(page.id('chosen-contract').text, 'CALL · 740 · Thu, Dec 31, 2026 · 7 DTE')
  })
})
