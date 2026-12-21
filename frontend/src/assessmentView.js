/**
 * Pure helpers for "Ask about chart" (ChartDecision.vue): the compact result card, comparison with the previous
 * assessment for a ticker, a short local history, the copy/discuss summary, the disabled-button reason and the
 * progress steps. Everything reads the decision object the backend already returns (backend/decisions.py).
 */
import { elapsedText } from './chatView.js'

export const RECENT_KEY = 'bullward-assessments-v1'
const RECENT_PER_SYMBOL = 6
const RECENT_TOTAL = 60
const INTERVAL_MS = { '1m': 60_000, '5m': 300_000, '15m': 900_000, '30m': 1_800_000, '1h': 3_600_000, '1d': 86_400_000 }

export const ASK_STEPS = Object.freeze([
  ['snapshot', 'Freeze candle'],
  ['capture', 'Render PNG'],
  ['decision', 'Analyst → reviewer'],
  ['done', 'Done'],
])

export const utcMinute = value => (value ? new Date(value).toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : '')
export const percent = value => (value == null ? '' : (value * 100).toFixed(1) + '%')

function firstSentences(text, limit = 260) {
  const clean = String(text ?? '').replace(/\s+/g, ' ').trim()
  if (clean.length <= limit) return clean
  const cut = clean.slice(0, limit)
  const stop = cut.lastIndexOf('. ')
  return (stop > 80 ? cut.slice(0, stop + 1) : cut.trimEnd() + '…')
}

export function ageText(ms) {
  const minutes = Math.floor(Math.max(0, ms) / 60_000)
  if (minutes < 1) return 'under 1 min'
  if (minutes < 60) return `${minutes} min`
  const hours = Math.floor(minutes / 60)
  if (hours < 48) return `${hours} h ${minutes % 60} min`
  return `${Math.floor(hours / 24)} d`
}

/**
 * Freshness of the chart cutoff: "fresh" within two candle intervals (plus a minute for the completed-candle
 * lag), otherwise "stale". Replay and constructed data are labelled as such instead of aged against the clock.
 */
export function freshness(decision, now = Date.now()) {
  const facts = decision?.facts ?? {}
  if (!facts.decision_time) return { state: 'unknown', text: 'cutoff unknown' }
  if (facts.market_data && facts.market_data !== 'recorded') return { state: 'test', text: `${facts.market_data} data` }
  if (facts.replay || facts.market_source === 'replay') return { state: 'replay', text: 'replay cutoff' }
  const age = now - Date.parse(facts.decision_time)
  const window = 2 * (INTERVAL_MS[facts.interval] ?? 60_000) + 60_000
  return { state: age <= window ? 'fresh' : 'stale', text: `cutoff ${ageText(age)} ago` }
}

/** Compact card fields. `strategy` is the authorizing strategy when the facts or supervisor carry one. */
export function assessmentCard(decision, now = Date.now()) {
  if (!decision) return null
  const facts = decision.facts ?? {}
  const reviewer = decision.reviewer ?? {}
  return {
    symbol: facts.symbol ?? '',
    interval: facts.interval ?? '',
    cutoff: utcMinute(facts.decision_time),
    proposal: decision.proposal ?? null,
    probability: percent(decision.probability),
    status: decision.status ?? 'unknown',
    valid: decision.status === 'valid',
    eligible: Boolean(decision.eligible_for_paper_order),
    verdict: reviewer.answers?.verdict ?? null,
    reviewerStatus: reviewer.status ?? null,
    strategy: decision.supervisor?.strategy ?? facts.signal?.strategy ?? null,
    regime: decision.supervisor?.regime ?? null,
    evidence: firstSentences(decision.analyst?.explanation || decision.explanation),
    freshness: freshness(decision, now),
    news: decision.news?.used ? decision.news.category || 'used' : null,
  }
}

export function assessmentRecord(decision, now = Date.now()) {
  const facts = decision?.facts ?? {}
  return {
    id: decision.id, symbol: facts.symbol, interval: facts.interval, decision_time: facts.decision_time,
    proposal: decision.proposal ?? null, probability: decision.probability ?? null, status: decision.status ?? null,
    verdict: decision.reviewer?.answers?.verdict ?? null, at: now,
  }
}

/** Same wording as the chat agent's backend comparison (chart_agent._compare_assessments). */
export function compareAssessments(previous, current) {
  if (!previous) return 'There is no earlier assessment for this ticker on this browser.'
  const before = previous.proposal
  const after = current.proposal
  if (!before || !after) return 'Both assessments need a returned choice to compare them.'
  let change = before === after ? `The choice stayed at ${after}.` : `The choice changed from ${before} to ${after}.`
  if (previous.probability != null && current.probability != null) {
    const points = Math.round((current.probability - previous.probability) * 1000) / 10
    change += points
      ? ` The returned probability ${points > 0 ? 'rose' : 'fell'} by ${Math.abs(points).toFixed(1)} percentage points.`
      : ' The returned probability stayed the same.'
  }
  return change
}

function historyKey(scope) {
  return scope ? `${RECENT_KEY}:${scope}` : RECENT_KEY
}

function readAll(storage, scope) {
  try {
    const value = JSON.parse(storage.getItem(historyKey(scope)))
    return Array.isArray(value) ? value.filter(item => item && item.id && item.symbol) : []
  } catch {
    return []
  }
}

export function recentAssessments(storage, symbol, scope) {
  return readAll(storage, scope).filter(item => item.symbol === symbol).sort((a, b) => b.at - a.at)
}

/**
 * Store a summary (no images, no account data) and return the previous assessment for the same ticker.
 * Repeated calls for one decision id return the same previous entry and do not duplicate it.
 */
export function rememberAssessment(storage, decision, now = Date.now(), scope) {
  if (!decision?.id || !decision.facts?.symbol) return { previous: null, recent: [] }
  const all = readAll(storage, scope)
  const record = assessmentRecord(decision, now)
  const existing = all.find(item => item.id === record.id)
  const others = all.filter(item => item.id !== record.id)
  const sameSymbol = others.filter(item => item.symbol === record.symbol).sort((a, b) => b.at - a.at)
  const previous = existing ? sameSymbol.find(item => item.at < existing.at) ?? null : sameSymbol[0] ?? null
  const kept = [existing ?? record, ...sameSymbol].slice(0, RECENT_PER_SYMBOL)
  const rest = others.filter(item => item.symbol !== record.symbol)
  const next = [...kept, ...rest].sort((a, b) => b.at - a.at).slice(0, RECENT_TOTAL)
  try { storage.setItem(historyKey(scope), JSON.stringify(next)) } catch { /* history is a convenience only */ }
  return { previous, recent: kept }
}

/** Plain-text summary for the clipboard and for sharing into the Chat agent (context, never evidence). */
export function assessmentSummaryText(decision, now = Date.now()) {
  const card = assessmentCard(decision, now)
  if (!card) return ''
  const lines = [
    `Ask about chart · ${card.symbol} ${card.interval} · cutoff ${card.cutoff}`,
    `Choice: ${card.proposal ?? 'unavailable'}${card.probability ? ` · returned probability ${card.probability}` : ''}`,
    `Final check: ${card.status}${card.verdict ? ` · reviewer ${card.verdict}` : ''} · ${card.eligible ? 'eligible for paper review' : 'not eligible for a paper order'}`,
  ]
  if (card.strategy) lines.push(`Authorizing strategy: ${card.strategy}${card.regime ? ` · regime ${card.regime}` : ''}`)
  if (card.evidence) lines.push(`Evidence: ${card.evidence}`)
  if (decision.explanation && decision.explanation !== decision.analyst?.explanation) {
    lines.push(`Explanation: ${firstSentences(decision.explanation, 400)}`)
  }
  return lines.join('\n')
}

/** Why "Ask about chart" is disabled, or '' when it can run. */
export function askBlockedReason({ busy, replay, replayContext, portfolio, candle, keyMissing } = {}) {
  if (busy) return 'An analysis is already running.'
  if (replay && !replayContext) return 'Start a replay session first.'
  if (!replay && !portfolio) return 'Select a paper portfolio first.'
  if (!candle) return 'Waiting for a completed candle.'
  if (keyMissing) return 'No OpenAI key: add OPENAI_API_KEY to the backend .env.'
  return ''
}

/** Progress rows from step start times: each row is done, active or pending, with its duration. */
export function stepRows(marks, now = Date.now()) {
  const order = ASK_STEPS.map(([key]) => key)
  return ASK_STEPS.filter(([key]) => key !== 'done').map(([key, label], index) => {
    const start = marks?.[key]
    const nextKey = order.slice(index + 1).find(name => marks?.[name] != null)
    const end = nextKey ? marks[nextKey] : null
    const state = start == null ? (marks?.reused && key !== 'decision' ? 'reused' : 'pending')
      : end != null ? 'done' : marks?.failed ? 'failed' : 'active'
    return { key, label, state, time: start == null ? '' : elapsedText((end ?? (marks?.failed ?? now)) - start) }
  })
}
