import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  costText, dayLabel, elapsedText, followUps, groupChats, historyTurns, knownTickers, loadDraft, providerChip,
  routeDetails, saveDraft, toolSummary,
} from './chatView.js'

function memoryStorage() {
  const data = new Map()
  return { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, String(value)),
    removeItem: key => data.delete(key), data }
}

test('elapsed and cost text stay short and honest', () => {
  assert.equal(elapsedText(420), '0.4 s')
  assert.equal(elapsedText(12_300), '12 s')
  assert.equal(elapsedText(65_000), '1 m 05 s')
  assert.equal(costText(undefined), '')
  assert.equal(costText(0), 'est. $0')
  assert.equal(costText(0.00004), 'est. <$0.0001')
  assert.equal(costText(0.00031), 'est. $0.0003')
  assert.equal(costText(0.0216), 'est. $0.022')
})

test('route details name the model, cost and fallback reason', () => {
  assert.equal(routeDetails({ provider: 'deepseek', model: 'deepseek-flash', est_cost_usd: 0.0002 }),
    'deepseek-flash · est. $0.0002')
  assert.equal(routeDetails({ provider: 'openai', model: 'gpt-4.1-mini', fallback: true, est_cost_usd: 0.002,
    fallback_reason: 'DeepSeek has no credit balance' }), 'gpt-4.1-mini · est. $0.0020 · fallback: DeepSeek has no credit balance')
  assert.equal(routeDetails({ voice: true, provider: 'openai' }), '')
  assert.equal(routeDetails({ provider: 'none' }), '')
})

test('saved chats are searched by title, ticker and text, then grouped by day', () => {
  const now = new Date(2026, 11, 18, 15).getTime()
  const chats = [
    { id: 'a', title: 'WAIT rule', ticker: 'SPY', updated: now - 1000, messages: [{ question: 'What is WAIT?' }] },
    { id: 'b', title: 'NVDA check', ticker: 'NVDA', updated: now - 86_400_000, messages: [{ answer: 'Momentum faded.' }] },
    { id: 'c', title: 'Old', ticker: 'QQQ', updated: now - 20 * 86_400_000, messages: [] },
  ]
  assert.deepEqual(groupChats(chats, '', now).map(group => [group.label, group.items.map(item => item.id)]),
    [['Today', ['a']], ['Yesterday', ['b']], ['Older', ['c']]])
  assert.deepEqual(groupChats(chats, 'momentum', now).flatMap(group => group.items.map(item => item.id)), ['b'])
  assert.deepEqual(groupChats(chats, 'qqq', now).flatMap(group => group.items.map(item => item.id)), ['c'])
  assert.equal(dayLabel(now - 3 * 86_400_000, now), 'Previous 7 days')
})

test('tool summaries read portfolio, market, chart, search and rule results', () => {
  assert.deepEqual(toolSummary('read_decision_rules', { actions: { buy: '', wait: '' } }),
    { label: 'Decision rules', detail: 'buy, wait' })
  assert.equal(toolSummary('assess_current_chart', { status: 'missing_capture' }).error, true)
  assert.equal(toolSummary('assess_current_chart', { facts: { symbol: 'SPY', interval: '1m' }, proposal: 'wait' }).detail,
    'SPY · 1m · wait')
  const workstation = toolSummary('read_workstation', [
    { name: 'Desk', value: '1000.00', positions: [{ symbol: 'AAPL' }] },
    { source: 'Webull', symbol: 'NVDA', price: 120.5, bars: [{}, {}] },
    { facts: { symbol: 'SPY', interval: '1m' }, candles: [{}] },
    { available: true, items: [{ symbol: 'AAPL' }] },
    { error: 'No open chart. Request Webull bars by ticker.' },
  ])
  assert.equal(workstation.detail, 'portfolio Desk · value 1000.00 · 1 position(s) | NVDA last 120.5 · 2 bars | ' +
    'chart SPY 1m · 1 candles | search · 1 match(es) | No open chart. Request Webull bars by ticker.')
  assert.equal(workstation.error, true)
  assert.deepEqual(toolSummary('paper_risk', { portfolio: 'Desk', level: 'balanced' }), { label: 'Paper risk', detail: 'Desk · balanced' })
})

test('follow-ups use the assessment, holdings, ticker and portfolio', () => {
  const messages = [{ tools: { read_workstation: [{ name: 'Desk', positions: [{ symbol: 'AAPL' }] }] } }]
  const empty = followUps({ ticker: 'SPY', portfolioName: 'Desk', canAssess: true, messages })
  assert.deepEqual(empty.map(item => item[0]), ['AAPL position', 'Assess this chart', 'SPY last hour', 'Portfolio check'])
  const last = { assessment: { facts: { symbol: 'SPY' }, proposal: 'wait' } }
  const after = followUps({ ticker: 'SPY', canAssess: true, last, messages: [last] })
  assert.deepEqual(after.map(item => item[0]), ['Explain the verdict', 'What would change it?', 'Reassess and compare', 'SPY last hour'])
  const offChart = followUps({ ticker: 'SPY', canAssess: true, chartAttached: false })
  assert.ok(!offChart.some(item => item[1].startsWith('Assess')))
  assert.deepEqual(knownTickers({ ticker: 'SPY', messages }), ['SPY', 'AAPL'])
})

test('history keeps shared assessments as context and skips assessment answers', () => {
  const turns = historyTurns([
    { question: 'What is WAIT?', answer: 'Stay flat.' },
    { question: '', shared: true, context: 'Ask about chart · SPY', assessment: { id: 'x' } },
    { question: 'Assess', answer: 'Explanation', assessment: { id: 'y' } },
  ])
  assert.deepEqual(turns, [
    { role: 'user', content: 'What is WAIT?' }, { role: 'assistant', content: 'Stay flat.' },
    { role: 'assistant', content: 'Ask about chart · SPY' }, { role: 'user', content: 'Assess' },
  ])
})

test('provider chip flags no key, a paused primary and the spend cap', () => {
  const settings = (deepseek, openai, reached = false) => ({
    tasks: [{ task: 'chat_agent', provider: 'deepseek', fallback: 'openai' }],
    providers: { deepseek, openai }, cap: { reached },
  })
  const ok = { configured: true, breaker: { open: false } }
  assert.deepEqual(providerChip(settings(ok, ok)).label, 'DeepSeek → OpenAI')
  assert.equal(providerChip(settings(ok, ok)).warn, false)
  assert.equal(providerChip(settings({ configured: false }, ok)).note, 'no DeepSeek key')
  assert.equal(providerChip(settings({ configured: true, breaker: { open: true } }, ok)).note, 'DeepSeek paused')
  assert.equal(providerChip(settings({ configured: false }, { configured: false })).note, 'no key')
  assert.equal(providerChip(settings(ok, ok, true)).note, 'daily cap reached')
  assert.equal(providerChip({}), null)
})

test('drafts persist per profile and clear when empty', () => {
  const storage = memoryStorage()
  saveDraft(storage, 'p1', 'half a question')
  assert.equal(loadDraft(storage, 'p1'), 'half a question')
  assert.equal(loadDraft(storage, 'p2'), '')
  saveDraft(storage, 'p1', '')
  assert.equal(storage.data.size, 0)
  assert.equal(loadDraft({ getItem() { throw new Error('blocked') } }, 'p1'), '')
})

test('a timed provider pause is read again when it ends; a balance pause is not polled', async () => {
  const { breakerReopenDelayMs } = await import('./chatView.js')
  assert.equal(breakerReopenDelayMs({ providers: { openai: { breaker: { open: false } } } }), null)
  assert.equal(breakerReopenDelayMs({ providers: { openai: { breaker: { open: true, retry_in_s: 2 } },
    deepseek: { breaker: { open: true, retry_in_s: 40 } } } }), 2500)
  assert.equal(breakerReopenDelayMs({ providers: { deepseek: { breaker: { open: true, needs_balance: true, retry_in_s: 0 } } } }), null)
})
