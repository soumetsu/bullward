/** The option quote history section: its words and request bodies, and the mounted page against a fake backend. The fixture
 *  holds real answers of the backend for a synthetic market (no vendor data): `clean` has every quote, `gaps` lacks some. */
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { after, afterEach, before, describe, test } from 'node:test'
import {
  MAX_IMPORT_BYTES, comparisonView, contractsText, costRows, coverageRows, detailText, easternDay, emptyImport, emptyReplay, evidenceView, failureView, fillRows, firstRows,
  healthView, importBody, importProblem, importedText, labRunNote, metricRows, openRows, optionHistoryUrl, rangeNote, reasonText, recordedRange, recordedSymbols, rejectionRows,
  replayBody, replayProblem, sourceText,
} from './optionHistory.js'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'

const FIXTURE = JSON.parse(readFileSync(new URL('./optionHistory.fixture.json', import.meta.url)))
const CLEAN = FIXTURE.clean.result, GAPS = FIXTURE.gaps.result
const ready = changes => ({ ...emptyReplay(), start_date: '2026-12-16', end_date: '2026-12-21', symbols: ['NVDA', 'AMD'], ...changes })
const metric = (result, label) => metricRows(result).find(row => row.label === label).value

test('a replay is checked before it is sent, with the bounds of the backend', () => {
  const problem = changes => replayProblem(ready(changes), '2026-12-30')
  assert.equal(problem(), '')
  for (const [changes, words] of [[{ name: ' ' }, /Name/], [{ start_date: '' }, /first and last day/], [{ start_date: '2026-12-22' }, /on or before/], [{ end_date: '2026-12-31' }, /future/],
    [{ symbols: [] }, /ticker/], [{ source: 'lab_run' }, /Lab run/], [{ risk_pct: 5.1 }, /Risk per trade must be from 0.1 to 5/], [{ risk_pct: '' }, /Risk/],
    [{ commission_per_contract: 0 }, /Commission/], [{ slippage_per_share: 0 }, /Slippage/], [{ max_contracts: 1.5 }, /whole number/]]) assert.match(problem(changes), words)
  assert.equal(problem({ source: 'lab_run', run_id: 'run1', symbols: [] }), '')
})

test('the request has fractions, numbers and one kind of signal, and no field that the backend refuses', () => {
  const body = replayBody('p', ready({ risk_pct: '2.5', max_contracts: '10', name: ' Mine ' }))
  assert.deepEqual([body.risk_pct, body.max_position_pct, body.max_contracts, body.name, body.profile_id], [0.025, 0.25, 10, 'Mine', 'p'])
  assert.deepEqual(body.signals, { kind: 'cached', symbols: ['NVDA', 'AMD'], strategy: 'ema', interval: '1d' })
  assert.deepEqual(replayBody('p', ready({ source: 'lab_run', run_id: 'run1' })).signals, { kind: 'lab_run', run_id: 'run1' })
  // The saved request is what the backend made of a valid one: the same names, without the profile and the name.
  assert.deepEqual(Object.keys(body).filter(key => !['profile_id', 'name'].includes(key)).sort(), Object.keys(FIXTURE.clean.request).sort())
})

test('an import needs a file of a possible size, its origin and the licence', () => {
  const form = { ...emptyImport(), name: 'Vendor data', vendor: 'Example', license_ref: 'INV 1', license_confirmed: true }, file = { size: 10 }
  assert.equal(importProblem(form, file), '')
  assert.match(importProblem(form, null), /Choose a CSV/)
  assert.match(importProblem(form, { size: MAX_IMPORT_BYTES + 1 }), /25 MB/)
  assert.match(importProblem(form, { size: 0 }), /empty/)
  assert.match(importProblem({ ...form, vendor: ' ' }, file), /vendor/)
  assert.match(importProblem({ ...form, license_ref: 'x' }, file), /reference/)
  assert.match(importProblem({ ...form, license_confirmed: false }, file), /licence allows/)
  assert.deepEqual(importBody('p', form, 'a,b'), { profile_id: 'p', name: 'Vendor data', vendor: 'Example', license_ref: 'INV 1', license_confirmed: true, data: 'a,b' })
  assert.equal(importBody('p', { ...form, dataset_id: 'oh_1' }, '').dataset_id, 'oh_1')
  assert.match(importedText({ quotes: 1200, snapshots: 1, duplicates: 2, outside_session: 0, thinned_snapshots: 0, without_delta: 3, first_at: '2026-12-16T15:00:00Z', last_at: '2026-12-16T15:00:00Z' }),
    /^Stored 1,200 quotes in 1 snapshot, Dec 16, 10:00 AM ET to .*\. 2 repeated quotes skipped; 3 quotes without delta/)
})

test('coverage names the stored tickers, the range and each incomplete session', () => {
  assert.deepEqual(recordedSymbols(FIXTURE.coverage).sort(), ['AMD', 'META', 'NVDA'])
  assert.deepEqual(recordedRange(FIXTURE.coverage), { start: '2026-12-16', end: '2026-12-21' })
  const row = symbol => coverageRows(FIXTURE.coverage).find(item => item.symbol === symbol)
  assert.deepEqual([row('AMD').tone, row('NVDA').tone, row('SPY').tone, row('SPY').span], ['good', 'warn', 'bad', 'None yet'])
  assert.match(row('NVDA').missing, /^2026-12-17 \(49\/78\)$/)
  const range = { start: '2026-12-16', end: '2026-12-21' }
  assert.equal(rangeNote(range, '2026-12-16', '2026-12-21'), '')
  assert.match(rangeNote(range, '2026-12-01', '2026-12-17'), /will be rejected/)
  assert.match(rangeNote(range, '2026-11-01', '2026-11-17'), /Every signal/)
  assert.match(rangeNote(null, '', ''), /no quotes yet/)
  assert.equal(easternDay('2026-12-17T02:00:00Z'), '2026-12-16')
})

test('gaps come before profit, and no result is called more than research', () => {
  const gaps = evidenceView(GAPS)
  assert.deepEqual([gaps.label, gaps.tone, gaps.blockers.length, gaps.hidden], ['Incomplete data', 'bad', 4, 0])
  assert.ok(GAPS.metrics.net_pnl > 0)
  assert.match(gaps.note, /cannot count as evidence, whatever the profit/)
  assert.equal(evidenceView(CLEAN).label, 'Too short to judge')
  assert.equal(evidenceView({ ...CLEAN, benchmark: { status: 'below_targets' } }).tone, 'warn')
  const qualified = evidenceView({ ...CLEAN, evidence: { ...CLEAN.evidence, qualifies: true } })
  assert.match(qualified.label + qualified.note, /research screen.*not a promotion/)
  const unfit = evidenceView({ ...CLEAN, evidence: { ...CLEAN.evidence, disqualifiers: ['Submitted signals are chosen by hand, not by a repeatable rule.'] } })
  assert.deepEqual([unfit.label, unfit.tone], ['Not evidence', 'warn'])
  assert.match(unfit.note, /chosen by hand/)
  assert.equal(evidenceView({ ...GAPS, evidence: { ...GAPS.evidence, blocker_count: 140 } }).hidden, 136)
  assert.equal(evidenceView(null), null)
})

test('the result shows actual beside modeled, costs by leg, and the quote behind each fill', () => {
  assert.equal(metric(CLEAN, 'Net P&L'), '+$1,126.24')
  assert.equal(metric(CLEAN, 'Positions'), '4 (1 open)')
  assert.equal(metric({ ...CLEAN, benchmark: null }, 'SPY, same days'), '—')
  assert.deepEqual(comparisonView(CLEAN).rows.map(row => row.value), ['+$775.60', '+$874.09', '+$98.49', '-17.25%'])
  assert.match(comparisonView(CLEAN).note, /\$98\.49 better/)
  assert.match(comparisonView({ ...CLEAN, trades: [] }).note, /nothing to compare/)
  assert.deepEqual(costRows(CLEAN).map(row => row.role), ['long_entry', 'long_exit'])
  assert.ok(Math.abs(costRows(CLEAN).reduce((sum, row) => sum + row.total, 0) - CLEAN.metrics.total_costs) < 0.02)
  const fills = fillRows(CLEAN)
  assert.equal(fills.length, CLEAN.positions.length + CLEAN.trades.length)
  assert.deepEqual(fills.map(row => row.at), fills.map(row => row.at).sort())
  assert.ok(fills.every(row => row.quote_at < row.at && / × 50$/.test(row.ask)))
  assert.deepEqual(openRows(CLEAN).map(row => row.mark.date), ['2026-12-21'])
  assert.deepEqual(rejectionRows(GAPS).map(row => [row.count, row.data]), [[2, true], [1, false]])
  assert.deepEqual(firstRows([1, 2, 3], 2), { rows: [1, 2], more: 'Showing the first 2 of 3.' })
})

test('codes become words, unknown ones too, and ids are encoded', () => {
  assert.equal(reasonText('price_moved'), 'Price ran more than 5% above the decision')
  assert.equal(reasonText('some_new_code'), 'Some new code')
  assert.equal(reasonText('constructor'), 'Constructor')
  assert.equal(detailText('no_vertical_passed (spread_pct_too_wide)'), 'No vertical passed the entry checks (spread pct too wide)')
  assert.equal(healthView({ health: 'new_state' }).label, 'New state')
  assert.equal(contractsText(['NVDA270129C00100000', 'NVDA270129C00105000'], new Date('2026-12-30T12:00:00Z')), 'NVDA 01/29/2027 100C / 105C')
  assert.equal(contractsText(['odd']), 'odd')
  assert.equal(optionHistoryUrl('coverage', 'a b', { dataset_id: 'schwab', start_date: '' }), '/api/option-history/coverage?profile_id=a+b&dataset_id=schwab')
  assert.equal(sourceText({ signals: { kind: 'cached', strategy: 'ema', interval: '1d', symbols: ['SPY', 'QQQ'] } }), 'ema on 1d candles · SPY, QQQ')
  assert.match(labRunNote({ direction_basis: 'recomputed' }), /did not store call or put/)
  assert.deepEqual(failureView({ detail: { rows: [{ row: 2, reason: 'x' }] }, message: 'No.' }, 'Lost.'), { message: 'No.', rows: [{ row: 2, reason: 'x' }] })
  assert.equal(failureView({ code: 'backend_unavailable', message: 'Down' }, 'Lost.').message, 'Lost.')
})

describe('the mounted section', () => {
  let kit, OptionHistory, page
  before(async () => { kit = await start('/?source=automation-lab'); OptionHistory = await kit.component('OptionHistory') })
  afterEach(closeAll)
  after(() => kit.stop())
  const CANDLES = { strategies: ['ema', 'macd'], intervals: { '1d': { symbols: ['NVDA', 'AMD', 'SPY'].map(symbol => ({ symbol })) }, '15m': { symbols: [{ symbol: 'AMD' }] } } }
  const IMPORTED = { id: 'oh_' + 'a'.repeat(32), source: 'import', name: 'Vendor data', vendor: 'Example', license_ref: 'INV 1', quote_rows: 60, created_at: '2026-12-20T00:00:00Z' }
  // The chart needs a canvas, so the mounted results have one daily close: the points of the chart are checked above.
  const flat = replay => ({ ...replay, result: replay.result && { ...replay.result, daily: replay.result.daily.slice(0, 1) } })
  const LIST = FIXTURE.replays.replays
  const routes = (changes = {}) => (method, path, body) => {
    const name = method + ' ' + path.split('?')[0].replace('/api/option-history/', '')
    if (name in changes) return typeof changes[name] === 'function' ? changes[name](body, path) : changes[name]
    if (path === '/api/sim-lab/coverage') return CANDLES
    return { 'GET status': FIXTURE.status, 'GET coverage': FIXTURE.coverage, 'GET datasets': FIXTURE.datasets, 'GET lab-runs': FIXTURE.lab_runs, 'GET replays': { replays: LIST },
      ['GET replays/' + FIXTURE.gaps.id]: flat(FIXTURE.gaps), ['GET replays/' + FIXTURE.clean.id]: flat(FIXTURE.clean) }[name] ?? fail(404, 'Not Found')
  }
  const toggle = async on => { page.id('option-history').fire('toggle', { target: { open: on } }); await settle() }
  async function open(changes, props = { profile: { id: 'p' } }) {
    const fake = backend(routes(changes))
    page = mount(OptionHistory, props)
    await toggle(true)
    return fake
  }
  const pick = async (name, text = 'a,b') => { page.field('CSV file').fire('change', { target: { files: [{ name, size: text.length, text: async () => text }] } }); await settle() }

  test('a closed section says what it is and asks for nothing', async () => {
    const { calls } = backend(routes())
    page = mount(OptionHistory, { profile: { id: 'p' } })
    await settle()
    assert.deepEqual(calls, [])
    assert.match(page.text(), /^Option quote history and replay ?Test signals on recorded bid and ask quotes instead of modeled option prices\. PAPER only\.$/)
    assert.equal(page.has('oh-health'), false)
  })

  test('opened, it shows health, today, coverage and the newest replay with its missing data first', async () => {
    const { calls } = await open()
    assert.ok(calls.every(call => call.startsWith('GET ') && (call.includes('profile_id=p') || call.endsWith('/api/sim-lab/coverage'))))
    assert.match(page.id('oh-health').text, /Recording with gaps.*NVDA 18\/19.*Schwab rate limit reached/)
    assert.match(page.id('oh-coverage').text, /NVDA ?90\.\d+%.*2026-12-17 \(49\/78\)/)
    assert.match(page.id('oh-evidence').text, /Incomplete data.*recorded Schwab quotes.*No recorded quotes at the signal/)
    assert.match(page.id('oh-comparison').text, /At recorded quotes ?\+\$22\.75.*Modeled ?\+\$87\.74.*never count as evidence/)
    assert.match(page.id('oh-rejections').text, /3 filled, 3 rejected of 6.*missing data ?2/)
    assert.match(page.id('oh-trades').text, /NVDA .*Trim.*Stop/)
    assert.match(page.id('oh-fills').text, /Long leg, entry ?NVDA/)
    assert.ok(page.has('oh-open') && page.has('oh-costs'))
    await page.press('clean')
    assert.match(page.id('oh-evidence').text, /Too short to judge/)
  })

  test('a cached strategy is replayed on tickers with quotes and candles, and polled until it ends', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const sent = [], run = { ...FIXTURE.clean, id: 'or_new', name: 'Mine', status: 'running', result: null }
    let now = run
    const { calls } = await open({ 'POST replays': body => { sent.push(body); return run }, 'GET replays/or_new': () => flat(now), 'GET replays': () => ({ replays: now === run ? LIST : [{ ...LIST[1], id: 'or_new', name: 'Mine' }, ...LIST] }) })
    assert.equal(page.button('META').disabled, true)
    assert.deepEqual([page.field('First day').value, page.field('Last day').value], ['2026-12-16', '2026-12-21'])
    await page.type('Replay name', 'Mine')
    await page.type('Strategy', 'macd')
    await page.press('oh-launch')
    assert.deepEqual(sent[0].signals, { kind: 'cached', symbols: ['NVDA', 'AMD'], strategy: 'macd', interval: '1d' })
    assert.deepEqual([sent[0].profile_id, sent[0].dataset_id, sent[0].risk_pct], ['p', 'schwab', 0.02])
    assert.match(page.id('oh-result').text, /Mine ?Running/)
    const asked = () => calls.filter(call => call.includes('/replays/or_new')).length
    const before = asked()
    t.mock.timers.tick(2_000); await settle()
    assert.equal(asked(), before + 1)
    now = { ...FIXTURE.clean, id: 'or_new', name: 'Mine' }
    t.mock.timers.tick(2_000); await settle()
    assert.match(page.id('oh-result').text, /Mine ?Completed.*\+\$1,126\.24/)
    const done = calls.length
    t.mock.timers.tick(20_000); await settle()
    assert.equal(calls.length, done, 'nothing runs, so nothing is polled')
    await toggle(false)
    t.mock.timers.tick(200_000); await settle()
    assert.equal(calls.length, done, 'a closed section is silent')
  })

  test('a Lab run brings its dates, a warning when no quotes cover it, and only its id is sent', async () => {
    const sent = [], runs = [{ ...FIXTURE.lab_runs.runs[0], start_date: '2026-10-01', end_date: '2026-10-02', direction_basis: 'recomputed' }]
    await open({ 'GET lab-runs': { runs }, 'POST replays': body => { sent.push(body); return fail(409, 'Two replays are already running. Wait for one to finish.') } })
    await page.press('Existing Lab run')
    await page.press('oh-launch')
    assert.match(page.id('oh-replay-form').text, /Choose a Lab run\./)
    assert.equal(sent.length, 0)
    await page.type('Lab run', 'run1')
    assert.match(page.id('oh-replay-form').text, /did not store call or put/)
    assert.match(page.id('oh-range-note').text, /Every signal in the chosen dates would be rejected/)
    await page.press('oh-launch')
    assert.deepEqual([sent[0].signals, sent[0].start_date], [{ kind: 'lab_run', run_id: 'run1' }, '2026-10-01'])
    assert.match(page.id('oh-replay-form').text, /Two replays are already running/)
    assert.equal(page.id('oh-launch').disabled, false)
  })

  test('a file is imported with its licence, its bad rows are named, and its dataset is used next', async () => {
    const sent = []
    let answer = fail(422, { message: 'Nothing was imported: 1 invalid row(s).', rows: [{ row: 7, reason: 'bid is missing.' }] }), datasets = FIXTURE.datasets
    const { calls } = await open({ 'POST imports': body => { sent.push(body); return answer }, 'GET datasets': () => datasets })
    await page.press('Import file')
    assert.match(page.id('oh-import').text, /Choose a CSV file/)
    await pick('quotes.csv', 'h\n1')
    for (const [name, value] of [['Dataset name', 'Vendor data'], ['Vendor', 'Example'], ['Licence', 'INV 1']]) await page.type(name, value)
    await page.press('Import file')
    assert.match(page.id('oh-import').text, /Confirm that your licence/)
    assert.equal(sent.length, 0)
    page.field('My licence').check(); await settle()
    await page.press('Import file')
    assert.match(page.id('oh-import-rows').text, /Row 7 ?bid is missing\./)
    assert.equal(page.field('Vendor').value, 'Example', 'a refused file keeps the form')
    answer = { dataset_id: IMPORTED.id, snapshots: 2, quotes: 60, duplicates: 0, outside_session: 0, thinned_snapshots: 0, without_delta: 0, first_at: '2026-12-16T15:00:00Z', last_at: '2026-12-16T15:05:00Z' }
    datasets = { ...datasets, datasets: [...datasets.datasets, IMPORTED] }
    await page.press('Import file')
    assert.deepEqual(sent[1], { profile_id: 'p', name: 'Vendor data', vendor: 'Example', license_ref: 'INV 1', license_confirmed: true, data: 'h\n1' })
    assert.match(page.id('oh-import').text, /Stored 60 quotes in 2 snapshots/)
    assert.equal(page.has('oh-import-rows'), false)
    assert.equal(page.field('Dataset').value, IMPORTED.id)
    assert.match(calls.at(-1), new RegExp('coverage\\?profile_id=p&dataset_id=' + IMPORTED.id))
    await page.type('Add to', IMPORTED.id)
    assert.deepEqual([page.field('Vendor').value, page.field('Vendor').disabled], ['Example', true])
  })

  test('a write without an answer does not invite a second one', async () => {
    const { calls } = await open({ 'POST replays': DOWN, 'POST imports': DOWN })
    await page.press('oh-launch')
    assert.match(page.id('oh-replay-form').text, /may have started\. Check the list/)
    assert.equal(calls.at(-1).split('?')[0], 'GET /api/option-history/replays')
    await pick('quotes.csv')
    for (const [name, value] of [['Dataset name', 'D'], ['Vendor', 'V'], ['Licence', 'INV 1']]) await page.type(name, value)
    page.field('My licence').check(); await settle()
    await page.press('Import file')
    assert.match(page.id('oh-import').text, /may have been stored\. Check the datasets/)
  })

  test('a delete needs two presses, and the recorder’s own dataset has none', async () => {
    const { calls } = await open({ 'GET datasets': { ...FIXTURE.datasets, datasets: [...FIXTURE.datasets.datasets, IMPORTED] }, ['DELETE datasets/' + IMPORTED.id]: { deleted: true }, ['DELETE replays/' + LIST[0].id]: { deleted: true } })
    const deletes = () => calls.filter(call => call.startsWith('DELETE'))
    await page.press('Delete')          // the import comes first on the page
    assert.equal(deletes().length, 0)
    await page.press('Confirm: delete its quotes')
    assert.deepEqual(deletes(), [`DELETE /api/option-history/datasets/${IMPORTED.id}?profile_id=p`])
    assert.equal(page.has('Confirm'), false)
    await page.press('Delete')
    await page.press('Confirm')
    assert.match(deletes()[1], new RegExp('/replays/' + LIST[0].id))
    assert.equal(page.has('oh-result'), false)
  })

  test('a failed read says so and keeps the last answer', async () => {
    let status = FIXTURE.status
    await open({ 'GET status': () => status, 'GET replays': fail(401, 'Sign in to this profile.') })
    assert.match(page.id('oh-replays').text, /Sign in to this profile/)
    assert.doesNotMatch(page.id('oh-replays').text, /No replays yet/)
    status = DOWN
    await page.press('Refresh')
    assert.match(page.id('oh-health').text, /Backend unavailable.*from the last answer\. ?Recording with gaps/)
  })

  test('another profile starts empty, and a late answer for the first one is dropped', async () => {
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')], shown = reactive({ profile: { id: 'p' } })
    const { release } = backend((method, path) => path.includes('profile_id=p&') || path.endsWith('profile_id=p') ? (path.includes('/replays?') ? HOLD : routes()(method, path))
      : path.includes('/replays?') ? { replays: [] } : routes()(method, path))
    page = mount({ render: () => h(OptionHistory, shown) })
    await toggle(true)
    shown.profile = { id: 'q' }
    await settle()
    await release({ replays: LIST })
    assert.match(page.id('oh-replays').text, /No replays yet/)
    assert.equal(page.has('oh-result'), false)
  })
})
