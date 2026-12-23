/**
 * Pure helpers for the Chat agent panel: history grouping and search, follow-up suggestions, tool-result
 * summaries, route and cost lines, request timing and the saved draft. No network or DOM access here.
 */
import { providerName } from './aiProviders.js'

const DAY = 86_400_000
export const DRAFT_PREFIX = 'bullward-chat-draft:'
export const DRAFT_LIMIT = 1200

export function elapsedText(ms) {
  const value = Math.max(0, Number(ms) || 0)
  if (value < 10_000) return (value / 1000).toFixed(1) + ' s'
  const seconds = Math.floor(value / 1000)
  if (seconds < 60) return seconds + ' s'
  return `${Math.floor(seconds / 60)} m ${String(seconds % 60).padStart(2, '0')} s`
}

/** Estimated provider cost for one answer, or '' when unknown (fixtures and voice history carry none). */
export function costText(usd) {
  if (usd == null || !Number.isFinite(Number(usd))) return ''
  const value = Number(usd)
  if (value === 0) return 'est. $0'
  if (value < 0.0001) return 'est. <$0.0001'
  return 'est. $' + value.toFixed(value < 0.01 ? 4 : 3)
}

/** Monospace line under an answer: model, estimated cost and, after a fallback, why the primary was skipped. */
export function routeDetails(message) {
  if (!message || message.voice || !message.provider || message.provider === 'none') return ''
  const parts = [message.model, costText(message.est_cost_usd)].filter(Boolean)
  if (message.fallback) parts.push(message.fallback_reason ? `fallback: ${message.fallback_reason}` : 'fallback')
  return parts.join(' · ')
}

function startOfDay(time) {
  const date = new Date(time)
  date.setHours(0, 0, 0, 0)
  return date.getTime()
}

export function dayLabel(updated, now = Date.now()) {
  const days = Math.round((startOfDay(now) - startOfDay(updated)) / DAY)
  if (days <= 0) return 'Today'
  if (days === 1) return 'Yesterday'
  if (days < 7) return 'Previous 7 days'
  return 'Older'
}

function searchable(chat) {
  const parts = [chat.title, chat.ticker]
  for (const message of chat.messages ?? []) parts.push(message.question, message.answer)
  return parts.filter(Boolean).join('\n').toLowerCase()
}

/** Filter saved chats by a query (title, ticker or message text) and group them by day, newest first. */
export function groupChats(chats, query = '', now = Date.now()) {
  const needle = query.trim().toLowerCase()
  const groups = []
  const sorted = [...(chats ?? [])].sort((a, b) => (b.updated ?? 0) - (a.updated ?? 0))
  for (const chat of sorted) {
    if (needle && !searchable(chat).includes(needle)) continue
    const label = dayLabel(chat.updated ?? 0, now)
    let group = groups.find(item => item.label === label)
    if (!group) groups.push(group = { label, items: [] })
    group.items.push(chat)
  }
  return groups
}

export function cleanTitle(value) {
  return String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, 100)
}

function workstationResults(tools) {
  const value = tools?.read_workstation
  return Array.isArray(value) ? value : value ? [value] : []
}

/** Symbols the answer may link when written bare: the chart ticker, held and looked-up symbols. */
export function knownTickers({ ticker, messages = [] } = {}) {
  const symbols = new Set(ticker ? [ticker] : [])
  for (const message of messages.slice(-6)) {
    for (const result of workstationResults(message.tools)) {
      if (result?.symbol) symbols.add(result.symbol)
      if (result?.facts?.symbol) symbols.add(result.facts.symbol)
      for (const position of Array.isArray(result?.positions) ? result.positions : []) {
        if (position?.symbol) symbols.add(position.symbol)
      }
    }
    if (message.assessment?.facts?.symbol) symbols.add(message.assessment.facts.symbol)
  }
  return [...symbols]
}

const money = value => (value == null || value === '' ? null : String(value))

/** One readable line per tool call; the raw JSON stays available underneath. */
export function toolSummary(tool, result) {
  if (tool === 'read_decision_rules') {
    return { label: 'Decision rules', detail: Object.keys(result?.actions ?? {}).join(', ') }
  }
  if (tool === 'assess_current_chart') {
    if (result?.status === 'missing_capture') return { label: 'Chart assessment', detail: 'no chart captured', error: true }
    const facts = result?.facts ?? {}
    return { label: 'Chart assessment',
      detail: [facts.symbol, facts.interval, result?.proposal ?? result?.status].filter(Boolean).join(' · ') }
  }
  if (tool === 'paper_risk') return { label: 'Paper risk', detail: `${result?.portfolio} · ${result?.level}` }
  if (tool === 'read_workstation') {
    const items = Array.isArray(result) ? result : [result]
    return { label: 'Workstation', detail: items.map(workstationLine).join(' | '), error: items.some(item => item?.error) }
  }
  return { label: tool, detail: '' }
}

function workstationLine(item) {
  if (!item || typeof item !== 'object') return 'no data'
  if (item.error) return item.error
  if (Array.isArray(item.positions)) {
    const value = money(item.value)
    return [`portfolio ${item.name}`, value && `value ${value}`, `${item.positions.length} position(s)`].filter(Boolean).join(' · ')
  }
  if (item.facts) return `chart ${item.facts.symbol} ${item.facts.interval ?? ''} · ${(item.candles ?? []).length} candles`.replace('  ', ' ')
  if (item.source === 'Webull' && item.symbol) {
    const price = item.price != null ? `last ${item.price}` : `quote ${item.quote_error ?? 'unavailable'}`
    return `${item.symbol} ${price} · ${(item.bars ?? []).length} bars`
  }
  const matches = Array.isArray(item) ? item : item.results ?? item.items ?? item.matches
  if (Array.isArray(matches)) return `search · ${matches.length} match(es)`
  return 'data read'
}

/**
 * Up to four suggestions from what the chat can see: the last answer's assessment or shared assessment, the
 * chart ticker, the selected portfolio and its held symbols. `canAssess` gates prompts that run a decision.
 */
export function followUps({ ticker = '', portfolioName = '', canAssess = false, chartAttached = true, last = null,
  messages = [] } = {}) {
  const items = []
  const add = (label, prompt) => { if (!items.some(item => item[0] === label)) items.push([label, prompt]) }
  const assessment = last?.assessment
  const symbol = assessment?.facts?.symbol || ticker
  if (assessment?.facts) {
    add('Explain the verdict', `Explain the reviewer verdict and the main evidence behind the ${symbol} assessment.`)
    add('What would change it?', `What chart conditions would change the ${symbol} assessment to a different choice?`)
    if (canAssess && chartAttached && !last?.shared) {
      add('Reassess and compare', 'Run a new decision for this chart and compare it with the earlier assessment.')
    }
  }
  const held = []
  for (const message of messages.slice(-6)) {
    for (const result of workstationResults(message.tools)) {
      for (const position of Array.isArray(result?.positions) ? result.positions : []) {
        if (position?.symbol && !held.includes(position.symbol)) held.push(position.symbol)
      }
    }
  }
  if (held.length && held[0] !== ticker) add(`${held[0]} position`, `How is my ${held[0]} position doing? Read its latest Webull quote.`)
  if (canAssess && chartAttached && !assessment) add('Assess this chart', 'Assess the current chart.')
  if (ticker) add(`${ticker} last hour`, `Read the ${ticker} chart data and summarize the last hour of candles.`)
  if (portfolioName) add('Portfolio check', `How is ${portfolioName} doing today? List positions and recent orders.`)
  return items.slice(0, 4)
}

/** Conversation turns for the request: questions, plain answers and shared assessments (as context only). */
export function historyTurns(messages, limit = 12) {
  return (messages ?? []).flatMap(entry => [
    ...(entry.question?.trim() ? [{ role: 'user', content: entry.question.slice(0, 2400) }] : []),
    ...(entry.shared && entry.context ? [{ role: 'assistant', content: entry.context.slice(0, 2400) }] : []),
    ...(entry.answer && !entry.assessment ? [{ role: 'assistant', content: entry.answer.slice(0, 2400) }] : []),
  ]).slice(-limit)
}

/** Milliseconds until the soonest open, time-limited provider pause ends (plus a margin), or null if none. */
export function breakerReopenDelayMs(settings) {
  const waits = Object.values(settings?.providers ?? {})
    .map(provider => provider?.breaker)
    .filter(breaker => breaker?.open && !breaker.needs_balance && Number(breaker.retry_in_s) >= 0)
    .map(breaker => Number(breaker.retry_in_s))
  return waits.length ? Math.min(...waits) * 1000 + 500 : null
}

export function providerChip(settings) {
  const task = settings?.tasks?.find(item => item.task === 'chat_agent')
  if (!task) return null
  const providers = settings.providers ?? {}
  const ready = name => providers[name]?.configured && !providers[name]?.breaker?.open
  const route = [task.provider, task.fallback].filter(name => name && name !== 'none')
  const usable = route.filter(ready)
  let note = ''
  if (settings.cap?.reached) note = 'daily cap reached'
  else if (!usable.length) note = route.some(name => providers[name]?.configured) ? 'providers paused' : 'no key'
  else if (usable[0] !== task.provider) {
    note = providers[task.provider]?.configured ? `${providerName(task.provider)} paused` : `no ${providerName(task.provider)} key`
  }
  return {
    label: route.map(providerName).join(' → '),
    note,
    warn: Boolean(note),
    title: `Chat agent route: ${providerName(task.provider)}, fallback ${providerName(task.fallback)}. Change it in Profile settings › AI providers.`,
  }
}

export function loadDraft(storage, profile) {
  try { return String(storage.getItem(DRAFT_PREFIX + (profile || 'default')) ?? '').slice(0, DRAFT_LIMIT) } catch { return '' }
}

export function saveDraft(storage, profile, text) {
  try {
    const key = DRAFT_PREFIX + (profile || 'default')
    if (text) storage.setItem(key, String(text).slice(0, DRAFT_LIMIT))
    else storage.removeItem(key)
  } catch { /* storage full or blocked: the draft only lasts for this page */ }
}
