import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import {
  INDEXES, RANGES, compareSymbols, gainText, lead, lineColor, lineData, momentText, percent, points, readChoices, splitAssumed, ticker, tickText, tone,
  valueAt,
} from './compare.js'

const source = name => readFileSync(new URL(name, import.meta.url), 'utf8')

test('symbols keep their order, without repeats or invalid text', () => {
  assert.deepEqual(compareSymbols('aapl', ['QQQ', 'SPY'], 'msft'), ['AAPL', 'SPY', 'QQQ', 'MSFT'])
  assert.deepEqual(compareSymbols('SPY', ['SPY', 'IWM'], 'SPY'), ['SPY', 'IWM'])
  assert.deepEqual(compareSymbols('', ['SPY'], '$$$'), ['SPY'])
  assert.equal(compareSymbols('AAPL', INDEXES.map(item => item.symbol), 'MSFT').length, 6, 'the most the server accepts')
  assert.equal(ticker(' brk.b '), 'BRK.B')
  assert.equal(ticker('1ABC'), '')
})

test('a line keeps its color whatever else is shown', () => {
  assert.equal(lineColor('SPY', 'AAPL'), lineColor('SPY', 'MSFT'))
  assert.equal(lineColor('AAPL', 'AAPL'), lineColor('portfolio', 'portfolio'))
  assert.equal(lineColor('SPY', 'SPY'), lineColor('AAPL', 'AAPL'), 'the main line has one color')
  for (const dark of [false, true]) {
    const all = ['main', 'SPY', 'QQQ', 'DIA', 'IWM', 'MSFT'].map(key => lineColor(key, 'main', dark))
    assert.equal(new Set(all).size, 6)
  }
})

test('numbers carry their sign and unit, and missing ones are a dash', () => {
  assert.deepEqual([percent(4.236), percent(-0.5), percent(0), percent(null)], ['+4.24%', '-0.50%', '0.00%', '—'])
  assert.deepEqual([points(1234.5), points(undefined)], ['+1,234.50 pts', '—'])
  assert.deepEqual([tone(1), tone(-1), tone(0), tone(null)], ['gain', 'loss', '', ''])
})

test('the gain since the purchase has a percent and an amount', () => {
  assert.equal(gainText({ percent: 12.5, amount: 1250 }), '+12.50% (+$1,250.00)')
  assert.equal(gainText({ percent: -3, amount: -0.5 }), '-3.00% (-$0.50)')
  assert.equal(gainText(null), '')
})

test('the assumed part of a line ends at the first value after the import, and both parts meet there', () => {
  const line = [[1, 0], [3, 1], [5, 2], [7, 3]]
  assert.deepEqual(splitAssumed(line, 4), [[[1, 0], [3, 1], [5, 2]], [[5, 2], [7, 3]]])
  assert.deepEqual(splitAssumed(line, 3), [[[1, 0], [3, 1]], [[3, 1], [5, 2], [7, 3]]])
  for (const none of [null, undefined, 0]) assert.deepEqual(splitAssumed(line, none), [[], line])
  for (const all of [6, 7, 99]) assert.deepEqual(splitAssumed(line, all), [line, []], 'one last value is no line of its own')
})

test('chart data rises strictly, and the readout uses the newest value', () => {
  const line = [[1000, 0], [2000, 1], [2000, 2], [2500, 3], [3000, null], [4000, -1]]
  assert.deepEqual(lineData(line), [{ time: 1, value: 0 }, { time: 2, value: 1 }, { time: 4, value: -1 }])
  assert.deepEqual([valueAt(line, 999), valueAt(line, 1500), valueAt(line, 9000)], [null, 0, -1])
})

test('times are New York times', () => {
  const close = Date.parse('2026-12-16T21:00:00Z')
  assert.equal(momentText(close, '1d'), 'Dec 16, 2026')
  assert.equal(momentText(close, '5m'), 'Dec 16, 4:00 PM ET')
  assert.deepEqual([0, 1, 2, 3].map(kind => tickText(close / 1000, kind)), ['2026', 'Dec', 'Dec 16', '4:00 PM'])
})

test('the summary says who is ahead of which index', () => {
  const lines = versus => [{ key: 'portfolio', versus: null }, { key: 'SPY', versus }]
  assert.equal(lead(lines(2.104)), '2.10 points ahead of the S&P 500')
  assert.equal(lead(lines(-15)), '15.00 points behind the S&P 500')
  assert.equal(lead(lines(0.001)), 'level with the S&P 500')
  assert.equal(lead(lines(null)), '')
  assert.equal(lead(), '')
})

test('saved choices are checked before use', () => {
  const storage = value => ({ getItem: () => value })
  const fresh = { range: '3M', indexes: ['SPY'], extra: '', book: 'all' }
  for (const broken of [null, 'no json', '[]', '{"range":"9Y","indexes":"SPY","extra":"<b>","book":7}']) {
    assert.deepEqual(readChoices(storage(broken), 'x'), fresh)
  }
  assert.deepEqual(readChoices(undefined, 'x'), fresh)
  assert.deepEqual(readChoices(storage('{"range":"1D","indexes":["QQQ","AAPL"],"extra":"msft","book":"b"}'), 'x'),
    { range: '1D', indexes: ['QQQ'], extra: 'MSFT', book: 'b' })
  assert.ok(RANGES.includes('YTD'))
})

test('the comparison never shows in Replay, where later prices would give the future away', () => {
  const app = source('./App.vue')
  assert.match(app, /<ComparePanel v-if="comparing && !replay && !sandbox"/)
  assert.match(app, /<button v-if="!replay && !sandbox"[^>]*data-testid="compare-toggle"/)
})
