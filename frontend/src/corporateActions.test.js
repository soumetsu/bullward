/** The corporate actions section: its words and rows, and the mounted components against a fake backend. */
import assert from 'node:assert/strict'
import { after, afterEach, before, describe, test } from 'node:test'
import { DOWN, HOLD, backend, closeAll, fail, mount, settle, start } from './testkit/mount.mjs'
import {
  answerRows, claimDates, claimText, cleanSymbols, coverageRows, coverageUrls, dayBefore, draftProblem, emptyDraft, eventRows,
  eventsUrl, firstLines, gapNotes, importBody, importRows, listedSymbols, marketToday, massiveText, mergeCoverage, problemList,
  splitProblems, statusOf, timeText, unclear, withdrawUrl,
} from './corporateActions.js'

const P = '11111111-1111-4111-8111-111111111111', BATCH = 'b'.repeat(32)
const report = (more = {}) => ({ start: '2017-01-01', end: '2026-12-29', ready: true, errors: [], warnings: [], events: 40, coverage: [], latest: [],
  imports: [], massive: null, csv_columns: ['symbol', 'kind', 'ex_date'], ...more })
const gap = (symbol, kind, from, to) => `${symbol}: no verified ${kind} record for ${from} to ${to}.`

describe('words and rows', () => {
  test('symbols are cleaned, and more than 50 become several addresses', () => {
    assert.deepEqual(cleanSymbols([' spy', 'SPY', '', null, 'brk.b', 'A,B']), ['SPY', 'BRK.B'])
    assert.deepEqual(cleanSymbols(undefined), [])
    assert.deepEqual(listedSymbols('amzn, brk.b;  AMZN\nT'), ['AMZN', 'BRK.B', 'T'])
    assert.deepEqual(coverageUrls(P, [], '2017-01-01', ''), [])
    assert.deepEqual(coverageUrls(P, ['BRK/B', 'SPY'], '2017-01-01', '2026-12-29', '1d'),
      [`/api/corporate-actions/coverage?profile_id=${P}&symbols=BRK%2FB%2CSPY&start=2017-01-01&end=2026-12-29&interval=1d`])
    assert.doesNotMatch(coverageUrls(P, ['SPY'], '', undefined)[0], /start|end/)
    const many = coverageUrls(P, Array.from({ length: 51 }, (_, index) => 'S' + index), '', '')
    assert.equal(many.length, 2)
    assert.match(many[1], /symbols=S50$/)
    assert.match(eventsUrl(P, 'BRK/B', true), /symbol=BRK%2FB&history=true&limit=500$/)
    assert.equal(withdrawUrl(P, BATCH), `/api/corporate-actions/import/${BATCH}?profile_id=${P}`)
  })

  test('several answers are ready only when each one says so', () => {
    const merged = mergeCoverage([report({ events: 2, coverage: [1] }), report({ ready: false, errors: ['x'], events: 3, coverage: [2] })])
    assert.equal(merged.ready, false)
    assert.deepEqual([merged.errors, merged.events, merged.coverage], [['x'], 5, [1, 2]])
    assert.equal(mergeCoverage([report({ ready: undefined })]).ready, false)
  })

  test('gaps become rows, every other problem stays readable', () => {
    const { gaps, other } = splitProblems([gap('AAPL', 'distribution', '2017-01-01', '2024-12-31'), gap('AAPL', 'split', '2017-01-01', '2024-12-31'),
      gap('BRK.B', 'split', '2020-01-01', '2020-02-01'), 'T: sources give different figures for the split of 2022-04-11.'])
    assert.deepEqual(gaps.map(row => [row.symbol, row.missing, row.from]), [['AAPL', 'Distributions and splits', '2017-01-01'], ['BRK.B', 'Splits', '2020-01-01']])
    assert.deepEqual(other, ['T: sources give different figures for the split of 2022-04-11.'])
    assert.deepEqual(splitProblems(undefined), { gaps: [], other: [] })
  })

  test('expected gaps are explained', () => {
    const rows = (...errors) => splitProblems(errors).gaps
    assert.match(gapNotes(rows(gap('SPY', 'split', '2026-12-30', '2026-12-30')), '2026-12-30', '2026-12-30').join(), /newest days may still be open/)
    assert.match(gapNotes(rows(gap('SPY', 'split', '2020-01-01', '2026-12-22')), '2024-12-31', '2026-12-30').join(), /past your last date/)
    assert.deepEqual(gapNotes(rows(gap('SPY', 'distribution', '2019-01-01', '2020-01-01')), '2024-12-31', '2026-12-30'), [])
  })

  test('only the server makes the closed line green', () => {
    assert.deepEqual(statusOf(report(), ['SPY']), { tone: 'ok', text: 'Complete · 40 distributions' })
    assert.equal(statusOf(report({ ready: false }), ['SPY']).text, 'Not complete')
    assert.equal(statusOf(report({ ready: false, errors: [gap('A', 'split', '2020-01-01', '2020-02-01'), 'odd'] }), ['A']).text, '1 gap · 1 to check')
    assert.equal(statusOf(report(), ['SPY'], 'down').tone, 'bad')
    assert.equal(statusOf(null, ['SPY']).tone, 'idle')
    assert.equal(statusOf(report(), []).text, 'No stocks chosen')
  })

  test('a source that never answered is named, and codes become words', () => {
    const rows = answerRows([{ source: 'issuer', dataset: 'nav:XLK', started_at: '2026-12-30T12:00:00Z', status: 'partial', detail: 'nav_not_current', published_at: null },
      { source: 'massive', dataset: 'split', started_at: 'x', status: 'partial', detail: 'unreadable_rows: AA,BB', published_at: null }])
    assert.deepEqual(rows.map(row => row.status), ['Partly read: the file does not reach the last trading day yet', 'No answer yet', 'Partly read: some rows could not be read (AA, BB)'])
    assert.deepEqual([rows[0].dataset, rows[0].at, rows[0].published, rows[2].at], ['XLK fund values (splits)', 'Dec 30, 2026, 7:00 AM ET', '—', '—'])
    assert.equal(answerRows([{ source: 'webull', dataset: 'T', status: 'error', detail: 'some_new_code' }])[1].status, 'Failed: some new code')
    assert.match(answerRows([{ source: 'issuer', dataset: 'distributions', status: 'ok', detail: 'rows_no_longer_listed: 1' }])[0].status, /no longer lists were retired \(1\)/)
    assert.match(massiveText(null), /at night only/)
    assert.equal(massiveText({ used: 1, allowed: 2, closed: null }), 'Massive tonight: 1 of 2 requests used.')
    assert.match(massiveText({ used: 2, allowed: 2, closed: 'throttled' }), /stopped until tomorrow night/)
    assert.equal(coverageRows([{ symbol: 'T', kind: 'split', source: 'csv', start_date: '2020-01-01', end_date: '2021-01-01', entitlement: 'user_attested' }])[0].basis, 'Declared complete in an import')
  })

  test('records keep the amount as paid', () => {
    const [cash, split, old] = eventRows([
      { kind: 'distribution', ex_date: '2024-03-15', cash: 1.594937, currency: 'USD', source: 'issuer', basis: 'as_paid' },
      { kind: 'split', ex_date: '2025-12-05', split_from: 1, split_to: 2, source: 'issuer', basis: 'as_paid' },
      { kind: 'distribution', ex_date: '2020-01-02', cash: .5, currency: 'CAD', source: 'massive', basis: 'unverified', superseded_at: '2026-12-30T12:00:00Z' }])
    assert.deepEqual([cash.amount, cash.notes, split.amount, old.amount, old.replaced], ['$1.594937', '', '2-for-1', '0.50 CAD', true])
    assert.match(old.notes, /^No longer used since .* · The source does not say/)
  })

  test('dates follow New York', () => {
    assert.equal(marketToday(Date.parse('2026-12-30T03:00:00Z')), '2026-12-29')
    assert.equal(dayBefore('2027-01-01'), '2026-12-31')
    assert.equal(timeText(null), '—')
    assert.deepEqual(claimDates('2017-01-01', '2026-12-30', '2026-12-30'), { start: '2017-01-01', end: '2026-12-29' })
    assert.deepEqual(claimDates('', '2024-05-01', '2026-12-30'), { start: '', end: '2024-05-01' })
  })

  test('a draft says what is missing, and claims nothing unless it was ticked', () => {
    const today = '2026-12-30', draft = { ...emptyDraft(), start: '2020-01-01', end: '2020-12-31', symbols: 'amzn' }
    assert.match(draftProblem(draft, today), /Choose a CSV/)
    draft.csv = 'x'
    assert.match(draftProblem(draft, today), /where the figures/)
    draft.origin = ' Company site '
    assert.equal(draftProblem(draft, today), '')
    assert.deepEqual(importBody(P, draft), { profile_id: P, csv: 'x', origin: 'Company site', dry_run: true })
    draft.complete = true
    assert.equal(draftProblem(draft, today), '')
    assert.match(draftProblem({ ...draft, distribution: false }, today), /distributions, splits or both/)
    assert.match(draftProblem({ ...draft, start: '' }, today), /first and the last/)
    assert.match(draftProblem({ ...draft, start: '2021-01-01' }, today), /must not be after/)
    assert.match(draftProblem({ ...draft, end: today }, today), /before today/)
    const body = importBody(P, draft, false)
    assert.deepEqual([body.coverage_kinds, body.coverage_symbols, body.dry_run], [['distribution'], ['AMZN'], false])
    assert.match(claimText(body, { symbols: ['AMZN', 'T'] }), /^Marks distributions complete for AMZN, T from 2020-01-01 to 2020-12-31\./)
    assert.equal(claimText(importBody(P, { ...draft, complete: false }), { symbols: ['T'] }), '')
  })

  test('failures: listed lines, one message, and no clear answer', () => {
    assert.deepEqual(problemList({ message: 'm', detail: { problems: ['Line 2: bad'] } }), ['Line 2: bad'])
    assert.deepEqual(problemList({ message: 'm', detail: { problems: [] } }), ['m'])
    assert.deepEqual([unclear({ status: 422 }), unclear({ status: 500 }), unclear({})], [false, true, true])
    assert.deepEqual(firstLines('\uFEFFa\r\nb\nc\n\n', 2), { lines: ['a', 'b'], more: 1 })
    assert.equal(importRows([{ batch_id: BATCH, status: 'withdrawn', withdrawn: 1 }])[0].text, 'Withdrawn · 1 record taken back')
  })
})

describe('the section', () => {
  let kit, CorporateActions, page
  before(async () => {
    kit = await start('/')
    CorporateActions = await kit.component('CorporateActions')
  })
  afterEach(closeAll)
  after(() => kit.stop())

  const CSV = 'symbol,kind,ex_date,cash_amount\nT,distribution,2020-01-09,0.52\n'
  const summary = more => ({ rows: 1, symbols: ['T'], added: 1, corrected: 0, unchanged: 0, conflicts: [], batch_id: null, dry_run: true, ...more })
  async function show(answer, more = {}) {
    const { h, reactive } = globalThis[Symbol.for('testkit:vue')]
    const shown = reactive({ profile: { id: P }, symbols: ['SPY', 'AAPL'], start: '2017-01-01', end: '2026-12-29', ...more })
    const bodies = [], heard = { changed: 0, lost: 0 }
    const fake = backend((method, path, body) => { if (body) bodies.push(body); return answer(method, path, body) })
    page = mount({ render: () => h(CorporateActions, { ...shown, onChanged: () => { heard.changed += 1 }, onSessionLost: () => { heard.lost += 1 } }) })
    await settle()
    return { ...fake, shown, bodies, heard }
  }
  const unfold = async () => { page.id('corporate-actions').fire('toggle', { target: { open: true } }); await settle() }
  const chooseFile = async (text = CSV, size = text.length) => {
    page.id('ca-file').fire('change', { target: { files: [{ size, text: async () => text }] } })
    await settle()
  }
  const lastly = calls => calls.at(-1)

  test('is closed at first, but its line already names the gaps', async () => {
    const { calls } = await show(() => report({ ready: false, errors: [gap('AAPL', 'distribution', '2017-01-01', '2024-12-30'), 'AAPL: doubt.'], warnings: ['SPY: note.'] }))
    assert.equal(page.id('ca-gaps').folded, true)
    assert.equal(page.id('ca-status').text, '1 gap · 1 to check')
    assert.deepEqual(calls, [`GET /api/corporate-actions/coverage?profile_id=${P}&symbols=SPY%2CAAPL&start=2017-01-01&end=2026-12-29&interval=1d`])
    assert.match(page.id('ca-gaps').text, /AAPL ?Distributions ?2017-01-01 ?2024-12-30/)
    assert.equal(page.id('ca-other').text, 'AAPL: doubt.')
    assert.match(page.id('ca-gaps').text, /The issuer's own list is used\. ?SPY: note\./)
  })

  test('another choice drops the old answer at once, and quick changes ask once', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const { calls, shown } = await show(() => report())
    assert.equal(page.id('ca-status').text, 'Complete · 40 distributions')
    shown.symbols = ['SPY', 'AAPL']
    await settle()
    assert.equal(page.id('ca-status').text, 'Complete · 40 distributions', 'the same stocks in a new list')
    shown.symbols = ['SPY', 'T']
    await settle()
    assert.equal(page.id('ca-status').text, 'Checking…')
    shown.end = '2025-12-31'
    await settle()
    t.mock.timers.tick(300)
    await settle()
    assert.equal(calls.length, 2)
    assert.match(calls[1], /symbols=SPY%2CT&start=2017-01-01&end=2025-12-31&interval=1d$/)
    shown.interval = '5m'
    await settle()
    t.mock.timers.tick(300)
    await settle()
    assert.match(calls[2], /&interval=5m$/)
    shown.symbols = []
    await settle()
    t.mock.timers.tick(300)
    await settle()
    assert.equal(calls.length, 3)
    assert.equal(page.id('ca-status').text, 'No stocks chosen')
  })

  test('an answer for an older choice is never shown', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const { shown, release } = await show(() => HOLD)
    shown.symbols = ['T']
    await settle()
    t.mock.timers.tick(300)
    await settle()
    await release(report({ events: 1 }))
    assert.equal(page.id('ca-status').text, 'Checking…')
    await release(report({ events: 7 }))
    assert.equal(page.id('ca-status').text, 'Complete · 7 distributions')
  })

  test('a failed read is never complete, and a refresh repairs it', async () => {
    let up = false
    await show(() => up ? report() : DOWN)
    assert.equal(page.id('ca-status').text, 'Coverage could not be read')
    assert.match(page.text(), /Backend unavailable/)
    up = true
    await page.press('Refresh')
    assert.equal(page.id('ca-status').text, 'Complete · 40 distributions')
    up = false
    await page.press('Refresh')
    assert.equal(page.id('ca-status').text, 'Coverage could not be read')
  })

  test('an ended sign-in is reported', async () => {
    const { heard } = await show(() => fail(401, 'Sign in again.'))
    assert.equal(heard.lost, 1)
    assert.match(page.text(), /Sign in again/)
  })

  test('sources and records, which are read only when they are looked at', async () => {
    const event = { kind: 'distribution', ex_date: '2024-03-15', cash: 1.594937, currency: 'USD', source: 'csv', origin: 'https://example.com/x', basis: 'as_paid' }
    const { calls } = await show((_, path) => path.includes('/events') ? { events: path.includes('AAPL') ? [] : [event] }
      : report({ coverage: [{ symbol: 'SPY', kind: 'distribution', source: 'issuer', start_date: '1993-01-29', end_date: '2026-12-29', entitlement: 'public_issuer_file', verified_at: '2026-12-30T12:00:00Z' }] }))
    await page.press('Sources')
    assert.match(page.id('ca-sources').text, /SPY ?Distributions ?1993-01-29 to 2026-12-29 ?State Street file ?Public issuer file/)
    assert.match(page.id('ca-sources').text, /Webull ?— ?No answer yet/)
    await page.press('Records')
    assert.equal(calls.length, 1, 'the section is closed')
    await unfold()
    assert.match(lastly(calls), /events\?profile_id=.*&symbol=SPY&history=false/)
    assert.match(page.id('ca-records').text, /2024-03-15 ?Distribution ?\$1\.594937 ?— ?CSV import ?https:\/\/example\.com\/x/)
    await page.type('Stock', 'AAPL')
    assert.match(page.id('ca-records').text, /No records for AAPL/)
    page.field('Show corrected').check()
    await settle()
    assert.match(lastly(calls), /symbol=AAPL&history=true/)
  })

  test('a file is checked first, and exactly what was checked is imported', async () => {
    const { calls, bodies, heard } = await show((method, _, body) => method === 'POST'
      ? summary(body.dry_run ? { conflicts: [{ symbol: 'T', ex_date: '2020-01-09', source: 'massive' }] } : { batch_id: BATCH, dry_run: false }) : report())
    await page.press('Import')
    assert.equal(page.button('Check file').disabled, true)
    await chooseFile()
    assert.match(page.id('ca-sample').text, /^symbol,kind,ex_date,cash_amount T,distribution/)
    await page.type('Where the figures come from', 'AT&T investor pages')
    page.id('ca-complete').check()
    await settle()
    assert.deepEqual([page.field('First complete date').value, page.field('Last complete date').value], ['2017-01-01', '2026-12-29'])
    await page.press('Check file')
    assert.deepEqual(bodies[0], { profile_id: P, csv: CSV, origin: 'AT&T investor pages', dry_run: true, coverage_start: '2017-01-01', coverage_end: '2026-12-29',
      coverage_symbols: [], coverage_kinds: ['distribution'] })
    assert.match(page.id('ca-preview').text, /1 row ?1 new ?0 corrected ?0 already stored/)
    assert.match(page.id('ca-preview').text, /Marks distributions complete for T from 2017-01-01 to 2026-12-29/)
    assert.match(page.id('ca-preview').text, /T 2020-01-09: Massive has a different figure/)
    assert.equal(heard.changed, 0)
    await page.press('Import file')
    assert.deepEqual(bodies[1], { ...bodies[0], dry_run: false })
    assert.match(page.text(), /Imported: 1 new, 0 corrected, 0 already stored\./)
    assert.equal(page.has('ca-preview'), false)
    assert.equal(heard.changed, 1)
    assert.match(lastly(calls), /^GET .*coverage/, 'the coverage is read again')
  })

  test('a changed form drops the check, also one still on its way', async () => {
    const { release, bodies } = await show(method => method === 'POST' ? HOLD : report())
    await page.press('Import')
    await chooseFile()
    await page.type('Where the figures come from', 'Somewhere')
    await page.press('Check file')
    await page.type('Where the figures come from', 'Somewhere else')
    await release(summary())
    assert.equal(page.has('ca-preview'), false)
    await page.press('Check file')
    await release(summary())
    assert.equal(page.has('ca-preview'), true)
    page.id('ca-complete').check()
    await settle()
    assert.equal(page.has('ca-preview'), false)
    assert.ok(bodies.every(body => body.dry_run), 'nothing was imported')
  })

  test('bad lines are listed, and unusable files are not sent', async () => {
    const { bodies } = await show(method => method === 'POST' ? fail(422, { message: 'The file was not imported.', problems: ['Line 2: the symbol is not valid.', 'Line 3: dates must be YYYY-MM-DD.'] }) : report())
    await page.press('Import')
    await page.type('Where the figures come from', 'Somewhere')
    await chooseFile(CSV, 1_000_001)
    assert.match(page.id('ca-problems').text, /under 1 MB/)
    await chooseFile('  \n')
    assert.match(page.id('ca-problems').text, /empty/)
    assert.equal(page.button('Check file').disabled, true)
    assert.equal(bodies.length, 0)
    await chooseFile()
    await page.press('Check file')
    assert.match(page.id('ca-problems').text, /Line 2: the symbol is not valid\. ?Line 3: dates/)
    assert.equal(page.has('ca-preview'), false)
  })

  test('an import without a clear answer is not called failed, and the list is read again', async () => {
    const { calls, heard } = await show((method, _, body) => method !== 'POST' ? report() : body.dry_run ? summary() : DOWN)
    await page.press('Import')
    await chooseFile()
    await page.type('Where the figures come from', 'Somewhere')
    await page.press('Check file')
    await page.press('Import file')
    assert.match(page.id('ca-problems').text, /may have been imported/)
    assert.equal(page.has('ca-preview'), false)
    assert.equal(heard.changed, 1)
    assert.match(lastly(calls), /^GET .*coverage/)
  })

  test('taking back an import needs a second press', async () => {
    const row = { batch_id: BATCH, origin: 'My file', imported_at: '2026-12-30T12:00:00Z', status: 'ok', added: 3, corrected: 1, withdrawn: 0 }
    let gone = false
    const { calls, heard } = await show(method => method === 'DELETE' ? (gone = true, { batch_id: BATCH, withdrawn: 4 })
      : report({ imports: [gone ? { ...row, status: 'withdrawn', withdrawn: 4 } : row] }))
    await page.press('Import')
    assert.match(page.id('ca-imports').text, /My file ?Dec 30, 2026, 7:00 AM ET · 3 new · 1 corrected/)
    await page.press('Withdraw')
    assert.match(page.id('ca-imports').text, /Older figures that it corrected do not come back/)
    await page.press('Keep it')
    assert.equal(calls.length, 1)
    await page.press('Withdraw')
    await page.press('ca-withdraw-confirm')
    assert.equal(calls[1], `DELETE /api/corporate-actions/import/${BATCH}?profile_id=${P}`)
    assert.match(page.text(), /4 records taken back/)
    assert.match(page.id('ca-imports').text, /Withdrawn · 4 records taken back/)
    assert.equal(page.has('ca-withdraw-confirm'), false)
    assert.equal(heard.changed, 1)
  })

  test('another profile starts clean', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const { shown } = await show(() => report({ imports: [{ batch_id: BATCH, origin: 'My file', imported_at: '', status: 'ok' }] }))
    await page.press('Import')
    await chooseFile()
    shown.profile = { id: P.replace('1', '2') }
    await settle()
    assert.equal(page.has('ca-sample'), false)
    assert.doesNotMatch(page.text(), /My file/)
  })
})
