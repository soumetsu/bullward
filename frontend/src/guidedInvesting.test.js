/** The mounted Guided Investing page against a fake backend: what it leads with, what it offers and what it sends. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'
import { SYMBOLS, tierById } from './guided.js'

const PORTFOLIO = { id: 'b', name: 'Index', cash: '50000', automation: null }
const PLAN = { tier: 'growth', targets: tierById('growth').targets, status: 'active', drift_band_pct: 5, rebalance_cadence: 'quarterly', auto_deploy_cash: true, last_rebalanced_at: null, updated_at: '1' }
const each = value => Object.fromEntries(SYMBOLS.map(symbol => [symbol, typeof value === 'function' ? value(symbol) : value]))
const NOTHING = { plan: null, check: null, cash: '50000', holdings: each(0), other_holdings: [], quotes: each(null), drift: null, missing_prices: [], proposals: [], distributions: [] }
const position = symbol => ({ shares: 0, value: '0', current_pct: 0, target_pct: PLAN.targets[symbol], drift_pct: -PLAN.targets[symbol] })
const UNFUNDED = { ...NOTHING, plan: PLAN, check: { state: 'not_funded', needs_action: true, trigger: 'quarterly', buy_total: '49990', rebalance_due: true, next_rebalance_on: null, open_review: null },
  quotes: each({ price: '100', fresh: true }), drift: { positions: each(position) } }
const ON_TARGET = { ...UNFUNDED, plan: { ...PLAN, last_rebalanced_at: '2026-12-23T15:00:00+00:00' }, holdings: each(10),
  drift: { positions: each(symbol => ({ ...position(symbol), value: '1000', current_pct: PLAN.targets[symbol], drift_pct: 0 })) },
  check: { state: 'on_target', needs_action: false, trigger: null, buy_total: '0', rebalance_due: false, next_rebalance_on: '2027-03-23', open_review: null } }
const PAUSED = { ...ON_TARGET, plan: { ...ON_TARGET.plan, status: 'paused' }, check: { ...ON_TARGET.check, state: 'paused' } }
const PROPOSAL = { id: 'p1', status: 'proposed', trigger_reason: 'quarterly', needs_action: true, drift: { cash_after: '10' },
  trades: [{ symbol: 'VTI', side: 'buy', quantity: 300, estimated_price: '100', estimated_value: '30000' }, { symbol: 'BND', side: 'buy', quantity: 75, estimated_price: '100', estimated_value: '7500' }] }
const REVIEWED = { ...UNFUNDED, check: { ...UNFUNDED.check, open_review: 'p1' }, proposals: [PROPOSAL] }

describe('the Guided Investing page', () => {
  let kit, Guided, page, stored, sent, reads, shown
  before(async () => { kit = await start('/?source=guided'); Guided = await kit.component('GuidedInvesting') })
  afterEach(closeAll)
  after(() => kit.stop())

  /** `shown` holds the props: change them there. `stored` answers the reads: one overview, or a function of the portfolio's id. */
  async function open(overview, props = {}, writes = () => ({})) {
    const { h, reactive } = await import('vue')
    stored = overview
    sent = []
    reads = []
    const server = backend((method, path, body) => {
      const book = path.split('/')[4]
      if (method === 'GET') { reads.push(book); return typeof stored === 'function' ? stored(book) : stored }
      sent.push([method, path, body])
      return writes(method, path, body)
    })
    shown = reactive({ portfolio: PORTFOLIO, ...props })
    page = mount({ setup: () => () => h(Guided, shown) })
    await settle()
    return server
  }

  /** Opens the settings and tells whether Advanced inside them is open. */
  async function advancedOpen() {
    page.id('guided-settings').fire('toggle', { target: { open: true } })
    await settle()
    assert.equal(page.id('guided-form').folded, false)
    return !page.id('guided-drift-only').folded
  }

  test('without a plan it asks for a mix, with the drift limit folded away', async () => {
    await open(NOTHING, { preferredTier: 'growth' }, () => { stored = UNFUNDED; return PLAN })
    assert.match(page.text(), /Choose your mix/)
    assert.equal(page.id('guided-status').text, 'Not started')
    assert.match(page.id('guided-preferred-tier-note').text, /Growth/)
    assert.equal(page.id('guided-tier-selector').folded, false)
    assert.equal(page.id('guided-drift-only').folded, true)
    assert.equal(page.has('guided-allocation-table'), false)
    assert.equal(page.id('guided-save-btn').text, 'Start Growth plan')
    await page.press('guided-save-btn')
    assert.deepEqual(sent, [['PUT', '/api/guided/plan/b', { tier: 'growth', drift_band_pct: 5, rebalance_cadence: 'quarterly', auto_deploy_cash: true }]])
    assert.equal(page.id('guided-state').text, 'Not funded yet')
    assert.equal(page.id('guided-tier-selector').folded, true, 'the settings fold away once the plan runs')
  })

  test('an unfunded plan offers the first purchase and calls no fund off target', async () => {
    await open(UNFUNDED, {}, (method, path) => {
      if (path.endsWith('/propose')) { stored = REVIEWED; return PROPOSAL }
      stored = ON_TARGET
      return { orders: [{}, {}] }
    })
    assert.equal(page.id('guided-propose-btn').text, 'Review first purchase')
    assert.doesNotMatch(page.text(), /Outside band|-60/)
    await page.press('guided-propose-btn')
    assert.equal(page.id('guided-proposal-summary').text, 'First purchase · 2 buys')
    assert.equal(page.has('guided-propose-btn'), false, 'one main action at a time')
    assert.equal(page.id('guided-execute-btn').text, 'Place 2 paper orders')
    await page.press('guided-execute-btn')
    assert.deepEqual(sent.map(item => item[1]), ['/api/guided/plan/b/propose', '/api/guided/proposals/p1/execute'])
    assert.equal(page.id('guided-state').text, 'On target')
    assert.equal(page.id('guided-next').text, 'Mar 23, 2027')
    assert.equal(page.has('guided-propose-btn'), false, 'nothing to do, nothing to press')
  })

  test('orders wait for a current price, and a refused order keeps the review', async () => {
    const waiting = { ...REVIEWED, quotes: { ...UNFUNDED.quotes, BND: { price: '100', fresh: false } } }
    await open(waiting)
    assert.match(page.id('guided-stale').text, /current price for BND/)
    assert.equal(page.id('guided-execute-btn').disabled, true)
    await closeAll()
    await open(REVIEWED, {}, () => fail(409, 'VTI moved more than 1% since the review.'))
    await page.press('guided-execute-btn')
    assert.match(page.text(), /VTI moved more than 1% since the review\./)
    assert.equal(page.has('guided-proposal-table'), true)
  })

  test('changed settings hold back trades until they are saved or discarded', async () => {
    await open(UNFUNDED)
    assert.equal(page.id('guided-save-btn').disabled, true)
    page.id('guided-cadence').set('annual')
    await settle()
    assert.equal(page.id('guided-propose-btn').disabled, true)
    assert.equal(page.id('guided-save-btn').disabled, false)
    await page.press('Discard changes')
    assert.equal(page.id('guided-propose-btn').disabled, false)
    assert.equal(page.has('guided-unsaved'), false)
  })

  test('a plan changed in another window shows here, unless this window has changes of its own', async t => {
    t.mock.timers.enable({ apis: ['setInterval'] })
    const pass = async () => { t.mock.timers.tick(30_000); await settle() }
    const now = (rebalance_cadence, updated_at) => ({ ...UNFUNDED, plan: { ...PLAN, tier: 'moderate', rebalance_cadence, updated_at } })
    await open({ ...UNFUNDED, plan: { ...PLAN, updated_at: '1' } })
    assert.equal(page.id('guided-cadence').value, 'quarterly')
    stored = now('annual', '2')
    await pass()
    assert.equal(page.id('guided-status').text, 'Moderate · Active')
    assert.equal(page.id('guided-cadence').value, 'annual')
    assert.equal(page.has('guided-unsaved'), false, 'the change was not made here')
    page.id('guided-cadence').set('semiannual')
    await settle()
    stored = now('quarterly', '3')
    await pass()
    assert.equal(page.id('guided-cadence').value, 'semiannual', 'a choice made here is kept')
    assert.equal(page.has('guided-unsaved'), true)
  })

  test('Enter does not resume a paused plan, and changed settings are saved or discarded first', async () => {
    await open(PAUSED)
    assert.equal(page.has('guided-save-btn'), false)
    page.id('guided-form').fire('submit')
    await settle()
    assert.deepEqual(sent, [])
    page.id('guided-cadence').set('annual')
    await settle()
    assert.equal(page.has('guided-resume-btn'), false, 'only the form can send changed settings, so the browser checks them')
    assert.equal(page.id('guided-save-btn').text, 'Save and resume')
    await page.press('Discard changes')
    assert.equal(page.id('guided-cadence').value, 'quarterly')
    assert.equal(page.has('guided-resume-btn'), true)
    page.id('guided-cadence').set('annual')
    await settle()
    await page.press('guided-unsaved-save')
    assert.deepEqual(sent.map(item => item[2].rebalance_cadence), ['annual'])
  })

  test('another portfolio brings its own settings, with one read, also when its cash differs', async () => {
    const own = { ...PAUSED, plan: { ...PAUSED.plan, tier: 'conservative', drift_band_pct: 10, rebalance_cadence: 'annual', auto_deploy_cash: false } }
    await open(book => book === 'b' ? UNFUNDED : own)
    page.id('guided-cadence').set('semiannual')
    await settle()
    shown.portfolio = { ...PORTFOLIO, id: 'c', name: 'Other', cash: '25000' }
    await settle()
    assert.deepEqual(reads, ['b', 'c'])
    assert.equal(page.id('guided-status').text, 'Conservative · Paused')
    assert.equal(page.has('guided-unsaved'), false)
    assert.equal(page.id('guided-cadence').value, 'annual')
    await page.press('guided-resume-btn')
    assert.deepEqual(sent, [['PUT', '/api/guided/plan/c', { tier: 'conservative', drift_band_pct: 10, rebalance_cadence: 'annual', auto_deploy_cash: false }]])
    shown.portfolio = { ...shown.portfolio, cash: '26000' }
    await settle()
    assert.deepEqual(reads, ['b', 'c', 'c', 'c'], 'new cash is read again')
    assert.equal(await advancedOpen(), true)
    shown.portfolio = PORTFOLIO
    await settle()
    assert.equal(await advancedOpen(), false, 'a fold opened for one portfolio is closed for the next')
  })

  test('a plan started in another window shows here, and so do preferences that arrive late', async () => {
    await open(NOTHING)
    shown.preferredTier = 'aggressive'
    await settle()
    assert.equal(page.id('guided-save-btn').text, 'Start Aggressive plan')
    stored = { ...UNFUNDED, plan: { ...PLAN, rebalance_cadence: 'annual' } }
    shown.portfolio = { ...PORTFOLIO, cash: '50001' }
    await settle()
    assert.equal(page.has('guided-unsaved'), false)
    assert.equal(page.id('guided-cadence').value, 'annual')
    assert.equal(page.id('guided-propose-btn').disabled, false)
    await closeAll()
    await open(NOTHING)
    page.id('guided-cadence').set('annual')
    shown.preferredTier = 'aggressive'
    await settle()
    assert.equal(page.id('guided-cadence').value, 'annual', 'a choice already made is kept')
    assert.equal(page.id('guided-save-btn').text, 'Start Moderate plan')
  })

  test('the buttons wait until the page has read the result, and the answer stays with its portfolio', async () => {
    let asked = 0
    const server = await open(book => book === 'c' ? ON_TARGET : asked++ ? HOLD : REVIEWED, {}, () => ({ orders: [{}, {}] }))
    await page.press('guided-execute-btn')
    assert.equal(page.id('guided-execute-btn').disabled, true)
    await page.press('guided-execute-btn')
    assert.equal(sent.length, 1, 'one press, one order request')
    shown.portfolio = { ...PORTFOLIO, id: 'c', name: 'Other' }
    await settle()
    await server.release(REVIEWED)
    assert.equal(page.id('guided-state').text, 'On target')
    assert.doesNotMatch(page.text(), /Done\./)
    assert.equal(page.id('guided-pause-btn').disabled, false)
  })

  test('a page that could not load says so and recovers by itself', async t => {
    t.mock.timers.enable({ apis: ['setInterval'] })
    const server = await open(() => HOLD)
    t.mock.timers.tick(30_000)
    await settle()
    assert.deepEqual(reads, ['b'], 'the first read is left to finish')
    await server.release(fail(503, 'Backend unavailable.'))
    assert.match(page.text(), /Backend unavailable\. Retry/)
    stored = ON_TARGET
    t.mock.timers.tick(30_000)
    await settle()
    assert.equal(page.id('guided-state').text, 'On target')
    assert.doesNotMatch(page.text(), /Backend unavailable/)
  })

  test('nothing is read after the page is left', async t => {
    t.mock.timers.enable({ apis: ['setInterval'] })
    const server = await open(REVIEWED, {}, () => HOLD)
    page.id('guided-execute-btn').press()
    page.close()
    await server.release({ orders: [{}] })
    t.mock.timers.tick(90_000)
    await settle()
    assert.deepEqual(reads, ['b'])
  })

  test('settings away from the defaults open Advanced, and a paused plan can resume', async () => {
    await open(PAUSED)
    assert.equal(await advancedOpen(), false, 'usual settings stay folded')
    await closeAll()
    const plan = { ...PLAN, status: 'paused', drift_band_pct: 8, rebalance_cadence: 'drift_only' }
    await open({ ...PAUSED, plan, check: { ...PAUSED.check, next_rebalance_on: null } })
    assert.equal(await advancedOpen(), true)
    assert.equal(page.id('guided-status').text, 'Growth · Paused')
    assert.equal(page.has('guided-pause-btn'), false)
    assert.equal(page.has('guided-cadence'), false, 'no schedule to choose while the calendar is ignored')
    await page.press('guided-resume-btn')
    assert.deepEqual(sent[0][2], { tier: 'growth', drift_band_pct: 8, rebalance_cadence: 'drift_only', auto_deploy_cash: true })
  })

  test('a setting saved with Advanced folded is not hidden the next time', async () => {
    await open(UNFUNDED, {}, (method, path, body) => { stored = { ...UNFUNDED, plan: { ...PLAN, ...body, updated_at: '2' } }; return stored.plan })
    page.id('guided-drift-only').check()
    await settle()
    await page.press('guided-save-btn')
    assert.equal(sent[0][2].rebalance_cadence, 'drift_only')
    assert.equal(await advancedOpen(), true)
  })

  test('the calendar comes back as it was, but not from another portfolio', async () => {
    await open(book => ({ ...UNFUNDED, plan: { ...PLAN, rebalance_cadence: book === 'b' ? 'annual' : 'drift_only' } }))
    page.id('guided-drift-only').check()
    await settle()
    assert.equal(page.has('guided-cadence'), false)
    page.id('guided-drift-only').check(false)
    await settle()
    assert.equal(page.id('guided-cadence').value, 'annual')
    page.id('guided-drift-only').check()
    shown.portfolio = { ...PORTFOLIO, id: 'c', name: 'Other' }
    await settle()
    page.id('guided-drift-only').check(false)
    await settle()
    assert.equal(page.id('guided-cadence').value, 'quarterly')
  })

  test('running automation and LIVE are refused in words', async () => {
    await open(NOTHING, { portfolio: { ...PORTFOLIO, automation: { state: 'running' } } })
    assert.match(page.id('guided-automation-conflict').text, /Stop it in Paper Trade automation/)
    assert.equal(page.id('guided-save-btn').disabled, true)
    await closeAll()
    await open(NOTHING, { isLive: true })
    assert.match(page.id('guided-blocked').text, /paper-only/)
  })
})
