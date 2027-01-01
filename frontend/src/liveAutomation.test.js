/** LIVE automation: its logic, and the mounted page against a fake backend. The fixture is a real answer of the backend. */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { after, afterEach, before, describe, test } from 'node:test'
import * as logic from './liveAutomation.js'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'

const EXAMPLE = JSON.parse(readFileSync(new URL('./liveAutomation.fixture.json', import.meta.url), 'utf8'))
const [ACCOUNT] = EXAMPLE.accounts, [ARMED] = EXAMPLE.runs, LOT = ARMED.lot, NOW = Date.parse(EXAMPLE.as_of)
const OTHER = 'lv_' + 'b'.repeat(32)
const CLOSED = [{ id: 'code', name: 'Live execution in the code', open: false, detail: 'Locked in the code.', opens: 'A code change that you approve.' }, { id: 'kill', name: 'Kill switch released', open: true },
  { id: 'arming', name: 'Armed for this session', open: false, detail: null, opens: 'Arm the run for this session.' }]
const OPEN = CLOSED.map(lock => lock.id === 'arming' ? lock : { ...lock, open: true })
const observing = changes => ({ ...ARMED, armed: false, armed_until: null, can_arm: false, sentence: 'Observing. Sends no orders.', lot: null, locks: CLOSED, ...changes })
const pageOf = (runs = [observing()], changes) => ({ ...EXAMPLE, accounts: [{ ...ACCOUNT, run: runs.find(run => run.account === ACCOUNT.id && run.state !== 'stopped')?.id ?? null }], runs, ...changes })
const holding = changes => observing({ sentence: 'Managing 8 SPY.', lot: LOT, ...changes })
const lost = { ...LOT, state: 'lost_track', protected: false, orders: LOT.orders.map(row => ({ ...row, last_known: true })) }
const opening = (filled = '0') => ({ ...LOT, state: 'opening', protected: false, bought: 0, remaining: 0, orders: [{ ...LOT.orders[0], state: Number(filled) ? 'partial' : 'working', filled }] })
const second = { ...ACCOUNT, id: OTHER, name: 'Schwab ••9999', mask: '••9999', run: null }

describe('live automation logic', () => {
  test('paths take live automation ids only', () => {
    assert.equal(logic.runPath(ARMED.id, 'pause'), '/api/live/automation/runs/' + ARMED.id + '/pause')
    for (const id of [undefined, ACCOUNT.id, LOT.id, 'la_x']) assert.throws(() => logic.runPath(id))
  })

  test('a setup is refused before it is sent, and an unknown maximum is left to the backend', () => {
    const body = (changes, limits = ACCOUNT.limits) => logic.setupBody({ ...logic.setupForm(limits), tickers: [{ symbol: ' spy ', interval: '15m' }], ...changes }, limits, 5)
    assert.deepEqual(body().body, { tickers: [{ symbol: 'SPY', interval: '15m' }], risk_pct: '0.25', position_pct: '10', loss_pct: '1', max_entries: 3, max_losing: 3 })
    const tickers = (...names) => ({ tickers: names.map(symbol => ({ symbol, interval: '5m' })) })
    for (const [changes, error] of [[tickers(''), /at least one/], [tickers('SPY', 'spy'), /once/], [tickers('BRK.B'), /not a ticker/], [tickers('A', 'B', 'C', 'D', 'E', 'F'), /at most 5/],
      [{ risk_pct: '1.01' }, /at most 1%/], [{ risk_pct: '0' }, /above zero/], [{ risk_pct: '0.255' }, /two decimals/], [{ max_entries: '2.5' }, /whole number/], [{ loss_pct: '' }, /Loss limit/], [{ max_entries: '11' }, /at most 10/]]) {
      assert.match(body(changes).error, error)
      assert.equal(body(changes).body, null)
    }
    assert.equal(body({ risk_pct: '2' }, { ...ACCOUNT.limits, risk_pct: undefined }).body.risk_pct, '2')
  })

  test('arming names what is missing: old data, locks, the session, the words', () => {
    const run = observing({ locks: OPEN, can_arm: true })
    const blocks = changes => logic.armBlocks({ run, session: EXAMPLE.session, now: NOW, old: false, typed: 'arm automation 4321', ...changes })
    assert.deepEqual(blocks(), [])
    assert.match(blocks({ old: true })[0], /old/)
    assert.deepEqual(blocks({ run: observing() }), ['Live trading in Bullward’s code: A code change that you approve.'])
    assert.match(blocks({ typed: '' })[0], /Type “ARM AUTOMATION 4321”/)
    assert.match(blocks({ now: Date.parse(EXAMPLE.session.buys_until) })[0], /No buys are left/)
    assert.match(blocks({ now: NOW - 86_400_000 })[0], /Arm the run on Dec 23/)
    assert.match(blocks({ run: { ...run, can_arm: false } })[0], /does not allow/)
  })

  test('the worst alert comes first, and one of an unknown level is not put last', () => {
    const levels = logic.pageAlerts({ ...ARMED, alerts: ['info', 'warning', 'new', 'danger'].map(level => ({ level, text: level })) }, EXAMPLE.engine).map(alert => alert.text)
    assert.deepEqual(levels, ['new', 'danger', 'warning', 'info'])
  })

  test('a figure that the backend does not state is not known, never zero', () => {
    for (const text of [logic.resultText, logic.riskText, logic.sharesText, logic.levelText]) for (const value of [null, undefined, '']) assert.equal(text(value), 'Not known')
    assert.equal(logic.ofLimit(null, 3), 'Not known of 3')
    assert.equal(logic.ofLimit(0, 3), '0 of 3')
  })

  test('a position counts as protected only when the backend says so', () => {
    assert.match(logic.protection(LOT).text, /rests at Schwab at \$598\.16/)
    assert.deepEqual([null, undefined, false].map(value => logic.protection({ ...LOT, protected: value }).tone), ['bad', 'bad', 'bad'])
  })

  test('under a kill the software stop is not said to act', () => {
    const lot = { state: 'open', remaining: 8, software_stop: '590.00', protected: false, orders: [] }
    assert.match(logic.protection(lot).text, /acts only while Bullward runs/)
    assert.match(logic.protection({ ...lot, halted: true }).text, /does not act while the kill switch is on/)
  })

  test('H4: a position that automation lost track of is never protected, and neither is one on an old page', t => {
    t.mock.timers.enable({ apis: ['Date'], now: NOW })
    for (const lot of [lost, { ...lost, protected: true }]) {
      const { tone, text } = logic.protection(lot)
      assert.equal(tone, 'bad')
      assert.match(text, /no longer follows this position.*may be gone.*Check at Schwab/)
    }
    const { tone, text } = logic.protection(LOT, true)
    assert.equal(tone, '')
    assert.match(text, /last read, Dec 23, 10:30 AM ET, a stop rested/)
  })

  test('M1: a buy under way shows the ordered shares, and bought ones without a stop are a danger', () => {
    assert.equal(logic.lotShares(opening()), 8)
    assert.equal(logic.lotShares({ ...LOT, remaining: null }), null, 'an unknown quantity of an open position stays unknown')
    assert.equal(logic.protection(opening()).tone, '')
    assert.deepEqual(logic.protection(opening('3')), { tone: 'bad', text: '3 shares are bought, and no stop protects them yet. It is planned at $598.16.' })
  })

  test('the shares that several working stops sell are added up, and a partly protected buy says how much is not', () => {
    const stop = (quantity, filled = '0', price = '598.16') => ({ ...LOT.orders[0], purpose: 'Stop at Schwab', state: 'working', quantity, filled, price })
    const open = { ...LOT, remaining: 10, protected: false }
    assert.match(logic.protection({ ...open, orders: [stop(3), stop(2)] }).text, /stops at Schwab cover only 5 of 10 shares; 5 unprotected/)
    assert.doesNotMatch(logic.protection({ ...open, orders: [stop(6, '1'), stop(5)] }).text, /unprotected/)          // 5 + 5
    assert.match(logic.protection({ ...LOT, orders: [stop(3, '0', '590'), stop(5, '0', '598.16')] }).text, /Stops rest at Schwab at \$590\.00 and \$598\.16/)
    const buying = stops => ({ ...opening('10'), orders: [...opening('10').orders, ...stops] })
    assert.deepEqual(logic.protection(buying([stop(3), stop(2)])), { tone: 'bad', text: '5 of 10 shares protected by stop; 5 unprotected. The stop for the rest is planned at $598.16.' })
    assert.deepEqual(logic.protection(buying([stop(10)])), { tone: 'bad', text: 'A stop is listed for 10 of 10 shares, but the protection is not confirmed. Check at Schwab.' })
    assert.match(logic.protection(buying([stop(10)]), true).text, /^When Schwab was last read, /)
  })

  test('a stop that is being cancelled covers nothing, and only a fresh "protected" is green', () => {
    const stop = (quantity, changes) => ({ ...LOT.orders[0], purpose: 'Stop at Schwab', state: 'working', quantity, filled: '0', price: '598.16', ...changes })
    const buying = stops => ({ ...opening('10'), orders: [...opening('10').orders, ...stops] })
    assert.match(logic.protection(buying([stop(10, { cancelling: true })])).text, /10 shares are bought, and no stop protects them/)
    assert.match(logic.protection(buying([stop(4), stop(6, { cancelling: true })])).text, /4 of 10 shares protected by stop; 6 unprotected/)
    const open = { ...LOT, remaining: 10, protected: false }
    assert.match(logic.protection({ ...open, orders: [stop(10, { cancelling: true })] }).text, /No stop is working at Schwab/)
    for (const lot of [buying([stop(10)]), { ...open, orders: [stop(10)] }, { ...open, protected: null, orders: [stop(10)] }]) {
      for (const old of [false, true]) assert.notEqual(logic.protection(lot, old).tone, 'good')
    }
    assert.notEqual(logic.protection({ ...LOT, protected: true }, true).tone, 'good')
    assert.equal(logic.protection({ ...LOT, protected: true }).tone, 'good')
  })

  test('M4: a run in danger comes before a newer one', () => {
    const stopped = observing({ id: 'la_' + '1'.repeat(32), state: 'stopped', lot: lost }), danger = [{ level: 'danger', text: 'Look.' }]
    const first = alerts => logic.runsOf(pageOf([observing(), { ...stopped, alerts }]), ACCOUNT.id)[0].state
    assert.deepEqual([first([]), first(danger)], ['running', 'stopped'])
  })

  test('L5: the settings are named in plain words, their exact names apart', () => {
    const [, setting] = ARMED.locks
    assert.deepEqual(logic.lockText({ ...setting, open: false, opens: 'Set it.' }), { name: 'Live trading on this computer', why: 'Switched off on this computer.', exact: 'BULLWARD_LIVE_EXECUTION in .env. Set it.' })
  })

  test('a finished run leaves the page, and a run without a connected account keeps its place', () => {
    const view = pageOf()
    assert.equal(logic.withRun(view, observing({ state: 'stopped', lot: LOT })).runs.length, 1)
    const ended = logic.withRun(view, observing({ state: 'stopped' }))
    assert.deepEqual([ended.runs.length, ended.accounts[0].run], [0, null])
    const [row] = logic.pageAccounts({ ...view, accounts: [] })
    assert.deepEqual([row.id, row.supported, row.run], [ACCOUNT.id, false, ARMED.id])
  })
})

describe('the Live Automation page', () => {
  let kit, Page, live, page, bodies
  before(async () => { kit = await start(); Page = await kit.component('LiveAutomation'); live = await kit.module('liveStatus.js') })
  afterEach(async () => { await closeAll(); live.resetLiveStatus({}); for (const key of ['bullward-live-account-p', 'bullward-disclosure:live-automation-jobs']) localStorage.removeItem(key) })
  after(() => kit.stop())
  const answer = (value, ...rest) => typeof value === 'function' ? value(...rest) : value
  /** `now` is the answer of the page's own read; `changes` are looked up by the end of the path. */
  function serve(now, changes = {}) {
    bodies = []
    return backend((method, path, body) => {
      if (body) bodies.push([path.replace('/api/live/automation', ''), body])
      const own = Object.keys(changes).find(end => path.includes(end))
      return own ? answer(changes[own], body, path) : answer(now)
    })
  }
  async function open(props) { page = mount(Page, { profile: 'p', ...props }); await settle(); return page }
  const clock = (t, now = NOW) => t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now })
  const pass = async (t, ms) => { for (let at = 0; at < ms; at += 5000) { t.mock.timers.tick(5000); await settle(10) } }

  test('no connected account, and a Webull account, say why nothing can be set up', async () => {
    serve(pageOf([], { accounts: [] }))
    await open()
    assert.match(page.id('live-automation-no-account').text, /needs a connected Schwab account/)
    page.close()
    serve(pageOf([], { accounts: [{ ...ACCOUNT, provider: 'webull', supported: false, reason: 'Live automation supports Schwab only.', run: null }] }))
    await open()
    assert.match(page.id('live-automation-unsupported').text, /Schwab only/)
    assert.equal(page.has('live-automation-setup'), false)
  })

  test('a setup is checked first, any change needs a new check, and what is saved is what was checked', async () => {
    let now = pageOf([])
    serve(() => now, { '/preview': { tickers: [{ symbol: 'SPY', interval: '15m', qualifies: false, reason: 'No result qualifies.' }] }, '/runs': () => { now = pageOf(); return observing() } })
    await open()
    assert.equal(page.id('live-automation-check').disabled, true)
    await page.type('Ticker 1', 'spy')
    assert.equal(page.has('live-automation-save'), false)
    await page.press('live-automation-check')
    assert.match(page.id('live-automation-checked').text, /SPY 15m.*Does not qualify.*No result qualifies/)
    await page.type('Risk per trade', '0.5')
    assert.equal(page.has('live-automation-save'), false, 'the check belongs to the earlier setup')
    await page.press('live-automation-check')
    await page.press('live-automation-save')
    assert.deepEqual(bodies.at(-1)[0], '/runs')
    assert.deepEqual(bodies.at(-1)[1], { account: ACCOUNT.id, ...bodies.at(-2)[1] })
    assert.equal(bodies.at(-1)[1].risk_pct, '0.5')
    assert.equal(page.id('live-run-sentence').text, 'Observing. Sends no orders.')
    assert.equal(page.has('live-automation-setup'), false)
  })

  test('a check that arrives after the setup changed is dropped', async () => {
    const { release } = serve(pageOf([]), { '/preview': HOLD })
    await open()
    await page.type('Ticker 1', 'SPY')
    await page.press('live-automation-check')
    page.field('Ticker 1').set('QQQ')
    await settle()
    await release({ tickers: [{ symbol: 'SPY', interval: '15m', qualifies: true, strategy: 'EMA crossover' }] })
    assert.equal(page.has('live-automation-checked'), false)
  })

  test('arming with a closed lock explains and sends nothing; with all open it sends the settings hash and the words', async () => {
    let run = observing()
    serve(() => pageOf([run]), { '/arm': () => { run = observing({ ...ARMED, lot: null }); return run } })
    await open()
    await page.press('Arm…')
    assert.match(page.id('live-run-locks').text, /Closed.*A code change that you approve/)
    await page.press('live-run-arm-now')
    assert.match(page.id('live-run-arm-why').text, /Not armed\. Nothing was sent\..*A code change that you approve/)
    assert.equal(bodies.length, 0)
    page.close()

    run = observing({ locks: OPEN, can_arm: true })
    await open()
    await page.press('Arm…')
    await page.type('Type “ARM AUTOMATION 4321”', 'arm automation 4321')
    assert.equal(page.id('live-run-arm-now').fire('keydown', { key: 'Enter' }), true, 'Enter does not press it')
    assert.equal(bodies.length, 0)
    await page.press('live-run-arm-now')
    assert.deepEqual(bodies, [['/runs/' + run.id + '/arm', { settings_hash: ARMED.settings_hash, typed: 'arm automation 4321' }]])
    assert.match(page.id('live-run-mode').text, /Armed until 4:00 PM ET/)
    assert.equal(page.has('live-run-arm'), false)
  })

  test('words typed for other settings do not arm the run', async t => {
    clock(t)
    let run = observing({ locks: OPEN, can_arm: true })
    serve(() => pageOf([run]))
    await open()
    await page.press('Arm…')
    await page.type('Type “ARM AUTOMATION 4321”', 'ARM AUTOMATION 4321')
    run = { ...run, settings_hash: 'f'.repeat(64) }          // another tab
    await pass(t, 10_000)
    assert.match(page.id('live-run-arm').text, /The settings changed/)
    await page.press('live-run-arm-now')
    assert.equal(bodies.length, 0)
  })

  test('a lost answer to arming says that it is not known, and the state is read again', async () => {
    let run = observing({ locks: OPEN, can_arm: true })
    serve(() => pageOf([run]), { '/arm': () => { run = { ...ARMED, lot: null }; return DOWN } })
    await open()
    await page.press('Arm…')
    await page.type('Type “ARM AUTOMATION 4321”', 'ARM AUTOMATION 4321')
    await page.press('live-run-arm-now')
    assert.match(page.id('live-answer').text, /not known whether this was done/)
    assert.match(page.id('live-run-mode').text, /Armed until/)
  })

  test('stopping with a position asks who manages it, and automation keeps it by default', async () => {
    serve(pageOf([ARMED]), { '/stop': () => ({ ...ARMED, state: 'stopped', armed: false }) })
    await open()
    await page.press('Stop…')
    assert.match(page.id('live-run-stop').text, /Automation keeps managing it.*I take it over.*rests at Schwab at \$598\.16 and stays there/)
    assert.match(page.id('live-run-stop').text, /Neither choice sells anything/)
    await page.press('Stop the run')
    assert.deepEqual(bodies.at(-1), ['/runs/' + ARMED.id + '/stop', { lot: 'keep' }])
    assert.match(page.id('live-answer').text, /The run is stopped: no new buys\. Automation still manages SPY and can still sell it/)
    page.close()
    await open()
    await page.press('Stop…')
    page.field('I take it over').fire('change')
    await page.press('Stop the run')
    assert.deepEqual(bodies.at(-1)[1], { lot: 'hand_over' })
  })

  test('a position is taken over only with its words', async () => {
    serve(pageOf([ARMED]), { '/settle': () => observing() })
    await open()
    assert.match(page.id('live-lot-protection').text, /rests at Schwab at \$598\.16/)
    assert.equal(page.button('Take over SPY').disabled, true)
    await page.type('Type “HAND OVER SPY”', 'hand over spy')
    await page.press('Take over SPY')
    assert.deepEqual(bodies.at(-1), ['/lots/' + LOT.id + '/settle', { typed: 'hand over spy' }])
  })

  test('Pause works while another request hangs, and a late older answer does not undo it', async t => {
    clock(t)
    let run = observing({ locks: OPEN, can_arm: true }), reading = true
    const { release } = serve(() => reading ? pageOf([run]) : HOLD, { '/arm': HOLD, '/pause': () => { run = observing({ state: 'paused', sentence: 'Paused. Decides nothing and sends no orders.' }); return run } })
    await open()
    await page.press('Arm…')
    await page.type('Type “ARM AUTOMATION 4321”', 'ARM AUTOMATION 4321')
    await page.press('live-run-arm-now')
    await page.press('Pause')
    assert.match(page.id('live-run-sentence').text, /^Paused/)
    reading = false          // no newer read hides what the late answer did
    await release({ ...ARMED, lot: null })
    assert.match(page.id('live-run-sentence').text, /^Paused/)
  })

  test('a request without any answer gives its button back and is not called done', async t => {
    clock(t)
    serve(pageOf(), { '/pause': HOLD })
    await open()
    await page.press('Pause')
    assert.equal(page.button('Pausing…').disabled, true)
    await pass(t, 10_000)
    assert.equal(page.button('Pause').disabled, false)
    assert.match(page.id('live-answer').text, /No answer arrived/)
    assert.equal(live.liveStatus.held, 0)
  })

  test('without an answer the last state stays, marked with its age, and it cannot be armed', async t => {
    clock(t)
    let now = pageOf([observing({ locks: OPEN, can_arm: true })])
    serve(() => now)
    await open()
    now = DOWN
    await pass(t, 10_000)
    assert.match(page.id('live-automation-old').text, /Old, from Dec 23, 10:30 AM ET/)
    assert.match(page.id('live-run-sentence').text, /^Last known: Observing/)
    await page.press('Arm…')
    await page.type('Type “ARM AUTOMATION 4321”', 'ARM AUTOMATION 4321')
    await page.press('live-run-arm-now')
    assert.match(page.id('live-run-arm-why').text, /state is old/)
    assert.equal(bodies.length, 0)
    now = pageOf()
    await pass(t, 10_000)
    assert.equal(page.has('live-automation-old'), false)
  })

  test('a read that never answers marks the state as old and is repeated', async t => {
    clock(t)
    let now = pageOf()
    const { calls } = serve(() => now)
    await open()
    now = HOLD
    await pass(t, 45_000)
    assert.match(page.id('live-automation-old').text, /did not answer/)
    assert.ok(calls.length >= 3)
  })

  test('an answer that arrives after a switch of account stays with its own account', async () => {
    const view = pageOf(undefined, { accounts: [{ ...ACCOUNT, run: ARMED.id }, second] })
    const { release } = serve(view, { '/pause': HOLD })
    await open()
    await page.press('Pause')
    await page.type('Account', OTHER)
    assert.equal(page.has('live-run'), false)
    await release(fail(409, 'This run was stopped. Set up a new one.'))
    assert.equal(page.has('live-answer'), false)
    await page.type('Account', ACCOUNT.id)
    assert.match(page.id('live-answer').text, /This run was stopped/)
  })

  test('danger in another account is on screen with its name', async () => {
    const run = observing({ alerts: [{ level: 'danger', text: 'Not protected at Schwab.', action: null }] })
    serve(pageOf([run], { accounts: [{ ...ACCOUNT, run: run.id }, second] }))
    localStorage.setItem('bullward-live-account-p', OTHER)
    await open()
    assert.match(page.id('live-automation-elsewhere').text, /Schwab ••4321: Not protected at Schwab/)
    assert.equal(page.id('live-automation-elsewhere').folded, false)
  })

  test('an engine that does not run is said beside a run, and not without one', async () => {
    const engine = { running: false, text: 'The engine is not running here.' }
    serve(pageOf(undefined, { engine }))
    await open()
    assert.match(page.id('live-run-alerts').text, /Nothing is decided right now/)
    page.close()
    serve(pageOf([], { engine }))
    await open()
    assert.doesNotMatch(page.text(), /engine/i)
  })

  test('unknown figures are named, and the would-be buys show their plan', async () => {
    const job = { ...ARMED.tickers[0].last, outcome: 'would_order', planned_risk: null }
    serve(pageOf([observing({ today: { ...ARMED.today, entries: null, realized: null, would_order: [job] } })]))
    await open()
    assert.match(page.id('live-run-today').text, /Not known of 3.*Closed resultNot known/)
    assert.match(page.id('live-would').text, /SPY.*8\$600\.32\$598\.46Not known/)
  })

  test('older decisions load page by page and stay when a page fails', async () => {
    localStorage.setItem('bullward-disclosure:live-automation-jobs', 'open')
    const job = id => ({ ...ARMED.tickers[0].last, id, outcome: 'none', reason: 'Decision ' + id })
    let older = fail(503, 'Busy.')
    const { calls } = serve(pageOf(), { 'cursor=7': () => older, '/jobs': { jobs: [job(8), job(7)], next: 7 } })
    await open()
    await page.press('Load older')
    assert.match(page.id('live-automation-jobs').text, /Decision 8.*Decision 7.*Busy/)
    older = { jobs: [job(6)], next: null }
    await page.press('Load older')
    assert.match(page.id('live-automation-jobs').text, /Decision 8.*Decision 6/)
    assert.equal(page.has('Load older'), false)
    assert.ok(calls.some(call => call.endsWith('/jobs?cursor=7')))
  })

  test('All live automation off takes the whole page from the answer, and a sign-in that ended is reported', async () => {
    let lost = 0, now = pageOf()
    serve(() => now, { '/off': () => { now = pageOf([observing({ state: 'paused', sentence: 'Paused. Decides nothing and sends no orders.' })]); return now } })
    await open({ onSessionLost: () => { lost += 1 } })
    await page.press('live-automation-off')
    assert.match(page.id('live-run-sentence').text, /^Paused/)
    assert.equal(page.id('live-automation-off').disabled, true)
    now = fail(401, 'Sign in.')
    await page.press('Resume')
    assert.ok(lost > 0)
  })

  // ---------------------------------------------------------------- while automation can still sell

  const QUIET = /\bobserv(e|es|ing)\b|automation (is )?off|sends? no orders|decides nothing/i          // what a page may not say then
  const said = () => ['live-automation-intro', 'live-automation-off', 'live-run-mode', 'live-automation-idle', 'live-answer'].filter(page.has).map(name => page.id(name).text).join(' | ')

  test('H1 to H3: disarmed, paused, stopped or all off, a page with a position says that automation can still sell it', async () => {
    for (const changes of [{}, { state: 'paused' }, { state: 'stopped' }, { state: 'stopped', lot: opening() }, { lot: { ...LOT, state: 'closing' } }]) {
      let now = pageOf([holding(changes)])
      serve(() => now, { '/off': () => { now = pageOf([holding({ ...changes, state: 'paused' })]); return now } })
      await open()
      assert.match(page.id('live-run-mode').text, /No new buys · still manages SPY/)
      assert.match(page.id('live-automation-intro').text, /still sold by its rules/)
      assert.doesNotMatch(said(), QUIET)
      if (changes.state === 'stopped') {
        assert.match(page.id('live-automation-idle').text, /stopped run still manages SPY and can still sell it/)
        assert.equal(page.button('Take over SPY').folded, false, 'the only way out is not folded away')
      }
      if (!changes.state) {
        await page.press('live-automation-off')
        assert.match(page.id('live-answer').text, /No new buys\. Automation still manages SPY and can still sell it\. To stop that, take the position over/)
        assert.doesNotMatch(said(), QUIET)
      }
      page.close()
    }
  })

  test('H3: the settings of a run with a position do not call it observing', async () => {
    serve(pageOf([holding()]))
    await open()
    await page.press('Settings…')
    assert.match(page.id('live-automation-setup').text, /sends no buy orders until you arm it\. Automation still manages SPY/)
  })

  test('H4: a lost position is red, and its orders are last known only', async () => {
    serve(pageOf([observing({ sentence: 'Lost track of 8 SPY.', lot: lost })]))
    await open()
    assert.match(page.id('live-lot-protection').text, /no longer follows this position/)
    assert.match(page.id('live-lot-orders').text, /Last known Working/)
  })

  test('H5: "all off" goes when a run runs again or something else is asked, and a failure stays', async t => {
    clock(t)
    const paused = observing({ state: 'paused' })
    let now = pageOf(), off = () => { now = pageOf([paused]); return now }
    serve(() => now, { '/off': () => off(), '/pause': () => paused, '/resume': () => { now = pageOf(); return observing() } })
    await open()
    await page.press('live-automation-off')
    assert.match(page.id('live-answer').text, /All live automation is off.*Switching off sold and cancelled nothing/)
    now = pageOf()          // another tab
    await pass(t, 10_000)
    assert.equal(page.has('live-answer'), false)
    off = () => fail(409, 'Refused.')
    await page.press('live-automation-off')
    await pass(t, 10_000)
    assert.match(page.id('live-answer').text, /Refused/)
    await page.press('Pause')
    assert.equal(page.has('live-answer'), false)
  })

  test('H5: what a stop says stays true when automation sells the position later', async t => {
    clock(t)
    let now = pageOf([holding()])
    serve(() => now, { '/stop': () => { now = pageOf([holding({ state: 'stopped' })]); return now.runs[0] } })
    await open()
    await page.press('Stop…')
    await page.press('Stop the run')
    assert.match(page.id('live-answer').text, /still manages SPY/)
    now = pageOf([])
    await pass(t, 10_000)
    assert.equal(page.id('live-answer').text, 'The run is stopped. Stopping sold nothing.')
  })

  test('M1, M2: taking over says what then protects the shares', async () => {
    for (const [state, note] of [[LOT, 'A stop rests.'], [{ ...LOT, protected: false }, 'Nothing protects them.'], [opening(), 'The buy can still fill.']]) {
      const lot = { ...state, hand_over_note: note }, words = new RegExp(note)          // the backend's words, and no others
      serve(pageOf([holding({ lot })]))
      await open()
      await page.press('Stop…')
      assert.match(page.id('live-run-stop').text, words)
      assert.match(page.id('live-run-stop').text, /the 8 SPY/)
      assert.match(page.id('live-lot-settle').text, words)
      page.close()
    }
  })

  test('M3: typed arming words stay through an equal read, and go when the run was armed or changed elsewhere', async t => {
    clock(t)
    const ready = observing({ locks: OPEN, can_arm: true })
    let run = ready
    serve(() => pageOf([run]))
    await open()
    await page.press('Arm…')
    const words = () => page.field('Type “ARM AUTOMATION 4321”')?.value
    for (const between of [{ armed: true, armed_until: ARMED.armed_until }, { state: 'paused' }, { can_arm: false }]) {
      await page.type('Type “ARM AUTOMATION 4321”', 'ARM AUTOMATION 4321')
      await pass(t, 10_000)
      assert.equal(words(), 'ARM AUTOMATION 4321')
      run = { ...ready, ...between }
      await pass(t, 10_000)
      run = ready
      await pass(t, 10_000)
      assert.equal(words(), '')
      assert.match(page.id('live-run-arm').text, /The run changed/)
    }
  })

  test('L1: a refusal is brought on screen', async () => {
    const element = Object.getPrototypeOf(document.createElement('div')), seen = []
    element.querySelector = selector => ({ scrollIntoView() { seen.push(selector) } })
    try {
      serve(pageOf([holding()]), { '/settle': fail(409, 'Not now.') })
      await open()
      await page.type('Type “HAND OVER SPY”', 'HAND OVER SPY')
      await page.press('Take over SPY')
    } finally { delete element.querySelector }
    assert.deepEqual(seen, ['[data-testid="live-answer"]'])
  })

  test('L2: a day with a sale of unknown result says so', async () => {
    serve(pageOf([observing({ today: { ...ARMED.today, realized: null } })]))
    await open()
    assert.match(page.id('live-run-today').text, /Closed resultNot known.*result of a position is not known/)
  })

  test('L3: settings are saved with the hash of those they started from, and not from an old page', async t => {
    clock(t)
    let now = pageOf()
    serve(() => now, { '/preview': { tickers: [{ symbol: 'SPY', interval: '15m', qualifies: true, strategy: 'EMA crossover' }] }, ['/runs/' + ARMED.id]: fail(409, 'The settings changed in the meantime.') })
    await open()
    await page.press('Settings…')
    await page.type('Risk per trade', '0.5')
    await page.press('live-automation-check')
    const read = now
    now = DOWN
    await pass(t, 10_000)
    assert.equal(page.id('live-automation-save').disabled, true)
    now = read
    await pass(t, 10_000)
    await page.press('live-automation-save')
    assert.deepEqual([bodies.at(-1)[0], bodies.at(-1)[1].settings_hash, bodies.at(-1)[1].risk_pct], ['/runs/' + ARMED.id, ARMED.settings_hash, '0.5'])
    assert.match(page.id('live-answer').text, /changed in the meantime/)
  })

  test('L4: a refusal is called normal only while live trading is not released', async () => {
    for (const [id, normal] of [['automation_code', true], ['kill', false]]) {
      serve(pageOf(), { '/pause': fail(423, { message: 'Locked.', locks: [{ id, name: 'A lock', open: false, detail: 'Closed.' }] }) })
      await open()
      await page.press('Pause')
      assert.equal(/normal state/.test(page.id('live-answer').text), normal, id)
      page.close()
    }
  })

  test('L5: the lock list has no setting names, and the advanced part has', async () => {
    serve(pageOf([observing({ locks: ARMED.locks.map(lock => ({ ...lock, open: false })) })]))
    await open()
    await page.press('Arm…')
    assert.match(page.id('live-run-locks').text, /Live automation on this computerSwitched off on this computer/)
    assert.doesNotMatch(page.id('live-run-locks').text, /BULLWARD|\.env/)
    assert.match(page.id('live-run-arm').text, /Show advanced.*BULLWARD_LIVE_AUTOMATION in \.env/)
  })

  // ---------------------------------------------------------------- round 3

  const partly = { ...LOT, bought: 3, remaining: 3, can_still_fill: 5, orders: [{ ...LOT.orders[0], state: 'partial', filled: '3' }, { ...LOT.orders[1], quantity: 3 }], hand_over_note: 'A stop for 3 shares rests at Schwab. 5 more can still be bought without one: cancel that buy at Schwab.' }
  const unread = { ...LOT, protected: false, checked_at: '2026-12-23T15:42:00Z', orders: LOT.orders.map(row => ({ ...row, last_known: true })) }

  test('r3 H1: while Schwab cannot be read, the stop is not green but dated, and its orders are last known', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse(unread.checked_at) + 60_000 })
    serve(pageOf([holding({ lot: unread })]))
    await open()
    assert.match(page.id('live-lot-protection').text, /When Schwab was last read, Dec 23, 10:42 AM ET, a stop rested there at \$598\.16\. Check at Schwab/)
    assert.doesNotMatch(page.id('live-lot-protection').text, /also works while|No stop is working/)
    assert.match(page.id('live-lot-orders').text, /Last known Working/)
    assert.equal(logic.protection(unread).tone, '')
    assert.equal(logic.protection({ ...LOT, protected: false }).tone, 'bad', 'read just now and still not sure: that is a danger')
    assert.match(logic.protection({ ...partly, protected: false, remaining: 8 }).text, /covers only 3 of 8 shares/)
  })

  test('r3 H2: shares that can still be bought stand beside the held ones, and the take-over says so in the words of the backend', async () => {
    serve(pageOf([holding({ sentence: 'Managing 3 SPY.', lot: partly })]))
    await open()
    assert.match(page.id('live-lot-can-fill').text, /of 8 ordered\. 5 shares can still be bought/)
    await page.press('Stop…')
    for (const part of ['live-run-stop', 'live-lot-settle']) assert.match(page.id(part).text, /5 more can still be bought without one: cancel that buy at Schwab/)
  })

  const LEFT = { lot: 'll_' + '7'.repeat(32), symbol: 'SPY', quantity: 8, text: 'SPY is yours now: automation could not sell it before the close.', hand_over_text: 'HAND OVER SPY' }
  const gaveUp = { ...LOT, id: LEFT.lot, state: 'handed_over', protected: false, exit_reason: 'not sold before the close' }

  test('r3 H3: a position that automation gave up on is not called taken over by the owner', async () => {
    serve(pageOf([observing({ lots: [gaveUp] })]))
    await open()
    assert.match(page.id('live-lots').text, /not sold before the close/)
    assert.doesNotMatch(page.id('live-lots').text, /you took it over/)
    page.close()
    serve(pageOf([observing({ lots: [{ ...gaveUp, exit_reason: null }] })]))
    await open()
    assert.match(page.id('live-lots').text, /you took it over/)
  })

  test('r3 M2: a position that was left behind has its words at its alert, once, also under a stopped run', async () => {
    for (const [state, alerts] of [['running', [{ level: 'danger', text: LEFT.text, action: 'Look at Schwab.' }]], ['stopped', []]]) {
      let now = pageOf([observing({ state, alerts, left_behind: [LEFT] })])
      serve(() => now, { '/settle': () => { now = pageOf(state === 'stopped' ? [] : [observing()]); return observing({ state, left_behind: [] }) } })
      await open()
      assert.equal(page.id('live-run-alerts').text.split(LEFT.text).length, 2, 'the alert stands there once')
      assert.equal(page.button('End this alert').disabled, true)
      await page.type('Type “HAND OVER SPY”', 'hand over spy')
      await page.press('End this alert')
      assert.deepEqual(bodies.at(-1), ['/lots/' + LEFT.lot + '/settle', { typed: 'hand over spy' }])
      assert.equal(page.has('live-left-behind'), false)
      assert.match(page.id('live-answer').text, /You look after SPY now\. The alert has ended/)
      page.close()
    }
    assert.equal(logic.withRun(pageOf(), observing({ state: 'stopped', left_behind: [LEFT] })).runs.length, 1, 'its run stays on the page')
  })

  test('two real answers of the backend read as they should: partly bought, and given up before the close', async () => {
    const { partly_bought, given_up, execution_at_given_up } = JSON.parse(readFileSync(new URL('./liveAutomation.answers.json', import.meta.url), 'utf8'))
    serve(() => partly_bought)
    await open()
    assert.match(page.id('live-run').text, /Managing 3 SPY\./)
    assert.match(page.id('live-lot').text, /of 8 ordered\. 5 shares can still be bought\./)
    await page.press('Stop…')
    assert.match(page.id('live-run-stop').text, /A stop for 3 shares rests at Schwab at \$598\.16\. 5 more shares can still be bought, without a stop\./)
    page.close()

    const [left] = given_up.runs[0].left_behind
    assert.equal(execution_at_given_up.automation.alerts[0].text, left.text, 'the bar and the page say the same')
    serve(() => given_up)
    await open()
    assert.equal(page.id('live-run-alerts').text.split(left.text).length, 2, 'the alert stands there once')
    assert.equal(page.button('End this alert').disabled, true)
    assert.match(page.id('live-lots').text, /not sold before the close/)
    assert.doesNotMatch(page.id('live-lots').text, /you took it over/)
    page.close()
  })

  test('r3 M1: with a closed lock of a sale nothing says that automation can sell', async () => {
    for (const can_sell of [false, undefined]) {
      let now = pageOf([holding({ can_sell })])
      serve(() => now, { '/off': () => { now = pageOf([holding({ can_sell, state: 'paused' })]); return now } })
      await open()
      await page.press('Stop…')
      await page.press('live-automation-off')
      for (const part of ['live-automation-intro', 'live-answer', 'live-run-stop']) {
        assert.match(page.id(part).text, /cannot sell it now|It cannot sell now/, part)
        assert.doesNotMatch(page.id(part).text, /can still sell|sells by its rules|still sold by its rules/, part)
      }
      page.close()
    }
    const both = logic.standing([holding(), holding({ can_sell: false, lot: { ...LOT, symbol: 'QQQ' } })])
    assert.match(both.buys, /still manages SPY and can still sell it\. It still manages QQQ but cannot sell it now\./)
  })

  test('r3 L4: after Stop with a take-over it says what is the owner’s now, and nothing of the kind when it was sold before', async () => {
    for (const [handed_over, says] of [[{ symbol: 'SPY' }, /^The run is stopped\. SPY is yours now\. Nothing was sold\. A stop for 3 shares.*cancel that buy at Schwab\.$/], [undefined, /^The run is stopped\. Stopping sold nothing\.$/]]) {
      let now = pageOf([holding({ lot: partly })])
      serve(() => now, { '/stop': () => { now = pageOf([]); return { ...observing({ state: 'stopped' }), handed_over } } })
      await open()
      await page.press('Stop…')
      page.field('I take it over').fire('change')
      await page.press('Stop the run')
      assert.match(page.id('live-answer').text, says)
      page.close()
    }
  })

  test('r3 L5: when every bought share is sold, nothing names the ordered ones as held', async () => {
    const lot = { ...LOT, bought: 3, remaining: 0, can_still_fill: 5, protected: false, orders: [{ ...LOT.orders[0], state: 'partial', filled: '3' }, { ...LOT.orders[1], state: 'filled', quantity: 3, filled: '3' }] }
    serve(pageOf([{ ...ARMED, lot }]))
    await open()
    assert.equal(page.id('live-run-sentence').text, 'Holds no SPY now. 5 shares can still be bought.')
    assert.match(page.id('live-lot-protection').text, /No shares are held/)
    await page.press('Stop…')
    assert.match(page.id('live-run-stop').text, /It holds no SPY now\. 5 shares can still be bought/)
    assert.doesNotMatch(page.text(), /Managing 8 SPY|the 0 SPY/)
    assert.equal(logic.runSentence({ ...ARMED, lot: opening() }), ARMED.sentence, 'a buy that has not filled is not sold out')
  })

  test('r3 L2: on a phone every cell of the two tables names itself, and room is left for the chat button', async () => {
    const source = readFileSync(new URL('./components/LiveAutomationRun.vue', import.meta.url), 'utf8'), css = readFileSync(new URL('./components/LiveAutomation.vue', import.meta.url), 'utf8')
    for (const id of ['live-lot-orders', 'live-lots']) {
      const table = source.slice(source.indexOf(`<div class="table-scroll auto-stack"><table class="live-table" data-testid="${id}"`)).split('</table>')[0]
      const cells = table.slice(table.indexOf('<tbody>')).match(/<td[^>]*>/g)
      assert.equal(cells.length, 4, id)
      for (const cell of cells) assert.match(cell, /data-label=|auto-main/)
    }
    assert.match(css, /@media \(max-width:480px\) \{\s*\.auto-stack thead/)
    assert.ok(Number(css.match(/\.live-accounts \{ padding-bottom:(\d+)px/)[1]) >= 56 + 22)
  })

  test('r3 L7: the page says Bullward, never backend', async () => {
    serve(pageOf([observing({ locks: OPEN, can_arm: false })]))
    await open()
    await page.press('Arm…')
    await page.press('live-run-arm-now')
    assert.match(page.id('live-run-arm-why').text, /Bullward does not allow arming right now/)
    assert.doesNotMatch(page.text(), /backend/i)
    for (const file of ['LiveAutomation', 'LiveAutomationRun', 'LiveAutomationSetup', 'LiveAutomationJobs']) {
      const template = readFileSync(new URL(`./components/${file}.vue`, import.meta.url), 'utf8').split('\n<template>')[1].split('</template>\n\n<style>')[0].replace(/<!--.*?-->/gs, '')
      assert.doesNotMatch(template, /backend|\.env\b|BULLWARD_/i, file)
    }
  })

  test('it keeps its own storage keys and asks no paper route', async () => {
    const { calls } = serve(pageOf([ARMED]))
    await open()
    assert.deepEqual([...new Set(calls)], ['GET /api/live/automation'])
  })
})
