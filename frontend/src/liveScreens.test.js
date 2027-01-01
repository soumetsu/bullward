/** The mounted LIVE components against a fake backend: what stays on screen, and what can be pressed, when requests fail. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'
import { KILL_WAIT_MS } from './liveStatus.js'

const A = 'lv_' + 'a'.repeat(32), B = 'lv_' + 'b'.repeat(32), INTENT = 'c'.repeat(32), HELD = 'AAPL270115C00200000'
const status = (account = A, name = 'Alpha', changes) => ({ account, provider: 'schwab', name, mask: '…1111', orders_available: true, can_cancel: true, reason: null, active: true, problem: null,
  activated_at: '2026-12-23T15:00:00Z', rearm_needed: false, rearm_text: 'RE-ARM', activation_text: 'ACTIVATE', limits: null, unresolved: 0, ...changes })
const execution = changes => ({ locked: false, locks: [], consent_seconds: 60, kill: { on: false, reason: null, by_setting: [], rearm_text: 'RE-ARM' }, fees: {}, typed_above: {}, suggested_limits: {}, accounts: [status()], ...changes })
const ON = { on: true, reason: 'The kill switch is on.', by_setting: [], rearm_text: 'RE-ARM' }
const KILLED = execution({ kill: ON, accounts: [status(A, 'Alpha', { rearm_needed: true })] })          // a kill takes the re-arm of every account
const killedNow = status => ({ killed: true, accounts: [{ account: A, cancelled: [], open: [], read: true, complete: true, as_of: '2026-12-23T15:00:00Z' }], notes: [], status })
const orders = changes => ({ account: A, read: true, complete: true, message: '', as_of: '2026-12-23T15:00:00Z', open: [], recent: [], ledger: [], positions_read: true, positions: [], expiring_today: [], unresolved: 0, ...changes })
const review = changes => ({ intent: INTENT, consent: 'd'.repeat(64), can_confirm: true, confirm_text: null, expires_at: null, order: { instrument: 'AAPL', quantity: 5, order_type: 'limit', limit_price: '190.00', stop_price: null },
  gates: [{ code: 'x', ok: true, message: 'Fine.' }], warnings: [], notice: null, locks: [], estimate: { price: '190', value: '950.00', fees: '0.00', total: '950.00', note: '' }, ...changes })
const outcome = state => ({ state, side: 'buy', quantity: 5, instrument: 'AAPL', events: [] })
const PROTECTION = { ref: '1'.repeat(64), side: 'SELL', quantity: '5', symbol: 'AAPL', role: 'exit', protective: true }
const REACHED = /may have reached the broker/

describe('the LIVE screens', () => {
  let kit, live, page
  const parts = {}
  before(async () => {
    kit = await start()
    live = await kit.module('liveStatus.js')
    for (const name of ['LiveAccounts', 'LiveActivation', 'LiveBar', 'LiveBrokerAccount', 'LiveChartTrade', 'LiveContracts', 'LiveEmergency', 'LiveExecution', 'LiveExpiryAlerts', 'LiveOrders', 'LiveTrade', 'TradingBlotter', 'LiveTicket', 'LiveConnect', 'CsvImport']) parts[name] = await kit.component(name)
  })
  afterEach(async () => { await closeAll(); live.resetLiveStatus({}); live.keptAnswers.clear(); localStorage.removeItem('bullward-live-account-p') })
  after(() => kit.stop())

  /** Routes of one working account; `changes` are looked up first, by the end of the path. */
  const routes = (changes = {}) => (method, path, body) => {
    const own = Object.keys(changes).find(end => path.endsWith(end))
    if (own) return typeof changes[own] === 'function' ? changes[own](body, method, path) : changes[own]
    if (path === '/api/live/execution') return execution()
    if (path.endsWith('/orders')) return orders()
    if (path.endsWith('/prepare')) return review()
    return { quote: null }
  }
  async function open(name, props) { page = mount(parts[name], props); await settle(); return page }
  const chart = props => open('LiveChartTrade', { profile: 'p', symbol: 'AAPL', session: 'RTH', ...props })
  /** A component whose props can change: `shown` is reactive. */
  async function follow(name, props) {
    const { h, reactive } = await import('vue')
    const shown = reactive(props)
    page = mount({ setup: () => () => h(parts[name], shown) })
    await settle()
    return shown
  }
  const asks = () => { let held = false; for (const listener of window.listeners.beforeunload ?? []) listener({ preventDefault() { held = true } }); return held }
  const clock = (t, now = 1_800_000_000_000) => t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now })
  const pass = async (t, ms) => { t.mock.timers.tick(ms); await settle() }
  async function fill() { await page.type('Shares', '5'); await page.type('Limit price', '190.00'); await page.press('Review buy') }

  // ---------------------------------------------------------------- H1: a failed read removes nothing

  test('a lost confirmation keeps the ticket, its warning, the orders and the emergency controls while nothing answers', async () => {
    let down = false
    const { release } = backend((...request) => down ? DOWN : routes({ '/confirm': HOLD, '/orders': orders({ open: [PROTECTION] }) })(...request))
    await chart()
    await fill()
    await page.press('live-confirm')
    down = true
    await release(DOWN)
    assert.match(page.text(), REACHED)
    for (const id of ['live-ticket', 'live-orders', 'live-open-orders', 'live-emergency']) assert.ok(page.has(id), id)
    assert.match(page.id('live-chart-error').text, /Backend unavailable.*are old, from/)
    assert.match(page.id('live-orders').text, /Old · as of/)
    down = false
    await page.press('Retry')
    assert.match(page.text(), REACHED)
    assert.equal(page.has('live-chart-error'), false, 'live-chart-error')
  })

  test('the Accounts page keeps the ticket and the controls when the order locks cannot be read again', async () => {
    let down = false
    const row = { id: A, name: 'Alpha', kind: 'broker', provider: 'schwab', status: 'active', mask: '…1111', fingerprint: '1'.repeat(64), account_type: 'margin', account_class: 'taxable', execution: 'locked', cash: null }
    backend((...request) => down ? DOWN : routes({ '/live/accounts': { accounts: [row], providers: [] }, '/brokers/accounts': { providers: [] }, '/valuations': { valuations: [] }, '/confirm': DOWN, '/discard': DOWN,
      '/balances': { state: 'connected', balances: {} }, '/positions': { state: 'connected', positions: [] } })(...request))
    await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
    await page.type('Ticker', 'AAPL')
    await page.press('Open ticket')
    await fill()
    down = true
    await page.press('live-confirm')
    await page.press('Refresh orders')          // what the warning asks for
    assert.match(page.text(), REACHED)
    for (const id of ['live-ticket', 'live-emergency']) assert.ok(page.has(id), id)
    assert.match(page.id('live-execution-old').text, /are old, from/)
  })

  test('orders that the broker did not state again stay on screen, marked as old', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-23T16:01:00Z') })
    let read = true
    backend(routes({ '/orders': () => read ? orders({ open: [PROTECTION], positions: [{ instrument: 'AAPL', quantity: '5', free_to_sell: '5' }] })
      : orders({ read: false, positions_read: false, positions: null, message: 'Rate limited.', as_of: '2026-12-23T16:00:00Z' }) }))
    await chart()
    await page.press('Sell')
    read = false
    await page.press('Refresh orders')
    assert.ok(page.has('live-open-orders'), 'live-open-orders')
    assert.match(page.id('live-orders').text, /the list below is old, from Dec 23, 10:00 AM ET.*Rate limited/)
    assert.ok(page.has('Holding'), 'the sale can still be filled in')
    assert.match(page.id('live-holdings-old').text, /could not be read again/)
  })

  // ---------------------------------------------------------------- M1: the answer of a sent order stays

  for (const [what, confirm, wording] of [['lost', DOWN, REACHED], ['unknown', outcome('unknown'), /Do not send it again/], ['accepted', outcome('accepted'), /Accepted by the broker/]]) {
    test(`a${what[0] === 'l' ? '' : 'n'} ${what} answer stays until New order, which empties the ticket`, async () => {
      backend(routes({ '/confirm': confirm, '/discard': DOWN, '/execution/kill': { killed: true, accounts: [], notes: [], status: KILLED } }))
      await chart()
      await fill()
      await page.press('live-confirm')
      const stays = when => { assert.match(page.text(), wording, when); assert.equal(page.has('live-review'), false, when); assert.equal(page.has('Shares'), false, when) }
      stays('at once')
      await page.press('Pull the kill switch')
      stays('after an emergency action')
      page.close()
      await chart()
      stays('after the ticket was opened again')
      await page.press('New order')
      assert.doesNotMatch(page.id('live-ticket').text, wording)
      assert.deepEqual([page.field('Shares').value, page.field('Limit price').value, page.id('live-review').disabled], ['', '', true])
    })
  }

  test('an order that was not sent can be reviewed again at once', async () => {
    for (const state of ['void', 'rejected']) {
      backend(routes({ '/confirm': outcome(state) }))
      await chart()
      await fill()
      await page.press('live-confirm')
      assert.equal(page.has('New order'), false, state)
      assert.equal(page.id('live-review').disabled, false, state)
      page.close()
    }
  })

  // ---------------------------------------------------------------- M2: the 0DTE reminder is never silent

  test('a 0DTE read that fails says so, also after a good one, and keeps the older alerts', async t => {
    t.mock.timers.enable({ apis: ['setInterval', 'Date'], now: Date.parse('2026-12-23T20:21:00Z') })
    const due = { instrument: 'AAPL261223C00200000', quantity: '1', alert_at: '2026-12-23T20:20:00Z', close_before: '2026-12-23T20:30:00Z' }
    let answer = orders(), list = execution()
    const later = async () => { t.mock.timers.tick(5 * 60_000 + 5000); await settle() }
    backend((method, path) => path === '/api/live/execution' ? list : answer)
    await open('LiveExpiryAlerts', { session: 'RTH' })
    assert.equal(page.text(), '')
    answer = fail(503, 'Schwab sign-in expired.')
    await later()
    assert.match(page.text(), /Could not check Alpha/)
    answer = orders({ expiring_today: [due] })
    await later()
    assert.match(page.text(), /AAPL \$200 Call/)
    assert.doesNotMatch(page.text(), /Could not check/)
    answer = DOWN
    await later()
    assert.match(page.text(), /AAPL.*Could not check Alpha/)
    list = DOWN
    await later()
    assert.match(page.text(), /AAPL.*Could not check your accounts/)
    // 409 is an account without orders here, not a failure.
    list = execution(); answer = fail(409, 'Read-only.')
    page.close()
    await open('LiveExpiryAlerts', { session: 'RTH' })
    assert.equal(page.text(), '')
  })

  test('the reminder speaks up when nothing answers from the start, and not while the market is known to be closed', async () => {
    backend(() => DOWN)
    await open('LiveExpiryAlerts', { session: undefined })
    assert.match(page.text(), /Could not check your accounts/)
    page.close()
    await open('LiveExpiryAlerts', { session: 'closed' })
    assert.equal(page.text(), '')
  })

  // ---------------------------------------------------------------- M4: the kill switch on every page

  test('the bar pulls the kill switch with one press, says it is on, and voids an open review', async () => {
    let killed = false
    const { calls } = backend(routes({ '/execution/kill': () => { killed = true; return { killed: true, accounts: [], notes: ['Protective orders were left in place.'], status: KILLED } }, '/live/execution': () => killed ? KILLED : execution() }))
    await chart()
    await fill()
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    await settle()
    assert.match(bar.id('live-bar').text, /Confirmed orders use real money/)
    await bar.press('live-kill')
    assert.deepEqual(calls.filter(call => call.startsWith('POST') && call.endsWith('/kill')).length, 1)
    assert.match(bar.id('live-kill-on').text, /Kill switch on/)
    assert.doesNotMatch(bar.id('live-bar').text, /real money/)
    assert.match(bar.id('live-kill-answer').text, /No new buy order can be sent/)
    assert.equal(page.has('live-review-panel'), false, 'live-review-panel')          // the backend voided it
    assert.match(page.id('live-emergency').text, /Kill switch on/)
  })

  test('the kill button works while another request waits, and says when its own answer is lost', async () => {
    let kill = DOWN, now = execution()
    backend(routes({ '/confirm': HOLD, '/execution/kill': () => kill, '/live/execution': () => now }))
    await chart()
    await fill()
    await page.press('live-confirm')
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    await settle()
    assert.equal(bar.id('live-kill').disabled, false)
    await bar.press('live-kill')
    assert.match(bar.id('live-kill-answer').text, /may or may not be on\. Pull it again/)
    now = KILLED
    kill = { killed: true, accounts: [], notes: [], status: null }
    await bar.press('live-kill')
    assert.match(bar.id('live-kill-answer').text, /The kill switch is on/)
  })

  test('the bar says nothing about orders before the backend did, and offers no kill to a page that is not open', async () => {
    backend(() => DOWN)
    await open('LiveBar', { ready: true, profile: 'p' })
    assert.equal(page.id('live-bar').text, 'LIVE · real accountsPull the kill switch')
    page.close()
    await open('LiveBar', { ready: false, profile: 'p' })          // signed out: nothing here could be stopped
    assert.equal(page.has('live-kill'), false, 'live-kill')
  })

  test('a kill from another tab reaches an open page', async t => {
    t.mock.timers.enable({ apis: ['setInterval', 'Date'], now: 1_800_000_000_000 })
    let now = execution()
    backend(() => now)
    await open('LiveBar', { ready: true, profile: 'p' })
    now = KILLED
    t.mock.timers.tick(30_000)
    await settle()
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
    now = DOWN
    t.mock.timers.tick(30_000)
    await settle()
    assert.ok(page.has('live-kill-on'), 'a failed read never clears it')
    assert.match(page.text(), /old, from/)
  })

  // ---------------------------------------------------------------- the low findings

  test('L1: another account cannot be opened while an order waits for its answer', async () => {
    const row = (id, name, print) => ({ id, name, kind: 'broker', provider: 'schwab', status: 'active', mask: '…' + print, fingerprint: print.repeat(64), account_type: 'margin', account_class: 'taxable', execution: 'locked', cash: null })
    const busy = []
    const { release } = backend(routes({ '/live/execution': execution({ accounts: [status(), status(B, 'Bravo')] }), '/confirm': HOLD, '/schwab/discover': { connected: true, accounts: [] },
      '/live/accounts': { accounts: [row(A, 'Alpha', '1'), row(B, 'Bravo', '2')], providers: [{ provider: 'schwab', configured: true, connected: true, owned: true, available: true }] },
      '/schwab/status': { configured: true, authorized: true, state: 'ok', auth_url: '/api/schwab/login' }, '/brokers/accounts': { providers: [] }, '/valuations': { valuations: [] },
      '/balances': { state: 'connected', balances: {} }, '/positions': { state: 'connected', positions: [] } }))
    await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH', onOrderBusy: value => busy.push(value) })
    await page.type('Ticker', 'AAPL')
    await page.press('Open ticket')
    await fill()
    await page.press('live-confirm')
    for (const name of ['Choose accounts', 'Change class', 'Bravo']) { assert.equal(page.button(name).disabled, true, name); await page.press(name) }
    assert.deepEqual(busy, [true])
    await release(outcome('unknown'))
    assert.match(page.text(), /Do not send it again/)
    assert.equal(page.button('Bravo').disabled, false)
  })

  const emergency = (view = orders({ open: [PROTECTION] })) => open('LiveEmergency', { account: status(), execution: execution(), view })
  const ASK = fail(409, { message: 'This also cancels protective orders.', confirm_text: 'CANCEL ALL', orders: [PROTECTION] })

  test('L2: the answer of a kill stays when an older request answers, and that request keeps its controls busy', async () => {
    const { release } = backend(routes({ '/cancel-all': body => body.typed ? HOLD : ASK, '/execution/kill': { killed: true, accounts: [], notes: [], status: KILLED } }))
    const bar = await open('LiveBar', { ready: true, profile: 'p' })
    await emergency()
    await page.press('Cancel all orders')
    await page.type('Type “CANCEL ALL”', 'CANCEL ALL')
    await page.press('Cancel 1 orders')
    await page.press('Pull the kill switch')
    assert.match(bar.id('live-kill-answer').text, /The kill switch is on\./)
    assert.equal(page.button('Liquidate').disabled, true)
    await release({ cancelled: [], open: [], read: true, complete: true })
    assert.match(bar.id('live-kill-answer').text, /The kill switch is on\./)
    assert.match(page.text(), /All orders: cancel requested/)
    assert.equal(page.button('Liquidate').disabled, false)
  })

  test('L3: the list of orders to cancel ends with another read of the orders, and by time', async t => {
    const { reactive, h } = await import('vue')
    backend(routes({ '/cancel-all': ASK }))
    const shown = reactive({ view: orders({ open: [PROTECTION] }) })
    page = mount({ setup: () => () => h(parts.LiveEmergency, { account: status(), execution: execution(), view: shown.view }) })
    await page.press('Cancel all orders')
    assert.ok(page.has('live-cancel-all'), 'live-cancel-all')
    shown.view = orders({ open: [PROTECTION, { ...PROTECTION, ref: '2'.repeat(64) }] })
    await settle()
    assert.equal(page.has('live-cancel-all'), false, 'live-cancel-all')
    assert.match(page.id('live-plan-note').text, /read again/)
    page.close()
    t.mock.timers.enable({ apis: ['setInterval', 'Date'], now: 1_800_000_000_000 })
    await emergency()
    await page.press('Cancel all orders')
    await page.type('Type “CANCEL ALL”', 'CANCEL ALL')
    assert.equal(page.button('Cancel 1 orders').disabled, false)
    t.mock.timers.tick(61_000)
    await settle()
    assert.equal(page.button('Cancel 1 orders').disabled, true)
  })

  test('L4, L8: the kill says what it cancels, and Enter presses nothing that sells, cancels all or activates', async () => {
    backend(routes({ '/cancel-all': ASK, '/liquidate/prepare': { batch: INTENT, confirm_text: 'LIQUIDATE', positions: [{ intent: INTENT, instrument: 'AAPL', quantity: 5, value: null }], skipped: [{ instrument: 'MSFT', quantity: null, reason: 'Quantity not stated.' }], cancels: [], locks: [], warnings: [] } }))
    await emergency()
    assert.match(page.text(), /cancel the open buy orders/)
    const sent = name => { const button = page.button(name); assert.equal(button.fire('keydown', { key: 'Enter' }), true, name); assert.equal(button.fire('keydown', { key: ' ' }), false, name) }
    await page.press('Cancel all orders')
    sent('Cancel 1 orders')
    await page.press('Liquidate')
    sent('Sell this position at market')
    // M3: a missing value is unknown, on the row and for the whole sale.
    assert.match(page.id('live-liquidate').text, /AAPL · value not known/)
    assert.ok(page.has('live-total-unknown'), 'live-total-unknown')
    assert.match(page.id('live-liquidate').text, /Not sold: — MSFT\. Quantity not stated\./)
    assert.doesNotMatch(page.id('live-liquidate').text, /\$0/)
    page.close()
    await open('LiveActivation', { account: status(A, 'Alpha', { active: false, limits: { max_order_notional: '1', max_market_notional: '1', max_position_pct: '1', max_open_orders: 1, daily_loss_pct: '1', options_allowed: false } }), execution: execution() })
    sent('Activate for real orders')
  })

  test('L6: a contract to sell shows its bid and ask before the review', async () => {
    const { calls } = backend(routes({ '/orders': orders({ positions: [{ instrument: HELD, quantity: '2', free_to_sell: '2' }] }),
      '&center=200': { contracts: [{ symbol: HELD.replace('C', 'P'), bid: 9, ask: 9.5 }, { symbol: HELD, bid: 4.1, ask: 4.3 }] } }))
    await chart()
    await page.press('Sell')
    assert.match(page.id('live-ticket-quote').text, /Bid \$4\.10 · Ask \$4\.30/)
    assert.ok(calls.includes('GET /api/options?symbol=AAPL&expiry=2027-01-15&count=1&center=200'))
  })

  test('L7: a chosen contract stays in the list when its strike is no longer among the listed ones', async () => {
    backend(() => ({ expiry: '2027-01-15', dates: ['2027-01-15'], contracts: [{ symbol: 'AAPL270115P00300000', kind: 'PUT', strike: 300, bid: 1, ask: 2 }] }))
    await open('LiveContracts', { symbol: 'AAPL', modelValue: 'AAPL270115P00200000' })
    assert.ok(page.field('Contract').options.some(option => option.includes('$200 Put') && option.includes('no current quote')))
  })

  test('L9: leaving the page asks first while an order waits for its answer, and only then', async () => {
    const { release } = backend(routes({ '/confirm': HOLD }))
    await chart()
    await fill()
    assert.equal(asks(), false)
    await page.press('live-confirm')
    assert.equal(asks(), true)
    await release(outcome('accepted'))
    assert.equal(asks(), false)
  })

  test('L10: an expired sign-in offers the sign-in button, whatever the Schwab status said before', async () => {
    backend(routes({ '/schwab/status': { configured: true, authorized: true, state: 'ok', auth_url: '/api/schwab/login' } }))
    const login = { provider: 'schwab', configured: true, connected: true, owned: true, available: true }
    const connect = state => open('LiveConnect', { providers: [login], states: [{ provider: 'schwab', state, message: '', as_of: '2026-12-23T15:00:00Z', accounts: [] }] })
    await connect('connected')
    assert.equal(page.has('schwab-connect-link'), false, 'schwab-connect-link')
    page.close()
    await connect('auth_expired')
    assert.ok(page.has('schwab-connect-link'), 'schwab-connect-link')
  })

  test('L11: an import whose answer is lost makes the page read its list again', async () => {
    const applied = [], preview = { preview_id: 'x', can_apply: true, totals: { added: 1, modified: 0, removed: 0, rejected: 0, unchanged: 0 }, rows: { added: [], modified: [], removed: [], rejected: [], unchanged: [] }, warnings: [], blockers: [] }
    let answer = DOWN
    backend((method, path) => path.endsWith('/preview') ? preview : answer)
    for (const [last, times] of [[DOWN, 1], [fail(409, 'The account changed. Preview the file again.'), 0]]) {
      answer = last
      applied.length = 0
      await open('CsvImport', { base: '/api/x/import', name: 'x', onApplied: result => applied.push(result) })
      page.field('Holdings CSV').fire('change', { target: { files: [{ size: 1, text: async () => 'Symbol' }] } })
      await settle()
      await page.press('Apply import')
      assert.equal(applied.length, times)
      assert.equal(page.has('Apply import'), false, 'Apply import')
      assert.equal(/may have been applied/.test(page.text()), times === 1)
      page.close()
    }
  })

  test('the review shows failed checks and warnings, and puts the passed ones behind Show more', async () => {
    backend(routes({ '/prepare': review({ can_confirm: false, warnings: ['This contract expires today.'], gates: [{ code: 'a', ok: true, message: 'The price fits.' }, { code: 'b', ok: false, message: 'The spread is too wide.' }] }) }))
    await chart()
    await fill()
    assert.equal(page.id('live-gates').text, 'Fail The spread is too wide.')
    assert.match(page.id('live-review-panel').text, /This contract expires today\./)
    assert.equal(page.id('live-gates-passed').folded, true)
    for (const id of ['live-gates', 'live-review-panel']) assert.equal(page.id(id).folded, false, id)
    assert.match(page.id('live-review-panel').text, /Show more · 1 check passed/)
  })

  // ---------------------------------------------------------------- the kill switch on a bad connection

  test('N1: a kill without an answer gives its button back, says what is not known, and its late answer still shows', async t => {
    clock(t)
    let now = execution()
    const { calls, release } = backend(routes({ '/execution/kill': HOLD, '/live/execution': () => now }))
    const bar = await open('LiveBar', { ready: true, profile: 'p' })
    await emergency()
    await bar.press('live-kill')
    await pass(t, KILL_WAIT_MS - 1000)
    assert.deepEqual([bar.id('live-kill').disabled, page.button('Stopping…').disabled, asks()], [true, true, true])
    await pass(t, 1000)
    assert.deepEqual([bar.id('live-kill').disabled, page.button('Pull the kill switch').disabled, asks()], [false, false, false])
    assert.match(bar.id('live-kill-answer').text, /No answer yet\..*may or may not be on\. Pull it again: repeating it is safe\./)
    await bar.press('live-kill')
    assert.equal(calls.filter(call => call.endsWith('/kill')).length, 2)
    now = KILLED
    await release(killedNow(KILLED))          // the first pull, while the second one waits
    assert.match(bar.id('live-kill-answer').text, /The kill switch is on\..*Alpha.*no open orders/)
    assert.ok(bar.has('live-kill-on'), 'live-kill-on')
    await release(DOWN)
    assert.match(bar.id('live-kill-answer').text, /The kill switch is on\..*Alpha/, 'a lost second answer does not hide that the first one worked')
  })

  test('N1: the answer of an older pull neither replaces a newer one nor says that the switch is off', async t => {
    clock(t)
    let now = execution()
    const { release } = backend(routes({ '/live/execution': () => now, '/execution/kill': HOLD }))
    await open('LiveBar', { ready: true, profile: 'p' })
    await page.press('live-kill')
    await pass(t, KILL_WAIT_MS)
    await page.press('live-kill')
    now = KILLED
    await release(killedNow(KILLED), 1)
    await release({ killed: true, accounts: [{ account: A, problem: 'Old answer.' }], notes: [], status: execution() })
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
    assert.doesNotMatch(page.id('live-kill-answer').text, /Old answer/)
  })

  test('N1: a late answer does not undo a release that came after it', async t => {
    clock(t)
    let now = execution()
    const { release } = backend(routes({ '/live/execution': () => now, '/execution/kill': HOLD }))
    await open('LiveBar', { ready: true, profile: 'p' })
    await page.press('live-kill')
    now = KILLED          // the backend cancels account by account before it answers
    await pass(t, KILL_WAIT_MS)
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
    assert.match(page.id('live-kill-answer').text, /No answer yet\.The kill switch is on, but whether the open buy orders were cancelled is not known/)
    now = execution({ accounts: [status(A, 'Alpha', { rearm_needed: true })] })          // released in another tab since
    await release(killedNow(KILLED))
    assert.deepEqual([page.has('live-kill-on'), page.has('live-kill-answer')], [false, false])
  })

  test('N2: a kill whose sign-in ended says that it did nothing, beside the sign-in page, until another profile opens', async () => {
    let lost = 0
    backend(routes({ '/execution/kill': fail(401, 'Sign in.') }))
    const shown = await follow('LiveBar', { ready: true, profile: 'p', onSessionLost: () => { lost += 1; shown.ready = false } })
    await page.press('live-kill')
    assert.deepEqual([lost, page.has('live-kill')], [1, false])
    assert.match(page.id('live-kill-answer').text, /The kill switch was not pulled because your sign-in ended\./)
    shown.ready = true
    await settle()
    assert.ok(page.has('live-kill-answer'), 'live-kill-answer')
    shown.profile = 'q'
    await settle()
    assert.equal(page.has('live-kill-answer'), false, 'live-kill-answer')
  })

  // ---------------------------------------------------------------- the release

  const accountsPage = (accounts, changes) => routes({ '/live/accounts': { accounts, providers: [] }, '/brokers/accounts': { providers: [] }, '/holdings': { holdings: [], total: null }, '/valuations': { valuations: [] },
    '/balances': { state: 'connected', balances: {} }, '/positions': { state: 'connected', positions: [] }, ...changes })
  const MANUAL = { id: B, name: 'By hand', kind: 'manual', provider: null, status: 'active', account_type: 'unknown', cash: null }
  const BROKER = { id: A, name: 'Alpha', kind: 'broker', provider: 'schwab', status: 'active', mask: '…1111', fingerprint: '1'.repeat(64), account_type: 'margin', account_class: 'taxable', execution: 'locked', cash: null }

  test('the comparison follows what the accounts hold, and nothing else', async () => {
    let cash = null
    const account = () => ({ ...MANUAL, cash })
    const { calls } = backend(accountsPage([MANUAL], { '/holdings': () => ({ account: account(), holdings: [], total: null }), '/cash': body => { cash = body.amount; return account() } }))
    await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
    const asked = () => calls.filter(call => call.startsWith('GET /api/live/compare?account=all')).length
    assert.equal(asked(), 1, 'the first read of a holding is no change')
    await page.press('Set cash')
    await page.type('Cash balance', '250')
    await page.press('Save cash')
    assert.equal(asked(), 2)
    await page.press('Refresh')
    assert.equal(asked(), 3)
  })

  test('without an account there is no comparison', async () => {
    const { calls } = backend(accountsPage([]))
    await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
    assert.equal(page.has('compare-panel'), false)
    assert.equal(calls.some(call => call.includes('/compare')), false)
  })

  test('the switch is released on the Accounts page, whatever accounts it has', async () => {
    for (const [accounts, own] of [[[], []], [[MANUAL], []], [[BROKER], [status(A, 'Alpha', { rearm_needed: true })]]]) {
      let now = execution({ kill: ON, accounts: own })
      const { calls } = backend(accountsPage(accounts, { '/live/execution': () => now, '/live/execution/rearm': () => now = execution({ accounts: own }) }))
      const bar = await open('LiveBar', { ready: true, profile: 'p' })
      await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
      const button = () => page.button('Release the kill switch')
      assert.equal(button().disabled, true)
      await page.type('Type “RE-ARM”', 're-arm')
      assert.equal(button().fire('keydown', { key: 'Enter' }), true)          // Enter presses nothing
      await page.press('Release the kill switch')
      assert.equal(calls.filter(call => call === 'POST /api/live/execution/rearm').length, 1)
      assert.deepEqual([bar.has('live-kill-on'), page.has('live-release')], [false, false])
      assert.match(page.id('live-released').text, own.length ? /is released\. Cannot buy until re-armed: Alpha\./ : /is released\. An account can buy once it is activated and re-armed\./)
      page.close()
      bar.close()
    }
  })

  test('a switch that a setting holds cannot be released there, and the emergency controls only name the place', async () => {
    backend(accountsPage([], { '/live/execution': execution({ kill: { ...ON, by_setting: ['BULLWARD_LIVE_KILL_SWITCH'] } }) }))
    await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
    assert.match(page.id('live-release').text, /BULLWARD_LIVE_KILL_SWITCH is set in the backend/)
    assert.deepEqual([page.has('Type “RE-ARM”'), page.has('Release the kill switch')], [false, false])
    await open('LiveEmergency', { account: status(A, 'Alpha', { rearm_needed: true }), execution: KILLED, view: orders() })
    assert.match(page.text(), /Release it at the top of the Accounts page/)
    assert.deepEqual([page.has('Release'), page.has('Type “RE-ARM”')], [false, false])
  })

  test('a release without an answer, or with a refusal, says so and reads the status again', async () => {
    for (const [answer, wording] of [[DOWN, /No answer arrived\. If the switch still shows as on, release it again/], [fail(409, 'X is set. Remove it first.'), /X is set\. Remove it first/]]) {
      const { calls } = backend(accountsPage([], { '/live/execution': KILLED, '/live/execution/rearm': answer }))
      await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
      const reads = () => calls.filter(call => call === 'GET /api/live/execution').length, before = reads()
      await page.type('Type “RE-ARM”', 'RE-ARM')
      await page.press('Release the kill switch')
      assert.match(page.id('live-release').text, wording)
      assert.equal(reads(), before + 1)
      page.close()
    }
  })

  // ---------------------------------------------------------------- one order of the states

  test('N3: an account never reads "Orders on" while the kill switch is on', async () => {
    backend(accountsPage([]))
    for (const [kill, label] of [[{ ...ON, by_setting: ['BULLWARD_LIVE_KILL_SWITCH'] }, 'Kill switch on'], [execution().kill, 'Orders on']]) {
      await open('LiveBrokerAccount', { account: BROKER, execution: execution({ kill }), session: 'RTH' })
      assert.equal(page.id('live-access').text, label)
      page.close()
    }
  })

  test('N4: the answer of a release does not hide a newer kill', async () => {
    let now = KILLED
    const { release } = backend(accountsPage([], { '/live/execution': () => now, '/live/execution/rearm': HOLD }))
    const bar = await open('LiveBar', { ready: true, profile: 'p' })
    await open('LiveAccounts', { profile: { id: 'p' }, session: 'RTH' })
    await page.type('Type “RE-ARM”', 'RE-ARM')
    await page.press('Release the kill switch')
    assert.equal(asks(), true)
    await release(execution())          // released, and pulled again in another tab before this answer arrived
    assert.ok(bar.has('live-kill-on'), 'live-kill-on')
    assert.doesNotMatch(page.text(), /is released/)
    assert.equal(asks(), false)
  })

  test('N4: a re-arm that a kill overtook does not say that the account can buy again', async () => {
    const before = execution({ accounts: [status(A, 'Alpha', { rearm_needed: true })] })
    let now = before
    const { release } = backend(routes({ '/live/execution': () => now, [A + '/execution/rearm']: HOLD, '/execution/kill': () => { now = KILLED; return killedNow(KILLED) } }))
    await chart()
    await page.type('Type “RE-ARM”', 'RE-ARM')
    await page.press('Re-arm')
    await page.press('Pull the kill switch')
    await release(status())
    assert.doesNotMatch(page.text(), /can buy again/)
    assert.match(page.id('live-rearm').text, /Release the kill switch first/)
    page.close()
    // Without a kill in between it does say so, once the status confirms it.
    now = before
    await chart()
    await page.type('Type “RE-ARM”', 'RE-ARM')
    await page.press('Re-arm')
    now = execution()
    await release(status())
    assert.match(page.id('live-rearmed').text, /Alpha is re-armed\. It can buy again/)
    now = KILLED
    await page.press('Refresh orders')
    assert.doesNotMatch(page.text(), /can buy again/)
  })

  test('a re-armed account that is switched off or disconnected is no longer said to buy', async () => {
    for (const next of [{ active: false, rearm_needed: true, activated_at: null }, { orders_available: false }]) {
      let now = execution({ accounts: [status(A, 'Alpha', { rearm_needed: true })] })
      backend(routes({ '/live/execution': () => now, [A + '/execution/rearm']: () => { now = execution(); return status() } }))
      await chart()
      await page.type('Type “RE-ARM”', 'RE-ARM')
      await page.press('Re-arm')
      assert.match(page.id('live-rearmed').text, /It can buy again/)
      now = execution({ accounts: [status(A, 'Alpha', next)] })
      await live.readLiveStatus()
      await settle()
      assert.doesNotMatch(page.text(), /can buy again/, Object.keys(next)[0])
      page.close()
    }
  })

  test('orders that a kill did not cancel stay on screen after a release', async t => {
    clock(t)
    const rest = { cancelled: [], open: [], read: true, complete: true, as_of: '2026-12-23T15:00:00Z' }
    const left = { ...PROTECTION, side: 'BUY', role: 'entry', protective: false, ended: false, request: 'refused', filled: '0', message: '' }
    for (const [item, words] of [[{ problem: 'The open orders could not be cancelled. Cancel them at Schwab.' }, /Alpha: The open orders could not be cancelled/],
      [{ ...rest, cancelled: [left] }, /not cancelled/], [{ ...rest, read: false }, /what is still open is not known/], [{ ...rest, complete: false }, /holds more orders than were read/],
      ...['unclear', 'entry'].map(role => [{ ...rest, open: [{ ...PROTECTION, role, protective: false }] }, /Still open at the broker/])]) {
      let now = execution()
      const { release } = backend(routes({ '/live/execution': () => now, '/execution/kill': HOLD }))
      await open('LiveBar', { ready: true, profile: 'p' })
      await page.press('live-kill')
      await pass(t, KILL_WAIT_MS)
      now = execution({ accounts: [status(A, 'Alpha', { rearm_needed: true })] })          // released before the answer arrived
      await release({ killed: true, accounts: [{ account: A, ...item }], notes: [], status: KILLED })
      assert.equal(page.has('live-kill-on'), false)
      assert.match(page.id('live-kill-answer').text, words)
      assert.doesNotMatch(page.id('live-kill-answer').text, /The kill switch is on/)
      await page.press('Close')
      assert.equal(page.has('live-kill-answer'), false)
      page.close()
    }
  })

  test('N7: the bar no longer says that the switch is on after a release', async t => {
    clock(t)
    let now = execution()
    backend(routes({ '/live/execution': () => now, '/execution/kill': () => { now = KILLED; return killedNow(KILLED) } }))
    await open('LiveBar', { ready: true, profile: 'p' })
    await page.press('live-kill')
    assert.ok(page.has('live-kill-answer'), 'live-kill-answer')
    now = execution()
    await pass(t, 35_000)
    assert.deepEqual([page.has('live-kill-on'), page.has('live-kill-answer')], [false, false])
  })

  test('N9: a late kill answer shows nothing of its profile on the page of another one', async () => {
    let now = execution()
    const { release } = backend(routes({ '/live/execution': () => now, '/execution/kill': HOLD }))
    const shown = await follow('LiveBar', { ready: true, profile: 'p' })
    await page.press('live-kill')
    now = execution({ accounts: [status(B, 'Bravo')] })
    shown.profile = 'q'
    await settle()
    assert.equal(page.id('live-kill').disabled, false)
    now = execution({ kill: ON, accounts: [status(B, 'Bravo', { rearm_needed: true })] })
    await release(killedNow(KILLED))
    assert.deepEqual(live.liveStatus.view.accounts.map(item => item.name), ['Bravo'])
    assert.equal(page.has('live-kill-answer'), false, 'live-kill-answer')
    assert.ok(page.has('live-kill-on'), 'the switch is one for all, so the status is read again')
  })

  test('N5: a ticket that is opened again while its order is being sent shows that, and takes over the answer', async () => {
    let now = execution()
    const { release, calls } = backend(routes({ '/live/execution': () => now, '/confirm': HOLD }))
    await chart()
    await fill()
    await page.press('live-confirm')
    now = execution({ accounts: [status(A, 'Alpha', { orders_available: false })] })
    await live.readLiveStatus()
    await settle()
    assert.deepEqual([page.has('live-ticket'), asks()], [false, true])
    now = execution()
    await live.readLiveStatus()
    await settle()
    assert.match(page.id('live-review-panel').text, /BUY 5 AAPL.*This order is being sent\..*Waiting for the answer/)
    assert.deepEqual([page.id('live-review').disabled, page.id('live-confirm').disabled, asks()], [true, true, true])
    await release(outcome('unknown'))
    assert.match(page.text(), /Do not send it again/)
    assert.deepEqual([page.has('Shares'), asks(), calls.filter(call => call.endsWith('/confirm')).length], [false, false, 1])
  })

  // ---------------------------------------------------------------- N8: the 0DTE reminder

  test('N8: the reminder speaks up when the market session is unknown, unless there is no account to check', async () => {
    backend(routes())
    const shown = await follow('LiveExpiryAlerts', { session: undefined })
    assert.match(page.text(), /Could not check your accounts/)
    shown.session = 'RTH'
    await settle()
    assert.equal(page.text(), '')
    page.close()
    backend(routes({ '/live/execution': execution({ accounts: [] }) }))
    await open('LiveExpiryAlerts', { session: undefined })
    assert.equal(page.text(), '')
  })

  test('N8: the reminder speaks up when a read never answers, until it does', async t => {
    clock(t)
    for (const [path, name, answer] of [['/live/execution', 'your accounts', execution()], ['/orders', 'Alpha', orders()]]) {
      const { release } = backend(routes({ [path]: HOLD }))
      await open('LiveExpiryAlerts', { session: 'RTH' })
      await pass(t, 25_000)
      assert.equal(page.text(), '')
      await pass(t, 10_000)
      assert.ok(page.text().startsWith('Could not check ' + name), name)
      await release(answer)
      assert.equal(page.text(), '')
      page.close()
    }
  })

  // ---------------------------------------------------------------- live automation still manages a position

  const HAND_OVER = fail(409, { message: 'Live automation still manages SPY in this account.', confirm_text: 'HAND OVER SPY', hand_over: { lot: 'll_1', instrument: 'SPY', quantity: 8 } })
  /** Presses `button`, takes the position over with the typed words, and returns the bodies that were sent. */
  async function takeOver(button) {
    await page.press(button)
    assert.match(page.id('live-hand-over').text, /still manages SPY.*Nothing is sold by this/)
    const again = page.button('Take it over')
    assert.equal(again.disabled, true)
    await page.type('Type “HAND OVER SPY”', 'hand over spy')
    assert.equal(again.fire('keydown', { key: 'Enter' }), true, 'Enter does not press it')
    await page.press('Take it over')
    assert.equal(page.has('live-hand-over'), false)
  }
  const until = (sent, done) => body => { sent.push(body); return body.hand_over ? done : HAND_OVER }

  test('limits, switching off, a ticket and a disconnect ask for the words and repeat the same request', async () => {
    const LIMITS = { max_order_notional: '1000', max_market_notional: '1000', max_position_pct: '10', max_open_orders: 5, daily_loss_pct: '2', options_allowed: false }, account = status(A, 'Alpha', { limits: LIMITS })
    for (const [end, button] of [['/execution/limits', 'Save limits'], ['/execution/deactivate', 'Switch this account off']]) {
      const sent = []
      backend(routes({ [end]: until(sent, account) }))
      await open('LiveActivation', { account, execution: execution({ accounts: [account] }) })
      if (button === 'Save limits') await page.type('Daily loss limit', '1.5')
      await takeOver(button)
      assert.deepEqual(sent, [sent[0], { ...sent[0], hand_over: 'hand over spy' }])
      page.close()
    }
    const tickets = []
    backend(routes({ '/prepare': until(tickets, review()) }))
    await chart()
    await page.type('Shares', '5')
    await page.type('Limit price', '190.00')
    await takeOver('Review buy')
    assert.deepEqual(tickets.at(-1), { ...tickets.at(-2), hand_over: 'hand over spy' })
    assert.ok(page.has('live-confirm'), 'live-confirm')
    page.close()
    const sent = []
    backend(routes({ '/disconnect': until(sent, { accounts: [], providers: [] }) }))
    await open('LiveConnect', { providers: [{ provider: 'webull', configured: true, connected: true, owned: true, available: true }], states: [] })
    await page.press('Disconnect')
    await takeOver('Disconnect Webull')
    assert.deepEqual(sent, [{}, { hand_over: 'hand over spy' }])
  })

  test('Webull: a press asks for access, the approval on the phone goes on to Connect, and a refused login can be signed in again', async t => {
    clock(t)
    const none = { state: 'none', message: '', seconds_left: null, signed_in: false }, waiting = { ...none, state: 'waiting', seconds_left: 200 }
    let check = none, connect = { provider: 'webull', state: 'connected', connected: true, accounts: [] }
    const { calls } = backend((method, path) => path.endsWith('/check') ? check : path.endsWith('/sign-in') ? check = waiting : path.endsWith('/connect') ? connect : {})
    const count = end => calls.filter(call => call.endsWith(end)).length
    const show = () => open('LiveConnect', { providers: [{ provider: 'webull', configured: true, connected: false, owned: false, available: true }], states: [] })
    await show()
    assert.ok(!page.button('Connect Webull'), 'only the next step is offered')
    await pass(t, 60_000)
    assert.deepEqual([count('/sign-in'), count('/check')], [0, 1], 'an open page asks nothing by itself')
    await page.press('Sign in to Webull')
    assert.match(page.text(), /Approve the request in the Webull app on your phone, about 4 minutes left/)
    check = DOWN
    await pass(t, 5000)
    check = waiting
    await pass(t, 5000)
    assert.equal(count('/connect'), 0)
    check = { ...none, state: 'approved', signed_in: true }
    connect = { provider: 'webull', state: 'auth_expired', message: 'Webull rejected the live app key.', connected: false, accounts: [] }
    await pass(t, 5000)
    assert.deepEqual([count('/sign-in'), count('/connect')], [1, 1])
    assert.match(page.text(), /Webull rejected the live app key/)
    assert.ok(!page.button('Sign in to Webull').disabled && !page.button('Connect Webull').disabled)
    await pass(t, 60_000)
    assert.deepEqual([count('/sign-in'), count('/connect')], [1, 1], 'nothing is repeated without a press')
    page.close()
    check = waiting
    await show()
    assert.match(page.text(), /Approve the request/, 'a reload keeps a sign-in that is open')
    check = { ...none, state: 'ended', message: 'The request was not approved in time.' }
    await pass(t, 5000)
    assert.match(page.text(), /not approved in time/)
    assert.ok(page.button('Sign in to Webull'))
    page.close()
    // The first look fails for another reason: it is said, and looked at again.
    check = fail(500, 'Broken.')
    await show()
    assert.match(page.text(), /Broken/)
    check = none
    await pass(t, 5000)
    assert.ok(page.button('Sign in to Webull') && !/Broken/.test(page.text()), 'an error that is over is gone')
  })

  test('M7: whoever takes the position over hears it, also when the rest of the request failed or no answer came', async () => {
    const LIMITS = { max_order_notional: '1000', max_market_notional: '1000', max_position_pct: '10', max_open_orders: 5, daily_loss_pct: '2', options_allowed: false }, account = status(A, 'Alpha', { limits: LIMITS })
    const handed_over = { symbol: 'SPY' }, YOURS = /SPY is yours now\. Nothing was sold/, UNSURE = /The position may be yours now/
    const failed = fail(409, { message: 'A check failed.', handed_over })
    for (const [done, ticketDone, says] of [[{ ...account, handed_over }, { ...review(), handed_over }, YOURS], [failed, failed, YOURS], [DOWN, DOWN, UNSURE]]) {
      const { calls } = backend(routes({ '/execution/deactivate': until([], done), '/prepare': until([], ticketDone), '/disconnect': until([], done.failed || done === DOWN ? done : { accounts: [], providers: [], handed_over }) }))
      await open('LiveActivation', { account, execution: execution({ accounts: [account] }) })
      await takeOver('Switch this account off')
      assert.match(page.id('live-taken-over').text, says)
      if (done === DOWN) assert.ok(calls.includes('GET /api/live/execution'), 'the state is read again')
      page.close()
      await chart()
      await page.type('Shares', '5')
      await page.type('Limit price', '190.00')
      await takeOver('Review buy')
      assert.match(page.id('live-taken-over').text, says)
      page.close()
      let reads = 0
      await open('LiveConnect', { providers: [{ provider: 'webull', configured: true, connected: true, owned: true, available: true }], states: [], onReload: () => { reads += 1 } })
      await page.press('Disconnect')
      await takeOver('Disconnect Webull')
      assert.match(page.text(), says)
      if (done === DOWN) assert.equal(reads, 1)
      page.close()
    }
  })

  test('M2, M6: the hand-over, Cancel all and Liquidate say what they end', async () => {
    backend(routes({ '/liquidate/prepare': { batch: 'b', positions: [{ intent: INTENT, quantity: 8, instrument: 'SPY', value: '4800' }], total: '4800', skipped: [], cancels: [], warnings: [], locks: [], confirm_text: 'LIQUIDATE' }, '/prepare': HAND_OVER }))
    await emergency()
    assert.match(page.text(), /Cancel all orders ?Also cancels the orders that protect your positions, and ends automation’s management of its position here/)
    await page.press('Liquidate')
    assert.match(page.id('live-liquidate').text, /Confirming also ends automation’s management of its position here/)
    page.close()
    await chart()
    await fill()
    assert.match(page.id('live-hand-over').text, /If no stop rests at Schwab, the shares are then unprotected/)
  })

  test('M5: the bar names what live automation needs, in one line with a link', async () => {
    const alert = text => ({ account: A, name: 'Alpha', text, action: null })
    for (const [alerts, says] of [[[], null], [[alert('SPY has no stop.')], 'Live automation: 1 alert · Alpha: SPY has no stop.'], [[alert('SPY has no stop.'), alert('b'), alert('c')], 'Live automation: 3 alerts · Alpha: SPY has no stop.'],
      [[{ account: null, name: 'Live Automation', text: 'Not read.', action: null }], 'Live automation: 1 alert · Not read.']]) {
      backend(routes({ '/live/execution': execution({ automation: { alerts } }) }))
      await open('LiveBar', { ready: true, profile: 'p' })
      assert.equal(page.id('live-bar-automation')?.text ?? null, says)
      page.close()
    }
  })

  test('r3 L1: the alerts of live automation stay in the bar after a kill, whose answer has none, and go with a read that has none', async t => {
    clock(t)
    const alerts = [{ account: A, name: 'Alpha', text: 'SPY has no stop.', action: null }]
    let answer = execution({ automation: { alerts } })
    backend(routes({ '/live/execution': () => answer, '/execution/kill': killedNow(KILLED) }))
    await open('LiveBar', { ready: true, profile: 'p' })
    await page.press('live-kill')
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
    assert.match(page.id('live-bar-automation')?.text ?? '', /SPY has no stop/)
    answer = { ...KILLED, automation: { alerts: [] } }
    await pass(t, 30_000)
    assert.equal(page.has('live-bar-automation'), false)
  })

  const MADE = [{ lot: 'll_1', account: A, name: 'Alpha', symbol: 'SPY', quantity: 8, automation: true, bought_at: '2026-12-23T15:30:00Z', text: 'A stop for 8 shares rests at Schwab at $590.10.' },
    { lot: 'll_2', account: A, name: 'Alpha', symbol: 'QQQ', quantity: 3, automation: false, bought_at: '2026-12-22T15:30:00Z', text: 'It is yours, and automation has no order for it.' }]
  const LOST = { ...MADE[0], automation: false, lost: true }

  test('a kill names every position that automation made, and keeps the last list when its own answer has none', async t => {
    clock(t)
    const automation = { alerts: [], positions: MADE }
    let answer = execution({ automation })
    backend(routes({ '/live/execution': () => answer, '/execution/kill': killedNow({ ...KILLED, automation }) }))
    await open('LiveBar', { ready: true, profile: 'p' })
    assert.equal(page.has('live-made'), false, 'nothing to say before a kill')
    await page.press('live-kill')
    const text = page.id('live-made').text
    assert.match(text, /8 SPY.*Alpha.*Automation stopped.*A stop for 8 shares rests at Schwab at \$590\.10\. Automation does not sell it while the switch is on, also not before the close\./)
    assert.match(text, /3 QQQ.*Yours now.*It is yours, and automation has no order for it\.$/)
    page.close()
    live.resetLiveStatus({})
    answer = execution({ automation })
    backend(routes({ '/live/execution': () => answer, '/execution/kill': () => { answer = DOWN; return killedNow(null) } }))
    await open('LiveBar', { ready: true, profile: 'p' })
    await page.press('live-kill')
    assert.match(page.id('live-made').text, /8 SPY/)
  })

  test('positions that cannot be read are never shown as none, and an older backend says nothing', async () => {
    for (const [positions, says] of [[[LOST], /8 SPY.*Automation lost track.*at \$590\.10\.$/], [null, /could not be read\. Look at your positions at the broker/], [[], /made by automation ?None\./], [undefined, null]]) {
      backend(routes({ '/live/execution': execution({ kill: ON, automation: { alerts: [], positions } }), '/execution/kill': killedNow({ ...KILLED, automation: { alerts: [], positions } }) }))
      await open('LiveBar', { ready: true, profile: 'p' })
      await page.press('live-kill')
      if (says) assert.match(page.id('live-made').text, says)
      else assert.equal(page.has('live-made'), false)
      page.close()
      live.resetLiveStatus({})
    }
  })

  test('the release says that automation sells again, only when it still has a position', async () => {
    for (const [positions, again] of [[MADE, true], [MADE.slice(1), false], [[], false]]) {
      await open('LiveExecution', { view: { ...KILLED, automation: { alerts: [], positions } }, at: 1 })
      assert.equal(/sells the positions it still looks after by its rules again, at once and without a re-arm/.test(page.id('live-release').text), again)
      assert.ok(page.has('live-made'))
      page.close()
    }
    await open('LiveExecution', { view: execution({ automation: { alerts: [], positions: MADE } }), at: 1 })
    assert.equal(page.has('live-made'), false)
  })

  test('the list of positions marks what automation made in this account, and only that', async () => {
    const row = { id: A, name: 'Alpha', kind: 'broker', provider: 'schwab', status: 'active', mask: '…1111', fingerprint: '1'.repeat(64), account_type: 'margin', account_class: 'taxable' }
    const hold = symbol => ({ symbol, legs: [], long_quantity: '10', short_quantity: null, average_price: '1', market_value: '10', day_pnl: null, open_pnl: null })
    const positions = { state: 'connected', complete: true, as_of: '2026-12-23T15:00:00Z', positions: ['SPY', 'QQQ', 'AAPL', 'MSFT'].map(hold) }
    const other = [...MADE, { ...MADE[0], lot: 'll_3', account: B, symbol: 'AAPL' }, { ...MADE[0], lot: 'll_4', symbol: 'MSFT', quantity: 0 }]
    for (const [kill, chips] of [[{}, ['Automation · 8', 'Bought by automation · 3']], [{ kill: ON }, ['Automation stopped · 8', 'Bought by automation · 3']]]) {
      backend(routes({ '/valuations': { valuations: [] }, '/balances': { state: 'connected', balances: {} }, '/positions': positions }))
      await open('LiveBrokerAccount', { account: row, execution: execution({ ...kill, automation: { alerts: [], positions: other } }) })
      const text = page.id('live-positions').text
      for (const chip of chips) assert.ok(text.includes(chip), chip)
      assert.equal(text.match(/utomation/g).length, 2, text)
      page.close()
    }
    backend(routes({ '/valuations': { valuations: [] }, '/balances': { state: 'connected', balances: {} }, '/positions': positions }))
    await open('LiveBrokerAccount', { account: row, execution: execution({ automation: { alerts: [], positions: null } }) })
    assert.match(page.text(), /Which of these positions automation made could not be read/)
  })

  test('r3 L6: a class change asks for the words of the position, repeats itself with them, and says whose it is now', async () => {
    const row = { id: A, name: 'Alpha', kind: 'broker', provider: 'schwab', status: 'active', mask: '…1111', fingerprint: '1'.repeat(64), account_type: 'margin', account_class: 'taxable' }
    for (const [done, says, changes] of [[{ ...row, account_class: 'retirement', handed_over: { symbol: 'SPY and QQQ' } }, /SPY and QQQ are yours now\. Nothing was sold/, 1], [DOWN, /The position may be yours now/, 0]]) {
      const sent = [], changed = []
      const { calls } = backend(routes({ '/class': until(sent, done), '/valuations': { valuations: [] }, '/balances': { state: 'connected', balances: {} }, '/positions': { state: 'connected', positions: [] } }))
      await open('LiveBrokerAccount', { account: row, execution: execution(), onClassChanged: result => changed.push(result) })
      await page.press('Change class')
      await takeOver('Mark as retirement')
      assert.deepEqual(sent, [{ account_class: 'retirement' }, { account_class: 'retirement', hand_over: 'hand over spy' }])
      assert.match(page.id('live-taken-over').text, says)
      assert.equal(changed.length, changes)
      if (done === DOWN) assert.ok(calls.includes('GET /api/live/execution'), 'the state is read again')
      page.close()
    }
  })

  test('another change of the ticket ends the question about the position', async () => {
    backend(routes({ '/prepare': HAND_OVER }))
    await chart()
    await fill()
    assert.ok(page.has('live-hand-over'), 'live-hand-over')
    await page.type('Shares', '6')
    assert.equal(page.has('live-hand-over'), false)
  })

  // ---------------------------------------------------------------- what nothing tested

  test('a status that a kill returned drops an older read on its way', async t => {
    clock(t)
    let answer = execution()
    const { release } = backend(routes({ '/live/execution': () => answer, '/execution/kill': killedNow(KILLED) }))
    await open('LiveBar', { ready: true, profile: 'p' })
    answer = HOLD
    await pass(t, 30_000)
    await page.press('live-kill')
    await release(execution())          // "released", as it was before the kill
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
  })

  test('a kill that returns no status counts as on, also when the status cannot be read', async () => {
    let answer = execution()
    backend(routes({ '/live/execution': () => answer, '/execution/kill': killedNow(null) }))
    await open('LiveBar', { ready: true, profile: 'p' })
    answer = DOWN
    await page.press('live-kill')
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
    assert.match(page.id('live-kill-answer').text, /The kill switch is on\..*Alpha/)
  })

  test('another profile starts without the status of the one before', async () => {
    let answer = KILLED
    backend(routes({ '/live/execution': () => answer }))
    const shown = await follow('LiveBar', { ready: true, profile: 'p' })
    assert.ok(page.has('live-kill-on'), 'live-kill-on')
    answer = HOLD
    shown.profile = 'q'
    await settle()
    assert.equal(page.id('live-bar').text, 'LIVE · real accountsPull the kill switch')
    assert.equal(live.liveStatus.view === null, true)
  })

  test('leaving the page asks first while an emergency request waits, and only then', async () => {
    const { release } = backend(routes({ '/cancel-entries': HOLD }))
    await emergency()
    await page.press('Cancel entry orders')
    assert.equal(asks(), true)
    await release({ cancelled: [], open: [], read: true, complete: true })
    assert.equal(asks(), false)
  })

  test('a status read that never answers marks the status as old', async t => {
    clock(t)
    let answer = execution()
    backend(routes({ '/live/execution': () => answer }))
    await open('LiveBar', { ready: true, profile: 'p' })
    answer = HOLD
    await pass(t, 30_000)
    assert.doesNotMatch(page.text(), /old, from/)
    await pass(t, 30_000)
    assert.match(page.text(), /Confirmed orders use real money · old, from/)
  })

  // ---------------------------------------------------------------- Prompt 94: two kill modes, and changing an open order

  const NEW_RISK = execution({ kill: { ...ON, mode: 'kill_new_risk' } }), HALT = execution({ kill: { ...ON, mode: 'halt_all' } })

  test('stop new risk and halt all send their own mode, and only halt all can follow the other', async () => {
    let now = execution()
    const sent = []
    backend(routes({ '/execution/kill': body => { sent.push(body); now = body.mode === 'halt_all' ? HALT : NEW_RISK; return { killed: true, accounts: [], notes: [], status: now } }, '/live/execution': () => now }))
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    const shown = await follow('LiveEmergency', { account: status(), execution: execution(), view: orders() })
    await page.press('Stop new risk')
    assert.match(bar.id('live-kill-on').text, /Kill switch on · .*stop new risk/)
    assert.match(bar.id('live-bar').text, /Automated exits still run/)
    assert.match(bar.id('live-kill-answer').text, /automated exits still run/)
    shown.execution = NEW_RISK
    await settle()
    assert.equal(page.button('Stop new risk again').disabled, false)
    await bar.press('live-kill')          // the bar always halts all
    shown.execution = HALT
    await settle()
    assert.equal(page.button('Stop new risk').disabled, true)
    assert.match(page.id('live-kill-new-risk').text, /cannot be weakened/)
    assert.match(bar.id('live-kill-on').text, /halt all/)
    assert.deepEqual(sent, [{ mode: 'kill_new_risk' }, { mode: 'halt_all' }])
  })

  const WORKING = { ref: '2'.repeat(64), side: 'SELL', symbol: 'AAPL', quantity: '5', remaining: '5', filled: '0', order_type: 'STOP', stop_price: '180', duration: 'DAY', role: 'exit', protective: true }
  const changeable = () => open('LiveOrders', { account: { ...status(), provider: 'schwab' }, execution: execution(), view: orders({ open: [WORKING] }) })
  const changeReview = changes => review({ order: { instrument: 'AAPL', quantity: 5, order_type: 'stop', stop_price: '181', limit_price: null, time_in_force: 'gtc' }, ...changes })

  test('a change is reviewed first, and Confirm change sends the consent of that review', async () => {
    const sent = []
    backend(routes({ '/modify/prepare': body => { sent.push(body); return changeReview({ confirm_text: 'REPLACE', warnings: ['The stop is away for a moment.'] }) },
      '/confirm': body => { sent.push(body); return outcome('accepted') } }))
    await changeable()
    await page.press('live-modify')
    await page.type('Stop price', '181')
    await page.type('Time in force', 'gtc')
    assert.equal(page.has('live-modify-confirm'), false)
    await page.press('live-modify-review')
    assert.match(page.id('live-modify-panel').text, /SELL 5 AAPL.*good till cancelled.*The stop is away for a moment\./)
    assert.equal(page.id('live-modify-confirm').disabled, true)
    assert.equal(page.id('live-modify-confirm').fire('keydown', { key: 'Enter' }), true)
    await page.type('Type “REPLACE”', 'REPLACE')
    assert.equal(page.field('Type “REPLACE”').fire('keydown', { key: 'Enter' }), true)
    await page.press('live-modify-confirm')
    assert.deepEqual(sent, [{ quantity: 5, order_type: 'stop', time_in_force: 'gtc', stop_price: '181' }, { consent: 'd'.repeat(64), typed: 'REPLACE' }])
    assert.match(page.text(), /Accepted by the broker/)
    assert.equal(page.has('live-modify-form'), false)
  })

  test('another change of the fields ends the review, and a lost confirmation is never sent twice', async () => {
    const { calls } = backend(routes({ '/modify/prepare': changeReview(), '/confirm': DOWN, '/discard': DOWN }))
    await changeable()
    await page.press('live-modify')
    await page.press('live-modify-review')
    await page.type('Stop price', '182')
    assert.equal(page.has('live-modify-panel'), false)
    assert.ok(calls.includes(`POST /api/live/orders/${INTENT}/discard`))
    await page.press('live-modify-review')
    await page.press('live-modify-confirm')
    assert.match(page.text(), REACHED)
    assert.equal(calls.filter(call => call.endsWith('/confirm')).length, 1)
    assert.equal(page.has('live-modify-form'), false)
  })

  test('paper open orders can be changed and cancelled', async () => {
    const got = [], on = name => ({ done, ...value }) => { got.push([name, value]); done?.(true) }
    const ticket = { ref: 'r1', code: 'SPY', side: 'BUY', qty: '2', status: 'working', submitted: '2026-12-23T15:00:00Z', automated: false }
    const order = { id: 7, manual: true, status: 'pending', symbol: 'SPY', side: 'buy', action: 'buy', quantity: 5, order_type: 'limit', trigger_price: '190', hours: 'regular', submitted_at: '2026-12-23T15:00:00Z' }
    await open('TradingBlotter', { live: true, book: 'b', defaultTab: 'open', orders: [order], tickets: [ticket, { ...ticket, ref: 'r2', automated: true }],
      onModifyOrder: on('modify'), onCancelRemoteOrder: on('cancel'), onModifyRemoteOrder: on('remote') })
    await page.press('paper-modify')
    await page.type('Trigger price', '191')
    await page.press('Change order')
    await page.press('webull-modify')
    await page.type('Quantity', '3')
    await page.press('Change order')
    await page.press('webull-cancel')
    assert.deepEqual(got, [['modify', { id: 7, body: { book: 'b', trigger_price: '191' } }],
      ['remote', { ref: 'r1', body: { book: 'b', quantity: 3 } }], ['cancel', { ref: 'r1', automated: false }]])
  })

  const AUTOMATED = { ref: 'r2', code: 'SPY', side: 'SELL', qty: '2', status: 'working', submitted: '2026-12-23T15:00:00Z', automated: true }
  const HAND_PLACED = { ...AUTOMATED, ref: 'r1', side: 'BUY', automated: false, order_type: 'LIMIT', limit_price: '10' }

  test('an automated Webull order is cancelled only by the button of its confirmation', async () => {
    const sent = []
    await open('TradingBlotter', { live: true, book: 'b', defaultTab: 'open', tickets: [AUTOMATED], onCancelRemoteOrder: value => sent.push(value) })
    for (let press = 0; press < 4; press++) await page.press('webull-cancel')
    assert.deepEqual(sent, [])
    assert.equal(page.has('webull-cancel-confirm'), false)
    await page.press('webull-cancel')
    await page.press('webull-cancel-automated')
    assert.deepEqual(sent, [{ ref: 'r2', automated: true }])
  })

  test('a paper change keeps its form until it is accepted, and expires when the order changes under it', async () => {
    const sent = []
    const shown = await follow('TradingBlotter', { live: true, book: 'b', defaultTab: 'open', tickets: [HAND_PLACED], onModifyRemoteOrder: value => sent.push(value) })
    await page.press('webull-modify')
    await page.type('Limit price', '11')
    await page.press('Change order')
    sent[0].done(false, 'Webull refused it.')
    await settle()
    assert.match(page.id('webull-modify-form').text, /Webull refused it\./)
    assert.equal(page.field('Limit price').value, '11')
    shown.tickets = [{ ...HAND_PLACED, qty: '7' }]
    await settle()
    assert.ok(page.has('modify-expired'), 'modify-expired')
    assert.equal(page.button('Change order').disabled, true)
    await page.press('webull-modify')
    await page.press('webull-modify')
    await page.type('Limit price', '12')
    await page.press('Change order')
    assert.deepEqual(sent[1].body, { book: 'b', limit_price: '12' })
    sent[1].done(true)
    await settle()
    assert.equal(page.has('webull-modify-form'), false)
  })

  test('a Webull option ticket hides Modify while keeping Cancel, and a ticket warning is shown as an alert', async () => {
    const optionTicket = {
      ref: 'opt-1',
      code: 'SPY261221C00500000',
      side: 'BUY',
      qty: '2',
      status: 'working',
      submitted: '2026-12-23T15:00:00Z',
      automated: false,
      warning: 'Larger than the 2 you asked for. The rest is being cancelled.',
    }
    const cancelled = []
    await open('TradingBlotter', {
      live: true,
      book: 'b',
      defaultTab: 'open',
      tickets: [optionTicket],
      onCancelRemoteOrder: value => cancelled.push(value),
    })
    assert.equal(page.has('webull-modify'), false)
    assert.equal(page.has('webull-cancel'), true)
    assert.match(page.id('webull-ticket-warning').text, /Larger than the 2 you asked for/)
    await page.press('webull-cancel')
    assert.deepEqual(cancelled, [{ ref: 'opt-1', automated: false }])
  })

  const trade = busy => open('LiveTrade', { account: { ...status(), provider: 'schwab' }, execution: execution(), symbol: 'AAPL', session: 'RTH', onBusy: value => busy.push(value) })

  test('a change that is being confirmed locks the account, and its unknown outcome is still there afterwards', async () => {
    const busy = []
    const { calls, release } = backend(routes({ '/orders': orders({ open: [WORKING] }), '/modify/prepare': changeReview(), '/confirm': HOLD, '/discard': DOWN }))
    await trade(busy)
    await page.press('live-modify')
    await page.press('live-modify-review')
    await page.press('live-modify-confirm')
    assert.equal(busy.at(-1), true)
    page.close()          // the page is left all the same
    await release(DOWN)
    await trade(busy)
    assert.match(page.id('live-modify-answer').text, /Change of SELL 5 AAPL.*may have reached the broker/)
    assert.equal(calls.filter(call => call.endsWith('/confirm')).length, 1)
  })

  test('an answered change sends no discard, and frees the account again', async () => {
    const busy = []
    const { calls } = backend(routes({ '/orders': orders({ open: [WORKING] }), '/modify/prepare': changeReview(), '/confirm': outcome('accepted') }))
    await trade(busy)
    await page.press('live-modify')
    await page.press('live-modify-review')
    await page.press('live-modify-confirm')
    assert.equal(busy.at(-1), false)
    assert.equal(calls.some(call => call.endsWith('/discard')), false)
    assert.match(page.id('live-modify-answer').text, /Accepted by the broker/)
  })

  test('a review that arrives after it was given up is discarded, and the next one waits for it', async () => {
    const { calls, release } = backend(routes({ '/modify/prepare': HOLD, '/discard': {} }))
    await changeable()
    await page.press('live-modify')
    await page.press('live-modify-review')
    await page.press('Keep the order')
    await page.press('live-modify')
    await page.press('live-modify-review')
    const prepared = () => calls.filter(call => call.endsWith('/modify/prepare')).length
    assert.equal(prepared(), 1)          // one at a time for an account
    await release(changeReview())
    assert.deepEqual(calls.filter(call => call.includes('/api/live/orders/')), [`POST /api/live/orders/${INTENT}/discard`])
    assert.equal(prepared(), 2)
    page.close()          // left while the second one is on its way
    await release(changeReview())
    assert.equal(calls.filter(call => call.endsWith('/discard')).length, 2)
  })

  test('a pending "stop new risk" never holds back halt all, and the stricter outcome stays', async () => {
    let now = execution()
    const { calls, release } = backend(routes({ '/execution/kill': HOLD, '/live/execution': () => now }))
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    await open('LiveEmergency', { account: status(), execution: execution(), view: orders() })
    await page.press('Stop new risk')
    assert.equal(bar.id('live-kill').disabled, false)
    assert.equal(page.button('Halt all').disabled, false)
    await bar.press('live-kill')
    assert.equal(calls.filter(call => call.endsWith('/kill')).length, 2)
    assert.deepEqual([bar.id('live-kill').disabled, page.button('Stopping…').disabled], [true, true])
    now = HALT
    await release({ killed: true, accounts: [], notes: [], status: HALT }, 1)
    await release({ killed: true, accounts: [], notes: [], status: NEW_RISK })          // the older, weaker one comes last
    assert.match(bar.id('live-kill-on').text, /halt all/)
    assert.match(bar.id('live-kill-answer').text, /automation has stopped/)
  })

  test('a failed halt is still said when the weaker stop before it worked', async () => {
    let now = execution()
    const { release } = backend(routes({ '/execution/kill': HOLD, '/live/execution': () => now }))
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    await settle()
    const first = live.pullKill(() => {}, 'kill_new_risk')
    await settle()
    await bar.press('live-kill')
    await release(DOWN, 1)
    now = NEW_RISK
    await release({ killed: true, accounts: [], notes: [], status: NEW_RISK })
    await first
    assert.match(bar.id('live-kill-answer').text, /stop new risk.*No answer arrived\./)
  })

  /** Notifications that are allowed and only noted; `locks` false: a browser without them. */
  async function noting(work, { locks = true } = {}) {
    const said = [], before = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
    globalThis.Notification = class { static permission = 'granted'; constructor(title, options) { said.push([title, options.body]) } }
    if (!locks) Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {} })
    live.resetLiveStatus('p')
    try {
      const otherTab = await kit.module('liveStatus.js?other-tab')
      otherTab.resetLiveStatus('p')
      await work(said, otherTab)
    } finally {
      delete globalThis.Notification
      if (!locks) Object.defineProperty(globalThis, 'navigator', before)
      localStorage.removeItem('bullward-live-alerts:p')
    }
  }
  const alerted = (at, ...texts) => ({ as_of: at, automation: { alerts: texts.map(text => ({ account: A, name: 'Alpha', text })) } })
  const UNPROTECTED = '5 SPY have no stop. 125.50 USD at risk.', T1 = '2026-12-23T15:00:00Z', T2 = '2026-12-23T15:00:30Z', T3 = '2026-12-23T15:01:00Z'

  test('a notification is fixed words, is said once across tabs, and again when the danger comes back', () => noting(async (said, otherTab) => {
    await live.notifyDangers(alerted(T1, UNPROTECTED))
    await otherTab.notifyDangers(alerted(T1, UNPROTECTED))
    await live.notifyDangers(alerted(T2, UNPROTECTED))
    assert.deepEqual(said, [['Bullward LIVE alert', 'Unprotected live position — check Bullward']])
    assert.doesNotMatch(localStorage.getItem('bullward-live-alerts:p'), /SPY|USD|lv_/)
    await live.notifyDangers(alerted(T2))
    await live.notifyDangers(alerted(T3, UNPROTECTED))
    assert.equal(said.length, 2)
  }))

  test('an older snapshot of a slower tab never ends a danger that a newer one shows', () => noting(async (said, otherTab) => {
    await live.notifyDangers(alerted(T2, UNPROTECTED))
    await otherTab.notifyDangers(alerted(T1))          // read before the danger, applied after it
    await live.notifyDangers(alerted(T3, UNPROTECTED))
    assert.equal(said.length, 1)
    // Without the backend's time, the time the read went out decides.
    const sent = Date.parse(T3) + 1000
    await live.notifyDangers({ automation: alerted(T3, UNPROTECTED).automation }, sent)
    await otherTab.notifyDangers({ automation: { alerts: [] } }, sent - 500)
    await live.notifyDangers({ automation: alerted(T3, UNPROTECTED).automation }, sent + 500)
    assert.equal(said.length, 1)
  }))

  for (const locks of [true, false]) {
    test(`two tabs that see a new danger at the same moment say it once, ${locks ? 'with' : 'without'} locks`, () => noting(async (said, otherTab) => {
      await Promise.all([live.notifyDangers(alerted(T1, UNPROTECTED)), otherTab.notifyDangers(alerted(T1, UNPROTECTED))])
      assert.equal(said.length, 1)
    }, { locks }))
  }

  test('a ticket review and a change review of one account are prepared one after the other', async () => {
    const { calls, release } = backend(routes({ '/orders': orders({ open: [WORKING] }), '/prepare': HOLD, '/discard': {} }))
    await trade([])
    await page.press('live-modify')
    await page.press('live-modify-review')
    await page.type('Shares', '5')
    await page.type('Limit price', '190.00')
    await page.press('Review buy')
    const prepares = () => calls.filter(call => call.endsWith('/prepare'))
    assert.deepEqual(prepares(), [`POST /api/live/accounts/${A}/orders/${WORKING.ref}/modify/prepare`])
    await release(changeReview())
    assert.equal(prepares().at(-1), `POST /api/live/accounts/${A}/orders/prepare`)
    await release(review())
    assert.ok(page.has('live-review-panel'), 'live-review-panel')
  })

  test('a ticket review that was given up is discarded when it arrives', async () => {
    const { calls, release } = backend(routes({ '/prepare': HOLD, '/discard': {} }))
    await chart()
    await fill()
    await page.type('Shares', '4')
    await release(review())
    assert.ok(calls.includes(`POST /api/live/orders/${INTENT}/discard`))
    assert.equal(page.has('live-review-panel'), false)
  })

  test('a weaker stop that works never silences a halt that stays without an answer', async t => {
    clock(t)
    let now = execution()
    const { release } = backend(routes({ '/execution/kill': HOLD, '/live/execution': () => now }))
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    await settle()
    live.pullKill(() => {}, 'kill_new_risk')
    await settle()
    await bar.press('live-kill')
    now = NEW_RISK
    await release({ killed: true, accounts: [], notes: [], status: NEW_RISK })          // the weaker one, while the halt waits
    await pass(t, KILL_WAIT_MS)
    assert.match(bar.id('live-kill-answer').text, /stop new risk.*No answer yet\./)
    assert.equal(bar.id('live-kill').disabled, false)
    await release(DOWN)
    assert.equal(bar.id('live-kill-answer').text.match(/No answer/g).length, 1)
    assert.match(bar.id('live-kill-answer').text, /No answer arrived\./)
  })

  test('a late halt is still said when the weaker stop answers after its time ran out', async t => {
    clock(t)
    let now = execution()
    const { release } = backend(routes({ '/execution/kill': HOLD, '/live/execution': () => now }))
    const bar = mount(parts.LiveBar, { ready: true, profile: 'p' })
    await settle()
    live.pullKill(() => {}, 'kill_new_risk')
    await settle()
    await bar.press('live-kill')
    await pass(t, KILL_WAIT_MS)
    now = NEW_RISK
    await release({ killed: true, accounts: [], notes: [], status: NEW_RISK })
    assert.match(bar.id('live-kill-answer').text, /stop new risk.*No answer yet\./)
    await release({ killed: true, accounts: [], notes: [], status: HALT })
    assert.doesNotMatch(bar.id('live-kill-answer').text, /No answer/)
  })
})

describe('the LIVE pages of the whole app', () => {
  let kit
  afterEach(async () => { await closeAll(); kit.stop() })
  async function app(address, changes = {}) {
    kit = await start(address)
    const session = { account: { id: 'p', name: 'Pat' } }
    const calls = backend((method, path) => {
      const own = Object.keys(changes).find(end => path.endsWith(end))
      if (own) return typeof changes[own] === 'function' ? changes[own](session) : changes[own]
      if (path.startsWith('/api/workspace')) return { profiles: ['p', 'q'].map(id => ({ id, name: id, has_credentials: true })), default_profile_id: 'p', portfolio_profile_id: 'p', portfolios: [], market: { session: 'RTH' } }
      if (path === '/api/auth/current') return session
      if (path === '/api/live/execution') return session.account ? execution() : fail(401, 'Sign in.')
      if (path === '/api/live/accounts') return { accounts: [], providers: [] }
      return DOWN
    })
    const page = mount(await kit.component('../App'))
    await settle()
    return { page, ...calls }
  }

  for (const address of ['/?env=live', '/?env=live&source=watchlists', '/?env=live&source=analyzer', '/?env=live&source=live', '/?env=live&source=live&panel=quote', '/?env=live&source=live-automation']) {
    test('the bar with its kill button is on ' + address, async () => {
      const { page } = await app(address)
      assert.match(page.id('live-bar').text, /Confirmed orders use real money/)
      assert.equal(page.id('live-kill').disabled, false)
    })
  }

  test('Live Automation opens for the signed-in profile only, and PAPER offers to switch', async () => {
    let session = await app('/?env=live&source=live-automation', { '/live/automation': { runs: [], accounts: [], session: {}, engine: { running: false } } })
    assert.ok(session.page.has('live-automation-no-account'), 'live-automation-no-account')
    session.page.close(); await closeAll(); kit.stop()
    session = await app('/?env=live&source=live-automation', { '/auth/current': { account: null } })
    assert.ok(session.page.has('live-gate'), 'live-gate')
    assert.equal(session.calls.some(call => call.includes('/live/automation')), false, 'nothing is asked for')
    session.page.close(); await closeAll(); kit.stop()
    session = await app('/?source=live-automation')
    assert.match(session.page.id('environment-note').text, /LIVE only\..*Live Automation/)
  })

  test('N2: a kill whose sign-in ended leaves its message beside the sign-in page', async () => {
    const { page } = await app('/?env=live', { '/execution/kill': session => { session.account = null; return fail(401, 'Sign in.') } })
    await page.press('live-kill')
    assert.deepEqual([page.has('live-gate'), page.has('live-kill')], [true, false])
    assert.match(page.id('live-kill-answer').text, /was not pulled because your sign-in ended/)
  })

  test('another profile in the same window does not see what a kill answered', async () => {
    const { page } = await app('/?env=live', { '/execution/kill': killedNow(KILLED) })
    await page.press('live-kill')
    assert.match(page.id('live-kill-answer').text, /Alpha/)
    localStorage.setItem('invest-workspace-profile', 'q')
    for (const listener of window.listeners.storage) listener({ key: 'invest-workspace-profile', newValue: 'q' })
    await settle()
    assert.deepEqual([page.has('live-gate'), page.has('live-kill-answer')], [true, false])
  })

  test('N6: PAPER and LIVE cannot be switched while a kill waits, and a hung one does not keep it so', async t => {
    t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: 1_800_000_000_000 })
    const { page } = await app('/?env=live', { '/execution/kill': HOLD })
    assert.equal(page.button('PAPER').disabled, false)
    await page.press('live-kill')
    assert.equal(page.button('PAPER').disabled, true)
    t.mock.timers.tick(KILL_WAIT_MS)
    await settle()
    assert.equal(page.button('PAPER').disabled, false)
  })

  test('N6: PAPER and LIVE cannot be switched while the kill switch is being released', async () => {
    const { page, release } = await app('/?env=live', { '/live/execution': KILLED, '/live/execution/rearm': HOLD })
    await page.type('Type “RE-ARM”', 'RE-ARM')
    await page.press('Release the kill switch')
    assert.equal(page.button('PAPER').disabled, true)
    await release(execution())
    assert.equal(page.button('PAPER').disabled, false)
  })
})
