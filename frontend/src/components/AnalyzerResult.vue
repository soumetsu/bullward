<script setup>
import { computed } from 'vue'
import Scorecard from './Scorecard.vue'
import SymbolChart from './SymbolChart.vue'
import { planLevels } from '../chartOverlays'
import { IS_LIVE } from '../environment'
import { chartHref, routeHref } from '../routes'
import { formatTimestamp } from '../horizons'
import {
  buildPaperPlanPayload,
  canMakePaperPlan,
  formatFactValue,
  formatGreek,
  formatImpliedVolatility,
  formatInteger,
  formatIvPercentile,
  formatMoney,
  formatPercent,
  formatQuoteAge,
  formatRatioOrPercent,
  formatSpreadPct,
  normalizeGate,
  presentAiStatus,
  presentCategory,
  presentConfidence,
  presentGate,
  presentResultVerdict,
  presentVerdict,
  prettyFactKey,
} from '../analyzer'

const props = defineProps({
  result: { type: Object, required: true },
  horizon: { type: String, default: 'intraday' },
  portfolioName: { type: String, default: '' },
  running: { type: Boolean, default: false },
  // The page's clock says this verdict is older than its horizon allows.
  expired: { type: Boolean, default: false },
})
const emit = defineEmits(['retry', 'rerun', 'switch-mode', 'switch-horizon'])

const isStockOnly = computed(() => (props.result?.mode ?? props.result?.assessment?.mode) === 'stock_only')
const gate = computed(() => normalizeGate(props.result?.gate))
const gateView = computed(() => presentGate(props.result))
const confidence = computed(() => presentConfidence(props.result))
const verdict = computed(() => presentResultVerdict({ ...props.result, gate: gate.value }))
const risk = computed(() => isStockOnly.value ? null : (props.result?.risk ?? {
  equity: null,
  risk_pct: null,
  risk_dollars: null,
  quantity: null,
  entry: null,
  stop: null,
  target: null,
  loss_at_stop: null,
  max_loss: null,
  notional: null,
  break_even: null,
  small_portfolio_override: null,
  exit_profile: null,
  exit_profile_text: '',
  note: null,
}))
const plan = computed(() => props.result?.plan ?? {
  entry: risk.value?.entry ?? null,
  stop: risk.value?.stop ?? null,
  target: risk.value?.target ?? null,
  break_even: risk.value?.break_even ?? null,
  exit_profile: risk.value?.exit_profile ?? null,
  exit_profile_text: risk.value?.exit_profile_text ?? '',
  note: null,
})
const assessment = computed(() => props.result?.assessment ?? null)
const categoryMeta = computed(() => assessment.value?.categoryMeta ?? presentCategory(assessment.value?.category))
const primaryReason = computed(() => assessment.value?.primary_reason || props.result?.headline || '')
const nextAction = computed(() => assessment.value?.next_action ?? null)
const marketAssessment = computed(() => assessment.value?.market ?? null)
const marketVerdictMeta = computed(() => presentVerdict(marketAssessment.value?.verdict ?? verdict.value.verdict))
const portfolioAssessment = computed(() => isStockOnly.value ? null : (assessment.value?.portfolio ?? null))
const dataInfo = computed(() => assessment.value?.data ?? null)
// The Schwab sign-in is on Technical in PAPER and on Accounts in LIVE.
const schwabHref = routeHref(IS_LIVE ? 'accounts' : 'technical')
const chartLinkHref = computed(() => {
  const sym = props.result?.target?.kind === 'option' ? props.result.target.underlying : props.result?.target?.symbol
  return sym ? chartHref({ symbol: sym }) : routeHref('live')
})

// A stock idea's chart with its plan levels drawn on it. Options keep the level grid only (their prices are premiums).
const chartSymbol = computed(() => props.result?.target?.kind === 'option' ? '' : (props.result?.target?.symbol || ''))
const chartLevels = computed(() => planLevels(plan.value, { short: props.result?.target?.side === 'short' }))
const chartInterval = computed(() => ({ scalp: '1m', intraday: '5m', swing: '1d', long_term: '1d' })[props.horizon] ?? '5m')

const sessionLabel = computed(() => {
  const map = { open: 'Regular hours', pre: 'Pre-market', post: 'After-hours', closed: 'Market closed' }
  return map[dataInfo.value?.market_session] || '—'
})

const historyStatusLabel = computed(() => {
  const d = dataInfo.value
  if (!d) return '—'
  const statusMap = {
    recovered: 'Recovered from Schwab',
    cached: 'Cached bars',
    partial: 'Partial coverage',
    stale: 'Stale bars',
    missing: 'Missing history',
    empty_from_provider: 'No bars returned',
    unsupported_symbol: 'Unsupported symbol',
    unauthorized: 'Schwab login needed',
    unconfigured: 'Schwab unconfigured',
    rate_limited: 'Rate limited',
    provider_error: 'Provider error',
    timeout: 'Timed out',
  }
  const label = statusMap[d.history_status] || d.history_status || '—'
  if (d.history_bars !== null && d.history_bars > 0 && d.history_interval) {
    return `${formatInteger(d.history_bars)} ${d.history_interval} bars · ${label}`
  }
  return d.history_interval ? `${d.history_interval} · ${label}` : label
})
const option = computed(() => props.result.facts?.option ?? null)
const backtest = computed(() => props.result.facts?.backtest ?? { scorecard: null, rawScorecard: null, note: '' })
const ai = computed(() => props.result.ai ?? { used: false, model: null, overridden_by_gate: false, error: null })

// LIVE has no paper plan to hand over to.
const planEligibility = computed(() => IS_LIVE ? { visible: false, enabled: false, reason: '' }
  : canMakePaperPlan(props.result, { horizon: props.horizon, expired: props.expired }))
const longTerm = computed(() => props.horizon === 'long_term' ? props.result?.facts?.longTerm ?? props.result?.facts?.long_term ?? null : null)
function pct(value, { signed = true } = {}) {
  const n = typeof value === 'number' && Number.isFinite(value) ? value : null
  if (n === null) return '—'
  return `${signed && n > 0 ? '+' : n < 0 ? '−' : ''}${Math.abs(n).toFixed(1)}%`
}
const longTermRows = computed(() => {
  const lt = longTerm.value
  if (!lt) return []
  const num = v => (typeof v === 'number' && Number.isFinite(v) ? v.toLocaleString('en-US', { maximumFractionDigits: 2 }) : '—')
  return [
    ['History', lt.history_years == null ? 'None cached' : `${lt.history_years} years`],
    ['1-year return', pct(lt.return_1y_pct)],
    [`${lt.benchmark || 'SPY'} 1-year`, pct(lt.benchmark_return_1y_pct)],
    ['Versus benchmark', lt.relative_1y_pct == null ? '—' : `${pct(lt.relative_1y_pct)} pts`],
    ['3-year CAGR', pct(lt.cagr_3y_pct)],
    ['5-year CAGR', pct(lt.cagr_5y_pct)],
    ['Max drawdown', pct(lt.max_drawdown_pct == null ? null : -lt.max_drawdown_pct)],
    ['From peak now', pct(lt.current_drawdown_pct == null ? null : -lt.current_drawdown_pct)],
    ['Volatility (1y, annual)', pct(lt.volatility_pct, { signed: false })],
    ['52-week range', lt.low_52w == null ? '—' : `${num(lt.low_52w)} – ${num(lt.high_52w)}`],
    ['200-day average', lt.sma200 == null ? '—' : `${num(lt.sma200)} (${pct(lt.vs_sma200_pct)} away)`],
    ['200-day trend', lt.trend || 'unknown'],
  ].map(([label, value]) => ({ label, value }))
})
const paperPlan = computed(() => buildPaperPlanPayload(props.result, { horizon: props.horizon, expired: props.expired }))
const backtestHref = routeHref('backtest')

const isOptionTarget = computed(() => props.result.target?.kind === 'option')
const isShortStock = computed(() => !isOptionTarget.value && props.result.target?.side === 'short')
const kindChipLabel = computed(() => (isOptionTarget.value ? 'Option' : isShortStock.value ? 'Short Stock / ETF' : 'Stock / ETF'))

function plural(count, unit) {
  return `${formatInteger(count)} ${unit}${Math.abs(count) === 1 ? '' : 's'}`
}
const unit = computed(() => (isOptionTarget.value ? 'contract' : 'share'))
const rewardRiskText = computed(() => plan.value.reward_risk != null ? `${plan.value.reward_risk.toFixed(2)} : 1` : 'No fixed target')

// One dense grid of plan and sizing figures: label, value and an optional qualifier.
const levelCells = computed(() => {
  const p = isStockOnly.value ? plan.value : risk.value
  return [
    ['Entry', formatMoney(p.entry)],
    ['Stop', formatMoney(p.stop)],
    ['Target', formatMoney(p.target)],
    ['Reward / risk', rewardRiskText.value],
    ...(p.break_even != null ? [['Break-even', formatMoney(p.break_even)]] : []),
  ].map(([label, value]) => ({ label, value }))
})
const sizingCells = computed(() => {
  const r = risk.value
  if (!r) return []
  const share = value => (value != null && r.equity > 0 ? `${formatPercent(value / r.equity, { isFraction: true, decimals: 1 })} of equity` : '')
  const cells = [
    ['Suggested size', r.quantity != null ? plural(r.quantity, unit.value) : '—', ''],
    ['Position value', formatMoney(r.notional), share(r.notional)],
    ['Loss at stop', formatMoney(r.loss_at_stop), isOptionTarget.value ? 'if the stop fills' : 'a gap can lose more'],
    ...(isOptionTarget.value ? [['Max loss (premium)', formatMoney(r.max_loss), 'if it expires worthless']] : []),
    ['Risk budget', formatMoney(r.risk_dollars), r.risk_pct != null ? `${formatPercent(r.risk_pct, { isFraction: true })} of equity` : ''],
    ['Paper equity', formatMoney(r.equity), ''],
  ]
  const held = portfolioAssessment.value?.holding
  if (held) {
    const what = [held.shares && plural(held.shares, 'share'), held.contracts && plural(held.contracts, 'contract')].filter(Boolean).join(', ')
    cells.push(['Already held', what, held.pct_of_equity != null ? `${held.pct_of_equity}% of equity · cap ${held.max_pct}%` : ''])
  }
  const p = portfolioAssessment.value
  if (p?.open_positions != null && p.max_positions != null) cells.push(['Open positions', `${p.open_positions} of ${p.max_positions}`, 'automation limit'])
  return cells.map(([label, value, note]) => ({ label, value, note }))
})
const overrideText = computed(() => {
  const o = risk.value?.small_portfolio_override
  if (!o) return ''
  const setting = `The under-$6,000 one-contract setting for paper automation (${o.enabled ? 'on' : 'off'} for this portfolio)`
  if (!o.quantity) return `${setting} would not buy this either${o.reason ? `: ${o.reason}` : '.'}`
  return `${setting} would buy ${plural(o.quantity, 'contract')}: ${formatMoney(o.premium)} premium (${formatPercent(o.premium_pct, { decimals: 1 })} of equity), `
    + `${formatMoney(o.loss_at_stop)} loss at stop (${formatPercent(o.stop_risk_pct, { decimals: 1 })}). Information only: this analysis keeps size 0.`
})
const FIT_LABELS = { fits: 'Fits', constrained: 'Does not fit', concentrated: 'At position cap', unavailable: 'Not read' }

const earningsText = computed(() => {
  const e = props.result.facts?.earnings
  if (!e) return '—'
  if (e.status === 'scheduled') return `${e.date} · ${e.days_away === 0 ? 'today' : `in ${plural(e.days_away, 'day')}`} · ${e.inside_hold ? 'inside' : 'after'} the planned hold`
  return { none_scheduled: 'None scheduled in the local calendar', not_configured: 'Not checked: no earnings calendar', unavailable: 'Not checked: calendar unreadable' }[e.status] || '—'
})

function objectEntries(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return []
  return Object.entries(obj)
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => ({
      key,
      label: prettyFactKey(key),
      value: formatFactValue(key, value),
    }))
}

// Shown elsewhere on the card, or plumbing the reader does not need.
const HIDDEN_PRICE_FACTS = new Set(['available', 'symbol', 'price', 'price_basis', 'mid', 'recv_ts_ms', 'quote_age_ms', 'delayed', 'source', 'spread_unconfirmed'])
const priceRows = computed(() => objectEntries(props.result.facts?.price).filter(row => !HIDDEN_PRICE_FACTS.has(row.key)))
const levelRows = computed(() => objectEntries(props.result.facts?.levels))
const trendRows = computed(() => objectEntries(props.result.facts?.trend))

function safeExternalUrl(url) {
  if (typeof url !== 'string') return null
  try {
    const parsed = new URL(url.trim())
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.toString() : null
  } catch {
    return null
  }
}

const newsData = computed(() => {
  const raw = props.result.facts?.news
  if (!raw || typeof raw !== 'object') return { summaryRows: [], items: [] }
  const itemsRaw = Array.isArray(raw.items) ? raw.items : Array.isArray(raw.headlines) ? raw.headlines : []
  const items = itemsRaw
    .map((item, idx) => {
      if (typeof item === 'string') {
        const clean = item.trim()
        return clean ? { id: `news-${idx}`, title: clean, source: '', sentiment: '', url: null } : null
      }
      if (!item || typeof item !== 'object') return null
      const title = String(item.title ?? item.headline ?? '').trim()
      if (!title) return null
      return {
        id: `news-${idx}`,
        title,
        source: String(item.source ?? item.publisher ?? '').trim(),
        sentiment: String(item.sentiment ?? '').trim(),
        url: safeExternalUrl(item.url ?? item.link),
      }
    })
    .filter(Boolean)

  const summaryRows = Object.entries(raw)
    .filter(([key, value]) => key !== 'items' && key !== 'headlines' && value !== null && value !== undefined && value !== '')
    .map(([key, value]) => ({
      key,
      label: prettyFactKey(key),
      value: formatFactValue(key, value),
    }))

  return { summaryRows, items }
})

const optionSpreadText = computed(() => {
  const o = option.value
  if (!o || o.spread_pct === null) return '—'
  return formatSpreadPct(o.spread_pct)
})

const optionDistanceText = computed(() => {
  const o = option.value
  if (!o) return '—'
  let ref = null
  if (o.underlying_price !== null && o.underlying_price > 0 && o.strike !== null) {
    ref = (o.strike - o.underlying_price) / o.underlying_price
  }
  return formatRatioOrPercent(o.distance_pct, { referenceFraction: ref, defaultFraction: false, signed: true })
})

const optionIvText = computed(() => {
  const o = option.value
  if (!o || o.iv === null) return '—'
  return formatImpliedVolatility(o.iv)
})

const optionIvPctText = computed(() => {
  const o = option.value
  if (!o) return ''
  if (o.iv_percentile !== null) return `${formatIvPercentile(o.iv_percentile)} percentile over ${Math.round(o.iv_history_days ?? 0)} days`
  if (o.iv_recent_rank == null) return 'percentile unknown'
  return `rank ${formatIvPercentile(o.iv_recent_rank)} of the last ${o.iv_samples} samples${o.iv_history_days != null ? ` (${o.iv_history_days} days)` : ''}, not a percentile`
})

function openPaperPlan() {
  if (!paperPlan.value) return
  location.assign(paperPlan.value.href)
}
</script>

<template>
  <article
    class="panel analyzer-result-card"
    :class="[`verdict-${verdict.tone}`, { 'is-expired': expired }]"
    :aria-label="`${result.targetLabel} verdict: ${verdict.label}`"
    data-testid="analyzer-result-card"
  >
    <header class="analyzer-result-header">
      <span class="analyzer-verdict-badge" :class="`verdict-${verdict.tone}`" data-testid="analyzer-verdict-badge">
        <span aria-hidden="true">{{ verdict.icon }}</span>
        <span class="verdict-text">{{ verdict.label }}</span>
      </span>
      <h3>{{ result.targetLabel }}</h3>
      <span class="analyzer-chip analyzer-kind-chip">{{ kindChipLabel }}</span>
      <span class="analyzer-chip" data-testid="analyzer-mode-badge">
        {{ isStockOnly ? 'Stock only' : (portfolioName ? `My portfolio · ${portfolioName}` : 'My portfolio') }}
      </span>
      <span v-if="result.cached" class="analyzer-chip">Cached</span>
      <span class="analyzer-confidence" data-testid="analyzer-confidence">
        <small>Confidence</small>
        <strong class="numeric">{{ confidence.value }}</strong>
        <small>{{ confidence.note }}</small>
      </span>
    </header>

    <p v-if="expired" class="analyzer-expired" role="status" data-testid="analyzer-expired">
      <strong>Out of date.</strong> This verdict used earlier prices and is no longer current.
      <button type="button" :disabled="running" @click="emit('rerun')">Run again</button>
    </p>

    <div class="analyzer-result-body">
      <section
        v-if="primaryReason"
        class="analyzer-primary-box"
        :class="`tone-${categoryMeta.tone}`"
        aria-label="Primary reason and next action"
        data-testid="analyzer-primary-reason"
      >
        <p class="primary-reason">
          <span class="analyzer-chip" :class="`tone-${categoryMeta.tone}`" data-testid="analyzer-category-badge">
            <span aria-hidden="true">{{ categoryMeta.icon }}</span> {{ categoryMeta.label }}
          </span>
          <strong>{{ primaryReason }}</strong>
        </p>
        <div v-if="nextAction?.label || nextAction?.retry_note" class="primary-next-action">
          <p v-if="nextAction?.label"><strong>Next:</strong> {{ nextAction.label }}</p>
          <p v-if="nextAction?.retry_note && !nextAction.retry_helps" class="muted" data-testid="analyzer-retry-note">
            {{ nextAction.retry_note }}
          </p>
          <div class="primary-action-buttons">
            <button
              v-if="nextAction?.retry_helps"
              type="button"
              :disabled="running"
              data-testid="analyzer-retry-btn"
              @click="emit('retry')"
            >
              {{ nextAction.kind === 'refresh_history' ? 'Retry & refresh history' : 'Retry analysis' }}
            </button>
            <button
              v-if="nextAction?.kind === 'switch_stock_only'"
              type="button"
              :disabled="running"
              data-testid="analyzer-switch-stock-only-btn"
              @click="emit('switch-mode', 'stock_only')"
            >
              Analyze in Stock only mode
            </button>
            <button
              v-if="!IS_LIVE && nextAction?.kind === 'switch_portfolio'"
              type="button"
              class="quiet"
              :disabled="running"
              data-testid="analyzer-switch-portfolio-btn"
              @click="emit('switch-mode', 'portfolio')"
            >
              Switch to My portfolio for sizing
            </button>
            <button
              v-if="nextAction?.kind === 'switch_horizon'"
              type="button"
              class="quiet"
              :disabled="running"
              @click="emit('switch-horizon', 'swing')"
            >
              Switch to Swing horizon
            </button>
            <a v-if="nextAction?.kind === 'reauth_schwab'" :href="schwabHref" class="analyzer-inline-link">
              {{ IS_LIVE ? 'Open Accounts / Schwab sign-in →' : 'Open Technical / Schwab settings →' }}
            </a>
          </div>
        </div>
      </section>

      <p v-if="result.headline && result.headline !== primaryReason" class="analyzer-headline" data-testid="analyzer-headline">{{ result.headline }}</p>
      <p v-if="result.reasoning_summary" class="analyzer-summary">{{ result.reasoning_summary }}</p>

      <section v-if="gateView.kind === 'failed'" class="analyzer-gate tone-bad" role="alert" aria-label="Safety gates failed" data-testid="analyzer-gate-failed">
        <p><strong>GATE FAILED</strong> A market limit blocks this trade.</p>
        <ul>
          <li v-for="(failure, idx) in gateView.failures" :key="failure.code + '-' + idx">
            <strong>{{ failure.label }}</strong><span v-if="failure.detail"> — {{ failure.detail }}</span>
          </li>
        </ul>
      </section>
      <section v-else-if="gateView.kind !== 'passed'" class="analyzer-gate tone-info" aria-label="Checks not completed" data-testid="analyzer-gate-incomplete">
        <p v-if="gateView.kind === 'data'"><strong>DATA CHECK INCOMPLETE</strong> The idea was not judged: this data is missing, old or unconfirmed.</p>
        <p v-else-if="gateView.kind === 'portfolio'"><strong>PORTFOLIO NOT READ</strong> No market limit failed, but nothing could be sized.</p>
        <p v-else><strong>SIZING</strong> No market limit failed, but the size does not fit this portfolio.</p>
        <ul>
          <li v-for="(failure, idx) in gateView.failures" :key="failure.code + '-' + idx">
            <strong>{{ failure.label }}</strong><span v-if="failure.detail"> — {{ failure.detail }}</span>
          </li>
        </ul>
      </section>
      <p v-else class="analyzer-gate-passed" data-testid="analyzer-gate-passed"><span aria-hidden="true">✓</span> Safety gates passed</p>

      <section class="analyzer-section" aria-label="Plan levels" :data-testid="isStockOnly ? 'analyzer-reference-levels' : 'analyzer-plan-levels'">
        <h4>{{ isStockOnly ? 'Reference levels' : 'Plan levels' }}</h4>
        <dl class="analyzer-grid">
          <div v-for="cell in levelCells" :key="cell.label"><dt>{{ cell.label }}</dt><dd class="numeric">{{ cell.value }}</dd></div>
        </dl>
        <p v-if="plan.exit_profile_text || risk?.exit_profile_text" class="analyzer-subnote">
          <strong>Exits:</strong> {{ plan.exit_profile_text || risk.exit_profile_text }}
        </p>
        <p v-if="plan.note || risk?.note" class="analyzer-subnote">{{ plan.note || risk.note }}</p>
        <SymbolChart v-if="chartSymbol && !running" :key="chartSymbol + chartInterval" class="analyzer-chart" :symbol="chartSymbol"
                     :interval="chartInterval" :levels="chartLevels" :title="chartSymbol + ' · plan levels'" height="260px" />
      </section>

      <section v-if="!isStockOnly && risk" class="analyzer-section" aria-label="Suggested paper risk and sizing" data-testid="analyzer-portfolio-section">
        <div class="section-heading-inline">
          <h4>Portfolio fit &amp; sizing</h4>
          <span v-if="portfolioAssessment" class="analyzer-chip" :class="portfolioAssessment.status === 'fits' ? 'tone-good' : 'tone-info'">
            {{ FIT_LABELS[portfolioAssessment.status] || 'Does not fit' }}
          </span>
        </div>
        <dl class="analyzer-grid">
          <div v-for="cell in sizingCells" :key="cell.label">
            <dt>{{ cell.label }}</dt><dd class="numeric">{{ cell.value }}<small v-if="cell.note">{{ cell.note }}</small></dd>
          </div>
        </dl>
        <p v-if="portfolioAssessment?.summary" class="analyzer-subnote">{{ portfolioAssessment.summary }}</p>
        <p v-if="risk.small_portfolio_override" class="analyzer-subnote" data-testid="analyzer-override-info">{{ overrideText }}</p>
      </section>

      <div class="analyzer-two-col">
        <section class="analyzer-section" aria-label="Flaws and risks">
          <h4>Flaws &amp; risks</h4>
          <ul v-if="result.flaws.length" class="analyzer-flaws" data-testid="analyzer-flaws">
            <li v-for="(flaw, idx) in result.flaws" :key="idx" :class="`flaw-${flaw.severity}`">
              <span class="flaw-badge" :class="`flaw-${flaw.severity}`">
                <span aria-hidden="true">{{ flaw.icon }}</span>
                {{ flaw.label }}
              </span>
              <span>{{ flaw.text }}</span>
            </li>
          </ul>
          <p v-else class="muted">No specific flaws flagged.</p>
        </section>

        <section class="analyzer-section" aria-label="What would change this verdict">
          <h4>What would change this</h4>
          <ul v-if="result.would_change_if.length" class="analyzer-change-list" data-testid="analyzer-would-change">
            <li v-for="(item, idx) in result.would_change_if" :key="idx">{{ item }}</li>
          </ul>
          <p v-else class="muted">No reversal conditions listed.</p>
        </section>
      </div>

      <section v-if="option" class="analyzer-section" aria-label="Option contract details">
        <div class="section-heading-inline">
          <h4>Contract<template v-if="option.leaps"> · LEAPS</template></h4>
          <span v-if="option.delayed" class="analyzer-chip tone-warn">Delayed quote</span>
        </div>
        <div class="table-scroll">
          <table class="analyzer-option-table" data-testid="analyzer-option-table">
            <thead>
              <tr>
                <th scope="col">Underlying</th>
                <th scope="col">Strike (vs spot)</th>
                <th scope="col">DTE</th>
                <th scope="col">Bid / Ask</th>
                <th scope="col">Spread</th>
                <th scope="col">Volume</th>
                <th scope="col">OI</th>
                <th scope="col">Move to expiry</th>
                <th scope="col">Move over hold</th>
                <th scope="col">Break-even</th>
                <th scope="col">Premium / contract</th>
                <th scope="col">Quote age</th>
                <th scope="col">Source</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td class="numeric">{{ formatMoney(option.underlying_price) }}</td>
                <td class="numeric">{{ formatMoney(option.strike) }} <small>({{ optionDistanceText }})</small></td>
                <td class="numeric">{{ option.dte !== null ? `${formatInteger(option.dte)}d` : '—' }}</td>
                <td class="numeric">{{ formatMoney(option.bid) }} / {{ formatMoney(option.ask) }}</td>
                <td class="numeric">{{ optionSpreadText }}</td>
                <td class="numeric">{{ formatInteger(option.volume) }}</td>
                <td class="numeric">{{ formatInteger(option.open_interest) }}</td>
                <td class="numeric">±{{ formatMoney(option.expected_move) }}</td>
                <td class="numeric">±{{ formatMoney(option.expected_move_hold) }} <small v-if="option.hold_days_used">({{ option.hold_days_used }}d)</small></td>
                <td class="numeric">{{ formatMoney(option.break_even) }}</td>
                <td class="numeric">{{ formatMoney(option.max_loss) }}</td>
                <td class="numeric">{{ formatQuoteAge(option.quote_age_ms) }}</td>
                <td>{{ option.source || '—' }}<span v-if="option.delayed"> (delayed)</span></td>
              </tr>
            </tbody>
          </table>
        </div>
        <dl class="analyzer-grid analyzer-greeks-grid" aria-label="Option Greeks and volatility">
          <div><dt>IV</dt><dd class="numeric">{{ optionIvText }}<small>{{ optionIvPctText }}</small></dd></div>
          <div><dt>Delta</dt><dd class="numeric">{{ formatGreek(option.delta) }}</dd></div>
          <div><dt>Gamma</dt><dd class="numeric">{{ formatGreek(option.gamma) }}</dd></div>
          <div><dt>Theta / day</dt><dd class="numeric">{{ formatGreek(option.theta) }}<small v-if="option.theta_hold_pct != null">{{ option.theta_hold_pct }}% of premium over the hold</small></dd></div>
          <div><dt>Vega</dt><dd class="numeric">{{ formatGreek(option.vega) }}</dd></div>
        </dl>
      </section>

      <div class="analyzer-two-col">
        <section class="analyzer-section" aria-label="Market assessment" data-testid="analyzer-market-assessment">
          <div class="section-heading-inline">
            <h4>Market only</h4>
            <span class="analyzer-chip" :class="`tone-${marketVerdictMeta.tone}`">{{ marketVerdictMeta.label }}</span>
          </div>
          <p class="analyzer-subnote">{{ marketAssessment?.summary || (gate.passed ? 'Market gates passed.' : 'Market gates failed.') }}</p>
          <dl class="supporting-dl">
            <dt>Earnings</dt><dd>{{ earningsText }}</dd>
          </dl>
        </section>
        <section v-if="dataInfo" class="analyzer-section" aria-label="Data availability" data-testid="analyzer-data-availability">
          <div class="section-heading-inline">
            <h4>Data</h4>
            <span class="analyzer-chip" :class="dataInfo.status === 'ok' ? 'tone-good' : 'tone-info'">{{ dataInfo.status.replaceAll('_', ' ') }}</span>
          </div>
          <dl class="supporting-dl">
            <dt>Quote</dt>
            <dd class="numeric">
              {{ dataInfo.quote_source ? dataInfo.quote_source.toUpperCase() : 'Unavailable' }}
              <template v-if="dataInfo.quote_age_ms !== null"> · {{ formatQuoteAge(dataInfo.quote_age_ms) }} old</template>
              <template v-if="dataInfo.quote_delayed"> (delayed)</template>
            </dd>
            <template v-if="dataInfo.quote_as_of">
              <dt>Quote as of</dt>
              <dd class="numeric">{{ formatTimestamp(dataInfo.quote_as_of) }}</dd>
            </template>
            <dt>Session</dt>
            <dd>{{ sessionLabel }}</dd>
            <dt>History</dt>
            <dd class="numeric">{{ historyStatusLabel }}</dd>
            <template v-if="dataInfo.history_as_of">
              <dt>History as of</dt>
              <dd class="numeric">{{ formatTimestamp(dataInfo.history_as_of) }}</dd>
            </template>
            <dt>Verdict cache</dt>
            <dd>{{ result.cached ? 'Cached verdict (reused)' : 'Fresh calculation' }}</dd>
          </dl>
          <ul v-if="dataInfo.missing_coverage?.length" class="missing-coverage-list">
            <li v-for="(item, idx) in dataInfo.missing_coverage" :key="idx">{{ item }}</li>
          </ul>
        </section>
      </div>

      <details class="analyzer-supporting">
        <summary>Supporting market data, backtest evidence &amp; news</summary>
        <div class="supporting-grid">
          <div class="supporting-box">
            <h5>Price, levels &amp; trend</h5>
            <dl v-if="priceRows.length || levelRows.length || trendRows.length" class="supporting-dl">
              <template v-for="row in priceRows" :key="'p-' + row.key">
                <dt>{{ row.label }}</dt><dd class="numeric">{{ row.value }}</dd>
              </template>
              <template v-for="row in levelRows" :key="'l-' + row.key">
                <dt>{{ row.label }}</dt><dd class="numeric">{{ row.value }}</dd>
              </template>
              <template v-for="row in trendRows" :key="'t-' + row.key">
                <dt>{{ row.label }}</dt><dd>{{ row.value }}</dd>
              </template>
            </dl>
            <p v-else class="muted">No price, level, or trend breakdown returned.</p>
          </div>

          <div class="supporting-box">
            <h5>News</h5>
            <dl v-if="newsData.summaryRows.length" class="supporting-dl">
              <template v-for="row in newsData.summaryRows" :key="'n-' + row.key">
                <dt>{{ row.label }}</dt><dd>{{ row.value }}</dd>
              </template>
            </dl>
            <ul v-if="newsData.items.length" class="analyzer-news-list">
              <li v-for="item in newsData.items" :key="item.id">
                <a v-if="item.url" :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.title }}</a>
                <span v-else>{{ item.title }}</span>
                <small v-if="item.source || item.sentiment">
                  {{ [item.source, item.sentiment].filter(Boolean).join(' · ') }}
                </small>
              </li>
            </ul>
            <p v-if="!newsData.summaryRows.length && !newsData.items.length" class="muted">
              No recent news items attached to this target.
            </p>
          </div>
        </div>

        <div v-if="horizon === 'long_term'" class="supporting-backtest" data-testid="long-term-record">
          <h5>Long-term record</h5>
          <dl v-if="longTermRows.length" class="supporting-dl long-term-dl">
            <template v-for="row in longTermRows" :key="'lt-' + row.label">
              <dt>{{ row.label }}</dt><dd class="numeric">{{ row.value }}</dd>
            </template>
          </dl>
          <p class="analyzer-backtest-note"><span>{{ backtest.note || 'Timing-strategy scorecards do not apply to a long-term hold.' }}</span></p>
        </div>
        <div v-else class="supporting-backtest">
          <h5>Backtest evidence</h5>
          <Scorecard v-if="backtest.rawScorecard" :scorecard="backtest.rawScorecard" compact />
          <p v-else class="analyzer-backtest-note">
            <span>{{ backtest.note || 'No historical scorecard is cached for this target and horizon.' }}</span>
            <a v-if="!IS_LIVE" :href="backtestHref" class="analyzer-inline-link">Inspect scorecards in Backtest →</a>
          </p>
        </div>
      </details>

      <footer class="analyzer-result-footer">
        <div class="analyzer-ai-status" data-testid="analyzer-ai-status">
          <span>{{ presentAiStatus(ai) }}<template v-if="ai.used && ai.model"> · <code>{{ ai.model }}</code></template></span>
          <span v-if="ai.overridden_by_gate" class="analyzer-chip tone-bad" data-testid="ai-overruled">AI was overruled by the safety gates</span>
        </div>
        <div class="analyzer-plan-actions">
          <a v-if="isStockOnly" :href="chartLinkHref" class="analyzer-inline-link">Open chart →</a>
          <small v-if="planEligibility.visible && !planEligibility.enabled && planEligibility.reason" class="muted analyzer-plan-reason">{{ planEligibility.reason }}</small>
          <button
            v-if="planEligibility.visible"
            type="button"
            class="primary-action"
            :disabled="!planEligibility.enabled"
            :title="planEligibility.reason"
            data-testid="make-paper-plan-btn"
            @click="openPaperPlan"
          >
            {{ horizon === 'long_term' ? 'Open paper order ticket →' : 'Make a paper plan →' }}
          </button>
        </div>
        <small class="muted analyzer-disclaimer">Decision support only · {{ IS_LIVE ? 'No orders can be placed' : 'Paper trading only' }} · Nothing starts automatically.</small>
      </footer>
    </div>
  </article>
</template>

<style scoped>
.analyzer-chart { margin-top: 10px; }
/* Dense terminal card: hairline rules, tabular figures, color only for state. Both themes share the variables. */
.analyzer-result-card {
  --az-line: #dfe6df; --az-soft: #f7f9f7; --az-text: #1f342b; --az-muted: #5c7065;
  --az-good: #15803d; --az-good-soft: #ecfdf3; --az-warn: #a34a06; --az-warn-soft: #fffbeb;
  --az-bad: #b91c1c; --az-bad-soft: #fef2f2; --az-info: #075985; --az-info-soft: #f0f7fb;
  margin-bottom: 12px; border-left: 3px solid var(--az-warn); border-radius: 4px; color: var(--az-text); font-size: 12px;
}
[data-theme=dark] #app .analyzer-result-card {
  --az-line: #2a2a2a; --az-soft: #141414; --az-text: #e5e5e5; --az-muted: #a3a3a3;
  --az-good: #4ade80; --az-good-soft: #0b1f13; --az-warn: #fbbf24; --az-warn-soft: #1f1806;
  --az-bad: #f87171; --az-bad-soft: #240d0d; --az-info: #7dd3fc; --az-info-soft: #0a1a24;
}
.analyzer-result-card.verdict-good { border-left-color: var(--az-good); }
.analyzer-result-card.verdict-bad { border-left-color: var(--az-bad); }
.analyzer-result-card.is-expired { border-left-color: var(--az-muted); }

.analyzer-result-header { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; padding: 8px 12px; border-bottom: 1px solid var(--az-line); }
.analyzer-result-header h3 { margin: 0; font-size: 15px; font-weight: 700; }
.analyzer-verdict-badge { display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px; border-radius: 3px; font-size: 13px; font-weight: 800; letter-spacing: 0.5px; }
.analyzer-verdict-badge, #app .analyzer-verdict-badge span { color: #ffffff; }
.analyzer-verdict-badge.verdict-good { background: #15803d; }
.analyzer-verdict-badge.verdict-warn { background: #a34a06; }
.analyzer-verdict-badge.verdict-bad { background: #b91c1c; }
.is-expired .analyzer-verdict-badge { background: #6b7280; }
.analyzer-confidence { display: inline-flex; align-items: baseline; gap: 6px; margin-left: auto; }
.analyzer-confidence strong { font-size: 13px; }
.analyzer-confidence small { font-size: 11px; color: var(--az-muted); }

.analyzer-chip { display: inline-flex; align-items: center; gap: 4px; padding: 1px 6px; border: 1px solid var(--az-line); border-radius: 3px; font-size: 11px; font-weight: 600; color: var(--az-muted); white-space: nowrap; }
.tone-good { --tone: var(--az-good); --tone-soft: var(--az-good-soft); }
.tone-warn { --tone: var(--az-warn); --tone-soft: var(--az-warn-soft); }
.tone-bad { --tone: var(--az-bad); --tone-soft: var(--az-bad-soft); }
.tone-info { --tone: var(--az-info); --tone-soft: var(--az-info-soft); }
#app .analyzer-chip:is(.tone-good, .tone-warn, .tone-bad, .tone-info) { color: var(--tone); border-color: var(--tone); background: var(--tone-soft); }
#app .analyzer-chip:is(.tone-good, .tone-warn, .tone-bad, .tone-info) span { color: inherit; }

.analyzer-expired { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin: 0; padding: 6px 12px; border-bottom: 1px solid var(--az-line); background: var(--az-soft); }
.analyzer-expired button { min-height: 0; padding: 3px 9px; font-size: 12px; }

.analyzer-result-body { display: grid; gap: 10px; padding: 10px 12px; }
.analyzer-primary-box, .analyzer-gate { display: grid; gap: 4px; padding: 7px 10px; border: 1px solid var(--az-line); border-left: 3px solid var(--tone); border-radius: 3px; background: var(--tone-soft); }
.analyzer-primary-box p, .analyzer-gate p { margin: 0; line-height: 1.4; }
.primary-reason { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px 8px; font-size: 13px; }
.primary-next-action { display: grid; gap: 3px; }
.primary-action-buttons { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.primary-action-buttons:empty { display: none; }
.primary-action-buttons button { min-height: 0; padding: 4px 10px; font-size: 12px; }
#app .analyzer-gate > p > strong { color: var(--tone); letter-spacing: 0.4px; }
.analyzer-gate ul { margin: 0; padding-left: 16px; display: grid; gap: 2px; }
#app .analyzer-gate-passed { margin: 0; font-weight: 600; color: var(--az-good); }
#app .analyzer-gate-passed span { color: inherit; }
.analyzer-headline { margin: 0; font-size: 13px; font-weight: 600; }
.analyzer-summary { margin: 0; line-height: 1.45; color: var(--az-muted); }

.analyzer-section { min-width: 0; }
.analyzer-section h4 { margin: 0 0 4px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.6px; color: var(--az-muted); }
.section-heading-inline { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 4px; }
.section-heading-inline h4 { margin: 0; }
.analyzer-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(128px, 1fr)); gap: 1px; margin: 0; padding: 1px; }
.analyzer-grid > div { padding: 5px 8px; background: var(--az-soft); box-shadow: 0 0 0 1px var(--az-line); }
.analyzer-grid dt { margin: 0; font-size: 11px; text-transform: none; color: var(--az-muted); }
.analyzer-grid dd { margin: 0; font-size: 13px; font-weight: 650; }
.analyzer-grid dd small { display: block; font-size: 11px; font-weight: 400; line-height: 1.3; color: var(--az-muted); }
.analyzer-subnote { margin: 4px 0 0; font-size: 12px; line-height: 1.4; color: var(--az-muted); }

.analyzer-two-col, .supporting-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 16px; }
@media (max-width: 780px) {
  .analyzer-two-col, .supporting-grid { grid-template-columns: minmax(0, 1fr); }
  .analyzer-confidence { margin-left: 0; }
}
.analyzer-flaws { list-style: none; margin: 0; padding: 0; }
.analyzer-flaws li { display: grid; grid-template-columns: 74px minmax(0, 1fr); gap: 8px; padding: 4px 0; border-top: 1px solid var(--az-line); line-height: 1.4; }
.analyzer-flaws li:first-child { border-top: 0; }
.flaw-badge { font-size: 11px; font-weight: 700; }
#app .flaw-badge, #app .flaw-badge span { color: var(--az-muted); }
#app .flaw-badge.flaw-high, #app .flaw-badge.flaw-high span { color: var(--az-bad); }
#app .flaw-badge.flaw-medium, #app .flaw-badge.flaw-medium span { color: var(--az-warn); }
.analyzer-change-list { margin: 0; padding-left: 16px; display: grid; gap: 4px; line-height: 1.4; }

.analyzer-option-table { font-size: 12px; }
.analyzer-option-table th, .analyzer-option-table td { padding: 4px 8px; text-align: right; white-space: nowrap; }
.analyzer-option-table th:first-child, .analyzer-option-table td:first-child { text-align: left; }
.table-scroll + .analyzer-grid { margin-top: 6px; }

.analyzer-supporting { padding: 6px 10px; border: 1px solid var(--az-line); border-radius: 3px; }
.analyzer-supporting summary { cursor: pointer; font-size: 12px; font-weight: 650; }
.supporting-grid { margin-top: 8px; }
.supporting-box h5, .supporting-backtest h5 { margin: 0 0 4px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--az-muted); }
.supporting-dl { display: grid; grid-template-columns: minmax(0, auto) minmax(0, 1fr); gap: 2px 10px; margin: 0; }
.supporting-dl dt { margin: 0; font-size: 12px; text-transform: none; color: var(--az-muted); }
.supporting-dl dd { margin: 0; font-size: 12px; font-weight: 600; text-align: right; overflow-wrap: anywhere; }
.missing-coverage-list { margin: 4px 0 0; padding-left: 16px; display: grid; gap: 2px; color: var(--az-muted); }
.analyzer-news-list { margin: 6px 0 0; padding-left: 16px; display: grid; gap: 4px; }
.analyzer-news-list small { display: block; }
.supporting-backtest { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--az-line); }
.analyzer-backtest-note { margin: 0; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 12px; }
.analyzer-inline-link { font-weight: 600; text-decoration: underline; }

.analyzer-result-footer { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 14px; padding-top: 8px; border-top: 1px solid var(--az-line); }
.analyzer-ai-status, .analyzer-plan-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; }
.analyzer-disclaimer { flex-basis: 100%; font-size: 11px; }
</style>
