import assert from 'node:assert/strict'
import { test } from 'node:test'
import { afterApplyFailure, afterFailure, appliedText, canApply, diffRows, diffTable, importCopy, importModes, movedText, totalsText } from './csvImport.js'

const empty = () => ({ added: [], modified: [], removed: [], rejected: [], unchanged: [] })
const held = (shares, basis, price, value) => ({ shares, basis, price, value })

test('each kind offers update, append and replace, and starts from the harmless ones', () => {
  for (const kind of ['holdings', 'portfolio', 'watchlist']) {
    assert.deepEqual(importModes(kind).map(item => [item.id, item.label]),
      [['update', 'Update'], ['append', 'Add new only'], ['replace', 'Replace']])
  }
  assert.throws(() => importModes('live'), /Unknown import/)
})

test('a watchlist import never talks about money, stocks you hold or cash', () => {
  const copy = importCopy('watchlist', 'Desk list')
  const texts = [copy.intro, copy.file, copy.confirm, ...importModes('watchlist').map(item => item.help)].join(' ')
  assert.doesNotMatch(texts, /money|cash|gain|loss|cost|hold|\$/i)
  assert.match(copy.confirm, /Desk list/)
})

test('a portfolio import says it is money moved, not a gain or loss', () => {
  assert.match(importCopy('portfolio', 'Main').intro, /recorded as money moved in or out, not as a gain or loss/)
})

test('the LIVE manual account keeps its own words', () => {
  assert.deepEqual(importCopy('holdings', 'IRA'), {
    intro: 'Stocks only. Cash and option contracts stay as they are. The preview changes nothing.',
    file: 'Holdings CSV', hint: '', confirm: 'Type “IRA” to replace its stocks',
  })
})

test('replace needs the exact name; the other modes do not', () => {
  const preview = { can_apply: true }
  assert.equal(canApply(preview, 'replace', '', 'Main'), false)
  assert.equal(canApply(preview, 'replace', 'main', 'Main'), false)
  assert.equal(canApply(preview, 'replace', 'Main ', 'Main'), false)
  assert.equal(canApply(preview, 'replace', 'Main', 'Main'), true)
  assert.equal(canApply(preview, 'update', '', 'Main'), true)
  assert.equal(canApply(preview, 'append', '', 'Main'), true)
})

test('nothing can be applied without a preview or against a blocker', () => {
  assert.equal(canApply(null, 'update', '', 'Main'), false)
  assert.equal(canApply({ can_apply: false }, 'replace', 'Main', 'Main'), false)
})

test('a 409 drops the preview, keeps the server text and asks for a new one', () => {
  const message = 'The portfolio changed since this preview. Preview the file again.'
  assert.deepEqual(afterFailure({ status: 409, message }), { sessionLost: false, dropPreview: true, message })
})

test('a wrong name or a lost connection keeps the preview, a lost session leaves the page', () => {
  assert.deepEqual(afterFailure({ status: 422, message: 'Type the name' }), { sessionLost: false, dropPreview: false, message: 'Type the name' })
  assert.deepEqual(afterFailure({ message: 'Failed to fetch' }), { sessionLost: false, dropPreview: false, message: 'Failed to fetch' })
  assert.equal(afterFailure({ status: 401, message: 'Sign in' }).sessionLost, true)
})

test('an import without a clear answer may have been applied', () => {
  for (const cause of [{ message: 'x' }, { status: 200, message: 'x' }, { status: 502, message: 'x' }]) {
    const { lost, dropPreview, message } = afterApplyFailure(cause)
    assert.deepEqual([lost, dropPreview], [true, true])
    assert.match(message, /may have been applied/)
  }
  assert.deepEqual(afterApplyFailure({ status: 422, message: 'Type the name' }), { sessionLost: false, dropPreview: false, message: 'Type the name', lost: false })
  assert.equal(afterApplyFailure({ status: 401, message: 'Sign in' }).sessionLost, true)
})

test('rows come in the order add, change, remove, skipped, no change', () => {
  const rows = { ...empty(), unchanged: [{ symbol: 'E' }], rejected: [{ symbol: 'D' }], added: [{ symbol: 'A' }], removed: [{ symbol: 'C' }], modified: [{ symbol: 'B' }] }
  assert.deepEqual(diffRows(rows).map(row => [row.symbol, row.label]),
    [['A', 'Add'], ['B', 'Change'], ['C', 'Remove'], ['D', 'Skipped'], ['E', 'No change']])
})

test('portfolio rows show before and after, the flow, the row number and where the price came from', () => {
  const rows = {
    added: [{ row: 2, symbol: 'NVDA', before: null, after: held(3, '300', '120', '360'), flow: '360', price_source: 'session mark' }],
    modified: [
      { row: 3, symbol: 'SPY', before: held(2, '90', '50', '100'), after: held(5, '240', '50', '250'), flow: '150', price_source: 'file price' },
      { row: 4, symbol: 'QQQ', before: held(1, '80', '90', '90'), after: held(1, '85', '90', '90'), flow: '0', price_source: 'import' },
    ],
    removed: [{ row: null, symbol: 'AMD', before: held(4, '400', '110', '440'), after: null, flow: '-440', price_source: 'stale mark 2026-12-18' }],
    rejected: [
      { row: 5, symbol: 'TSLA', before: held(1, '200', '210', '210'), after: held(9, '1', '1', '9'), price_source: 'file price', reason: 'TSLA has a working order. Cancel it or let it finish first.' },
      { row: 6, symbol: '', before: null, after: null, reason: 'Unexpected column count.' },
    ],
    unchanged: [{ row: 7, symbol: 'GLD', before: held(1, '10.004', '12', '12'), after: held(1, '10.004', '12', '12') }],
  }
  const table = diffTable('portfolio', rows)
  assert.deepEqual(table.columns, ['Stock', 'Shares', 'Cost', 'Money in or out'])
  // The panel is narrow: the action prints under the ticker and the note on a line of its own.
  assert.deepEqual(table.rows.map(row => [row.cells[0], row.label, ...row.cells.slice(1), row.note]), [
    ['NVDA', 'Add', '0 → 3', '— → $300.00', '+$360.00', 'Row 2 · At the latest market price'],
    ['SPY', 'Change', '2 → 5', '$90.00 → $240.00', '+$150.00', 'Row 3 · At the price in the file'],
    ['QQQ', 'Change', '1', '$80.00 → $85.00', 'None', 'Row 4 · Only the cost changes'],
    ['AMD', 'Remove', '4 → 0', '$400.00 → —', '-$440.00', 'At the market price of Dec 18, 2026'],
    ['TSLA', 'Skipped', '1', '$200.00', '—', 'Row 5 · TSLA has a working order. Cancel it or let it finish first.'],
    ['—', 'Skipped', '—', '—', '—', 'Row 6 · Unexpected column count.'],
    ['GLD', 'No change', '1', '$10.00', '—', 'Row 7'],
  ])
})

test('the LIVE table keeps its columns', () => {
  const table = diffTable('holdings', { ...empty(), modified: [{ row: 2, symbol: 'SPY', before: held('2', '90'), after: held('5', '240') }],
    removed: [{ row: null, symbol: 'AMD', before: held('4', '400'), after: null }],
    rejected: [{ row: 3, symbol: 'GLD', before: held('1', '10'), after: held('2', '20'), reason: 'Already held.' }] })
  assert.deepEqual(table.columns, ['Stock', 'Action', 'Shares now', 'Shares after', 'Cost now', 'Cost after', 'Note'])
  assert.deepEqual(table.rows.map(row => row.cells), [
    ['SPY', 'Change', '2', '5', '$90.00', '$240.00', 'Row 2'],
    ['AMD', 'Remove', '4', '0', '$400.00', '—', ''],
    ['GLD', 'Skipped', '1', '1', '$10.00', '$10.00', 'Row 3 · Already held.'],
  ])
  assert.ok(table.rows.every(row => row.label === '' && row.note === ''), 'nothing prints twice')
})

test('watchlist rows name the saved figures that change and print no amounts', () => {
  const figures = (shares, price, gain) => ({ symbol: 'SPY', shares, price, value: null, basis: null, gain })
  const table = diffTable('watchlist', { ...empty(),
    added: [{ row: 2, symbol: 'NVDA', before: null, after: figures(null, null, null) }],
    modified: [{ row: 3, symbol: 'SPY', before: figures('2', '50', '10'), after: figures('3', '55.00', '10.0') }] })
  assert.deepEqual(table.columns, ['Ticker', 'Action', 'Shares', 'Note'])
  assert.deepEqual(table.rows.map(row => row.cells), [
    ['NVDA', 'Add', '—', 'Row 2'], ['SPY', 'Change', '2 → 3', 'Row 3 · Updates the saved shares and price']])
  assert.doesNotMatch(JSON.stringify(table), /\$/)
})

test('a watchlist of plain symbols has no shares column', () => {
  const table = diffTable('watchlist', { ...empty(), added: [{ row: 2, symbol: 'NVDA', before: null, after: { symbol: 'NVDA', shares: null } }],
    removed: [{ row: null, symbol: 'AMD', before: { symbol: 'AMD', shares: null }, after: null }] })
  assert.deepEqual(table.columns, ['Ticker', 'Action', 'Note'])
  assert.deepEqual(table.rows.map(row => row.cells), [['NVDA', 'Add', 'Row 2'], ['AMD', 'Remove', '']])
})

test('totals state the money moved for a portfolio and the size of a watchlist', () => {
  assert.equal(movedText('1234.5'), '$1,234.50 moves in')
  assert.equal(movedText('-20', true), '$20.00 moved out')
  assert.equal(movedText('0.00'), 'No money moves')
  assert.equal(totalsText('portfolio', { value_before: '100', value_after: '250', net_flow: '150' }), 'Stock value $100.00 → $250.00 · $150.00 moves in')
  assert.equal(totalsText('watchlist', { symbols_before: 1, symbols_after: 3 }), 'Tickers 1 → 3')
  assert.equal(totalsText('holdings', {}), '')
})

test('the result names what happened', () => {
  assert.equal(appliedText('portfolio', { added: 1, modified: 2, removed: 0, rejected: 1, unchanged: 4, net_flow: '-5' }),
    'Import applied: 1 added, 2 changed, 1 skipped. $5.00 moved out.')
  assert.equal(appliedText('watchlist', { added: 2, modified: 0, removed: 1, rejected: 0, unchanged: 0 }), 'Import applied: 2 added, 1 removed.')
})
