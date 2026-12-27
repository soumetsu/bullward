/** The Analyzer's holdings check: its words, and the mounted page against a fake backend. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { aiProblem, firstToCheck, share, whole } from './holdingsCheck.js'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'

test('the first portfolio to check holds something and is not automated', () => {
  const empty = { id: 'empty', positions: [] }, run = { id: 'run', positions: [{}], automation: { state: 'running' } }
  const own = { id: 'own', positions: [{}], automation: null }, second = { id: 'second', positions: [{}] }
  assert.equal(firstToCheck([empty, run, own, second]), 'own')
  assert.equal(firstToCheck([empty, run, own, second], 'second'), 'second', 'the portfolio chosen elsewhere, when it fits')
  assert.equal(firstToCheck([empty, run, own], 'run'), 'own')
  assert.equal(firstToCheck([empty, run], 'empty'), 'run')
  assert.equal(firstToCheck([empty]), 'empty')
  assert.equal(firstToCheck([]), '')
})

test('shares and changes are short, and missing ones are a dash', () => {
  assert.deepEqual([share(12.54), share(0), share(null)], ['12.5%', '0%', '—'])
  assert.deepEqual([whole(12.6), whole(-0.2), whole(-51.4), whole(undefined), whole(1234)], ['+13%', '0%', '-51%', '—', '+1,234%'])
})

test('every failure of the explanation has words, and success has none', () => {
  for (const code of ['no_api_key', 'timeout', 'spend_cap', 'invalid_reply', 'model_error']) assert.match(aiProblem(code), /explanation/)
  assert.equal(aiProblem(null), '')
  assert.equal(aiProblem('nothing_to_explain'), '')
})

const FACTS = { return_3m_pct: 4.4, return_1y_pct: -12.2, relative_1y_pct: -30.4 }
const checked = changes => ({ account: 'Mine', automated: false, through: Date.parse('2026-12-24T18:00:00Z'), message: '',
  totals: { value: 12345.6, positions: 2, gain: { percent: 10, amount: 1000, cost: 10000, counted: 2, holdings: 2 }, cash_pct: 5, largest_pct: 60.04, top5_pct: 95,
    equal_positions: 1.8, by_status: { review: { count: 1, weight: 60 }, watch: { count: 0, weight: 0 }, ok: { count: 0, weight: 0 }, unknown: { count: 1, weight: 35 } } },
  holdings: [
    { symbol: 'AAPL', kind: 'stock', quantity: 5, status: 'review', reasons: ['Reason one.', 'Reason two.'], note: 'A word about it.', weight: 60.04, gain: -40.4, facts: FACTS },
    { symbol: 'AAPL270115C00200000', kind: 'option', quantity: 1, status: 'unknown', reasons: ['Options are not part of this check.'], note: '', weight: 35, gain: 5, facts: null }],
  summary: 'In short.', ai: { model: 'gpt-test', error: null }, notes: ['Uses closing prices through Dec 24.'], ...changes })
const MINE = { id: 'mine', name: 'Mine', symbol: 'AAPL', value: 1, positions: [{}] }, RUN = { id: 'run', name: 'Run', symbol: 'SPY', value: 1, positions: [{}], automation: { state: 'running', tickers: ['SPY'] } }

describe('the holdings check on PAPER', () => {
  let kit, HoldingsCheck, page, picked
  before(async () => { kit = await start('/?source=analyzer'); HoldingsCheck = await kit.component('HoldingsCheck') })
  afterEach(closeAll)
  after(() => kit.stop())
  async function open(answer, props = { portfolios: [RUN, MINE], portfolio: RUN }) {
    picked = []
    const fake = backend(answer)
    page = mount(HoldingsCheck, { ...props, onAnalyze: symbol => picked.push(symbol) })
    await settle()
    return fake
  }

  test('nothing is asked before the press, and then every holding shows why', async () => {
    const sent = []
    const { calls } = await open((method, path, body) => { sent.push(body); return checked() })
    assert.deepEqual(calls, [])
    await page.press('holdings-run')
    assert.deepEqual([calls, sent], [['POST /api/analyze/holdings'], [{ portfolio_id: 'mine' }]])
    assert.match(page.id('holdings-totals').text, /\$12,345\.60.*\+10\.00% \(\+\$1,000\.00\).*60%.*1\.8 equal positions/)
    assert.match(page.text(), /1 · Review first/)
    assert.doesNotMatch(page.text(), /\b0 · /)
    assert.match(page.id('holdings-summary').text, /written by OpenAI \(gpt-test\).*In short\./)
    assert.match(page.id('holdings-table').text, /AAPL ?Review first ?60% ?-40% ?\+4% ?-12% ?-30 pts ?Reason one\. Reason two\. ?A word about it\./)
    assert.match(page.id('holdings-table').text, /AAPL \$200 Call · Jan 15, 2027.*Options are not part of this check\.$/, 'no analysis button for an option')
    await page.press('Full analysis')
    assert.deepEqual(picked, ['AAPL'])
  })

  test('an automated portfolio says that its automation manages it, and another choice drops the old result', async () => {
    await open(() => checked())
    await page.press('holdings-run')
    assert.ok(page.has('holdings-table'))
    page.id('portfolio-switcher').set('run')
    await settle()
    assert.equal(page.has('holdings-table'), false)
    assert.match(page.id('holdings-automated').text, /Automation trades this portfolio/)
  })

  test('without the explanation the check still shows, and says why', async () => {
    await open(() => checked({ summary: '', ai: { model: null, error: 'spend_cap' } }))
    await page.press('holdings-run')
    assert.match(page.id('holdings-ai-problem').text, /daily AI budget is used up/)
    assert.ok(page.has('holdings-table'))
  })

  test('a cancelled check cannot come back, and a failed one can be tried again', async () => {
    let answer = HOLD
    const { release } = await open(() => answer)
    await page.press('holdings-run')
    assert.match(page.text(), /can take up to a minute/)
    await page.press('Cancel')
    await release(checked())
    assert.equal(page.has('holdings-table'), false)
    answer = DOWN
    await page.press('holdings-run')
    assert.match(page.text(), /Backend unavailable/)
    answer = fail(429, 'Too many analyses are running. Retry in a few seconds.')
    await page.press('holdings-run')
    assert.match(page.text(), /Too many analyses/)
    answer = checked({ totals: null, holdings: [], message: 'This account holds nothing to check.' })
    await page.press('holdings-run')
    assert.equal(page.id('holdings-message').text, 'This account holds nothing to check.')
    assert.doesNotMatch(page.text(), /Too many analyses/)
  })

  test('portfolios that arrive later are chosen, and a removed one is left', async () => {
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')], shown = reactive({ portfolios: [] }), sent = []
    backend((method, path, body) => { sent.push(body.portfolio_id); return checked() })
    page = mount({ render: () => h(HoldingsCheck, shown) })
    await settle()
    assert.equal(page.id('holdings-run').disabled, true)
    shown.portfolios = [MINE, RUN]
    await settle()
    await page.press('holdings-run')
    shown.portfolios = [RUN]
    await settle()
    assert.equal(page.has('holdings-table'), false)
    await page.press('holdings-run')
    assert.deepEqual(sent, ['mine', 'run'])
  })
})

describe('the holdings check on LIVE', () => {
  let kit, HoldingsCheck, page
  const A = 'lv_' + 'a'.repeat(32), B = 'lv_' + 'b'.repeat(32)
  const list = (...ids) => ({ accounts: ids.map(id => ({ id, name: id.slice(0, 4), status: 'active' })).concat({ id: 'lv_' + 'c'.repeat(32), name: 'old', status: 'archived' }), providers: [] })
  before(async () => { kit = await start('/?env=live&source=analyzer'); HoldingsCheck = await kit.component('HoldingsCheck') })
  afterEach(closeAll)
  after(() => kit.stop())

  test('all LIVE accounts, or one, and never a paper portfolio', async () => {
    const sent = []
    const { calls } = backend((method, path, body) => path === '/api/live/accounts' ? list(A, B) : (sent.push(body), checked()))
    page = mount(HoldingsCheck, { portfolios: [MINE], portfolio: MINE })
    await settle()
    assert.deepEqual(page.id('holdings-account').options, ['All LIVE accounts', 'lv_a', 'lv_b'], 'no archived one')
    await page.press('holdings-run')
    page.id('holdings-account').set(B)
    await settle()
    await page.press('holdings-run')
    assert.deepEqual(sent, [{ account: 'all' }, { account: B }])
    assert.deepEqual([...new Set(calls)], ['GET /api/live/accounts', 'POST /api/live/analyze/holdings'])
  })

  test('without an account there is nothing to press, and a failed list can be read again', async () => {
    let answer = DOWN
    backend(() => answer)
    page = mount(HoldingsCheck, {})
    await settle()
    assert.match(page.text(), /Backend unavailable/)
    answer = list()
    await page.press('Retry')
    assert.match(page.text(), /No LIVE account yet/)
    assert.equal(page.id('holdings-run').disabled, true)
  })
})

describe('the Trade Analyzer with both views', () => {
  let kit, Analyzer
  before(async () => { kit = await start('/?source=analyzer'); Analyzer = await kit.component('Analyzer') })
  afterEach(closeAll)
  after(() => kit.stop())

  test('"Full analysis" fills in the form for the long run and starts nothing', async () => {
    const { calls } = backend((method, path) => path === '/api/analyze/holdings' ? checked() : { reasons: [] })
    const page = mount(Analyzer, { portfolios: [MINE], portfolio: MINE, preferredHorizon: 'swing' })
    await settle()
    assert.deepEqual(page.pressed().slice(0, 1), ['One trade idea'])
    assert.equal(page.has('holdings-check'), false)
    await page.press('My holdings')
    await page.press('holdings-run')
    await page.press('Full analysis')
    assert.ok(page.pressed().includes('One trade idea'))
    assert.ok(page.pressed().some(name => name.startsWith('Long-term')), page.pressed().join(' | '))
    assert.equal(page.has('holdings-table'), true, 'the check is still there behind the form')
    assert.deepEqual(calls.filter(call => call.startsWith('POST')), ['POST /api/analyze/holdings'])
  })
})
