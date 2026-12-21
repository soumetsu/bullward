// Labels for Tier-2 AI provider routing (backend/ai_router.py): chat reply labels and the AI providers panel.

// Shown in the AI providers panel and the Chat agent disclosure.
export const DATA_DISCLOSURE = 'DeepSeek is hosted in China. Routed calls send tickers, indicator values, headlines and chat text, never account IDs, emails or keys.'

export const PROVIDER_NAMES = { deepseek: 'DeepSeek', openai: 'OpenAI', none: 'None (deterministic)' }

const BREAKER_REASONS = {
  balance: 'no balance', auth: 'key rejected', rate_limit: 'rate limited', server: 'provider error',
  timeout: 'timed out', network: 'unreachable', bad_request: 'request rejected',
}

export function providerName(id) {
  return PROVIDER_NAMES[id] ?? 'Unknown'
}

// Typed replies name the provider that answered; transcripts saved before Prompt 78 keep a neutral label.
export function replyLabel(message) {
  if (message?.voice) return 'Voice (earlier)'
  if (message?.provider === 'deepseek' || message?.provider === 'openai') {
    return providerName(message.provider) + (message.fallback ? ' (fallback)' : '')
  }
  return 'Assistant'
}

export function fallbackChoices(provider) {
  return ['deepseek', 'openai', 'none'].filter(id => id !== provider)
}

export function usd(value, digits = 4) {
  const number = Number(value)
  return Number.isFinite(number) ? '$' + number.toFixed(digits) : '—'
}

export function spendLine(cap) {
  if (!cap) return 'Spend unavailable'
  return `${usd(cap.spent_usd)} of ${usd(cap.daily_usd, 2)} today (estimate)` + (cap.reached ? ' · CAP REACHED' : '')
}

export function breakerText(state) {
  if (!state) return '—'
  if (!state.open) return 'Ready'
  const reason = BREAKER_REASONS[state.reason] ?? state.reason ?? 'paused'
  if (state.needs_balance && !state.retry_in_s) return `Paused · ${reason} · waiting for credit`
  return `Paused · ${reason}` + (state.retry_in_s ? ` · retry in ${formatWait(state.retry_in_s)}` : '')
}

function formatWait(seconds) {
  return seconds >= 120 ? `${Math.round(seconds / 60)} min` : `${seconds} s`
}

// One line for the DeepSeek key, reachability and credit, saying where routed calls go when it is not ready.
export function deepseekHealthLine(health, pending = false) {
  const deepseek = health?.deepseek
  if (pending) return 'Checking DeepSeek status…'
  if (!deepseek) return 'DeepSeek status unavailable'
  if (!deepseek.configured) return 'No DeepSeek key'
  if (deepseek.error && !deepseek.balance) return `DeepSeek ${deepseek.error.replaceAll('_', ' ')}`
  if (deepseek.balance && !deepseek.balance.is_available) return 'No DeepSeek credits'
  const balance = deepseek.balance?.balances?.[0]
  const amount = balance ? ` · balance ${balance.currency} ${balance.total_balance}` : ''
  const models = deepseek.models?.length ? ` · ${deepseek.models.join(', ')}` : ''
  return 'DeepSeek ready' + amount + models
}
