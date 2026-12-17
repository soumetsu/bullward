<script setup>
import { computed } from 'vue'
import Scorecard from './Scorecard.vue'
import { routeHref } from '../routes'
import {
  buildPaperPlanPayload,
  canMakePaperPlan,
  formatConfidence,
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
  presentResultVerdict,
  prettyFactKey,
} from '../analyzer'

const props = defineProps({
  result: { type: Object, required: true },
  horizon: { type: String, default: 'intraday' },
})

const gate = computed(() => normalizeGate(props.result?.gate))
const verdict = computed(() => presentResultVerdict({ ...props.result, gate: gate.value }))
const risk = computed(() => props.result?.risk ?? {
  equity: null,
  risk_pct: null,
  risk_dollars: null,
  quantity: null,
  entry: null,
  stop: null,
  target: null,
  max_loss: null,
  break_even: null,
  exit_profile: null,
  exit_profile_text: '',
  note: null,
})
const option = computed(() => props.result.facts?.option ?? null)
const backtest = computed(() => props.result.facts?.backtest ?? { scorecard: null, rawScorecard: null, note: '' })
const ai = computed(() => props.result.ai ?? { used: false, model: null, overridden_by_gate: false, error: null })

const planEligibility = computed(() => canMakePaperPlan(props.result, { horizon: props.horizon }))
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
const paperPlan = computed(() => buildPaperPlanPayload(props.result, { horizon: props.horizon }))
const backtestHref = routeHref('backtest')

const isOptionTarget = computed(() => props.result.target?.kind === 'option')
const isShortStock = computed(() => !isOptionTarget.value && props.result.target?.side === 'short')
const kindChipLabel = computed(() => (isOptionTarget.value ? 'Option' : isShortStock.value ? 'Short Stock / ETF' : 'Stock / ETF'))
const unitLabel = computed(() => (isOptionTarget.value ? 'contracts' : 'shares'))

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

const priceRows = computed(() => objectEntries(props.result.facts?.price))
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
  if (!o || o.iv_percentile === null) return '—'
  return formatIvPercentile(o.iv_percentile)
})

function openPaperPlan() {
  if (!paperPlan.value) return
  location.assign(paperPlan.value.href)
}
</script>

<template>
  <article
    class="panel analyzer-result-card"
    :class="`verdict-${verdict.tone}`"
    :aria-label="`${result.targetLabel} verdict: ${verdict.label}`"
    data-testid="analyzer-result-card"
  >
    <header class="analyzer-result-header" :class="`verdict-${verdict.tone}`">
      <div class="analyzer-verdict-row">
        <span
          class="analyzer-verdict-badge"
          :class="`verdict-${verdict.tone}`"
          data-testid="analyzer-verdict-badge"
        >
          <span class="verdict-icon" aria-hidden="true">{{ verdict.icon }}</span>
          <span class="verdict-text">{{ verdict.label }}</span>
        </span>
        <div class="analyzer-target-title">
          <h3>{{ result.targetLabel }}</h3>
          <span class="analyzer-kind-chip">{{ kindChipLabel }}</span>
        </div>
      </div>
      <div class="analyzer-confidence" data-testid="analyzer-confidence">
        <span class="confidence-label">Confidence</span>
        <strong class="numeric">{{ formatConfidence(result.confidence) }}</strong>
      </div>
    </header>

    <div class="analyzer-result-body">
      <p class="analyzer-headline" data-testid="analyzer-headline">{{ result.headline }}</p>
      <p v-if="result.reasoning_summary" class="analyzer-summary">{{ result.reasoning_summary }}</p>

      <section
        v-if="!gate.passed"
        class="analyzer-gate-failed"
        role="alert"
        aria-label="Safety gates failed"
        data-testid="analyzer-gate-failed"
      >
        <div class="gate-failed-title">
          <span aria-hidden="true">✕</span>
          <strong>GATE FAILED</strong>
          <span>Safety gates blocked an actionable verdict.</span>
        </div>
        <ul v-if="gate.failures.length" class="gate-failure-list">
          <li v-for="(failure, idx) in gate.failures" :key="failure.code + '-' + idx">
            <strong>{{ failure.label }}</strong>
            <span v-if="failure.detail"> — {{ failure.detail }}</span>
            <code v-if="failure.code && failure.code !== failure.label">{{ failure.code }}</code>
          </li>
        </ul>
      </section>
      <p v-else class="analyzer-gate-passed" data-testid="analyzer-gate-passed">
        <span aria-hidden="true">✓</span> Safety gates passed
      </p>

      <section class="analyzer-section" aria-label="Suggested paper risk and sizing">
        <h4>Suggested risk &amp; sizing (paper only)</h4>
        <dl class="analyzer-risk-grid">
          <div>
            <dt>Risk budget</dt>
            <dd class="numeric">{{ formatMoney(risk.risk_dollars) }}</dd>
          </div>
          <div>
            <dt>Risk % of equity</dt>
            <dd class="numeric">{{ risk.risk_pct !== null ? formatPercent(risk.risk_pct, { isFraction: true }) : '—' }}</dd>
          </div>
          <div>
            <dt>Suggested size</dt>
            <dd class="numeric">{{ risk.quantity !== null ? `${formatInteger(risk.quantity)} ${unitLabel}` : '—' }}</dd>
          </div>
          <div>
            <dt>Entry</dt>
            <dd class="numeric">{{ formatMoney(risk.entry) }}</dd>
          </div>
          <div>
            <dt>Stop</dt>
            <dd class="numeric">{{ formatMoney(risk.stop) }}</dd>
          </div>
          <div>
            <dt>Target</dt>
            <dd class="numeric">{{ formatMoney(risk.target) }}</dd>
          </div>
          <div>
            <dt>Max loss</dt>
            <dd class="numeric">{{ formatMoney(risk.max_loss) }}</dd>
          </div>
          <div v-if="risk.break_even !== null">
            <dt>Break-even</dt>
            <dd class="numeric">{{ formatMoney(risk.break_even) }}</dd>
          </div>
          <div v-if="risk.equity !== null">
            <dt>Paper equity</dt>
            <dd class="numeric">{{ formatMoney(risk.equity) }}</dd>
          </div>
        </dl>
        <p v-if="risk.exit_profile_text" class="analyzer-subnote">
          <strong>Exit profile:</strong> {{ risk.exit_profile_text }}
        </p>
        <p v-if="risk.note" class="analyzer-subnote">{{ risk.note }}</p>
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
          <h4>Option contract snapshot</h4>
          <span v-if="option.delayed" class="analyzer-delayed-chip">
            <span aria-hidden="true">⚠</span> Delayed quote
          </span>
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
                <th scope="col">IV (Pct)</th>
                <th scope="col">Expected move</th>
                <th scope="col">Break-even</th>
                <th scope="col">Max loss</th>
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
                <td class="numeric">{{ optionIvText }} <small v-if="option.iv_percentile !== null">({{ optionIvPctText }})</small></td>
                <td class="numeric">{{ formatMoney(option.expected_move) }}</td>
                <td class="numeric">{{ formatMoney(option.break_even) }}</td>
                <td class="numeric">{{ formatMoney(option.max_loss) }}</td>
                <td class="numeric">{{ formatQuoteAge(option.quote_age_ms) }}</td>
                <td>{{ option.source || '—' }}<span v-if="option.delayed"> (delayed)</span></td>
              </tr>
            </tbody>
          </table>
        </div>
        <dl class="analyzer-greeks-grid" aria-label="Option Greeks">
          <div><dt>Delta</dt><dd class="numeric">{{ formatGreek(option.delta) }}</dd></div>
          <div><dt>Gamma</dt><dd class="numeric">{{ formatGreek(option.gamma) }}</dd></div>
          <div><dt>Theta</dt><dd class="numeric">{{ formatGreek(option.theta) }}</dd></div>
          <div><dt>Vega</dt><dd class="numeric">{{ formatGreek(option.vega) }}</dd></div>
        </dl>
      </section>

      <details class="analyzer-supporting" open>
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
            <h5>News &amp; catalysts</h5>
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
            <a :href="backtestHref" class="analyzer-inline-link">Inspect scorecards in Backtest →</a>
          </p>
        </div>
      </details>

      <footer class="analyzer-result-footer">
        <div class="analyzer-ai-status" data-testid="analyzer-ai-status">
          <span v-if="ai.used" class="ai-used-line">
            <span class="ai-star" aria-hidden="true"></span>
            AI review used<template v-if="ai.model"> · <code>{{ ai.model }}</code></template>
          </span>
          <span v-else class="ai-fallback-line">
            Deterministic fallback (Tier 1 rules only)
            <template v-if="ai.error"> · {{ ai.error }}</template>
          </span>
          <span v-if="ai.overridden_by_gate" class="ai-overruled-badge" data-testid="ai-overruled">
            <span aria-hidden="true">⚠</span> AI was overruled by the safety gates
          </span>
        </div>

        <div class="analyzer-plan-actions">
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
          <small
            v-if="planEligibility.visible && !planEligibility.enabled && planEligibility.reason"
            class="analyzer-plan-reason"
          >
            {{ planEligibility.reason }}
          </small>
          <small class="analyzer-disclaimer">
            Decision support only · Paper trading only · Nothing starts automatically.
          </small>
        </div>
      </footer>
    </div>
  </article>
</template>

<style scoped>
.analyzer-result-card {
  margin-bottom: 18px;
  border-width: 1px;
}
.analyzer-result-card.verdict-good { border-color: #86c79c; }
.analyzer-result-card.verdict-warn { border-color: #e6c273; }
.analyzer-result-card.verdict-bad { border-color: #e4a1a1; }

.analyzer-result-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px 18px;
  padding: 14px 20px;
  border-bottom: 1px solid #dfe6df;
}
.analyzer-result-header.verdict-good { background: #ecfdf3; border-bottom-color: #b7e4c7; color: #14532d; }
.analyzer-result-header.verdict-warn { background: #fffbeb; border-bottom-color: #f1d08a; color: #78350f; }
.analyzer-result-header.verdict-bad { background: #fef2f2; border-bottom-color: #f3b0b0; color: #7f1d1d; }

.analyzer-verdict-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.analyzer-verdict-badge {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 14px;
  border-radius: 8px;
  font-size: 16px;
  font-weight: 800;
  letter-spacing: 0.7px;
}
.analyzer-verdict-badge.verdict-good { background: #15803d; color: #ffffff; }
.analyzer-verdict-badge.verdict-warn { background: #b45309; color: #ffffff; }
.analyzer-verdict-badge.verdict-bad { background: #b91c1c; color: #ffffff; }
.verdict-icon { font-size: 17px; line-height: 1; }

.analyzer-target-title {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
}
.analyzer-target-title h3 {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
}
.analyzer-kind-chip {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid currentColor;
  opacity: 0.85;
}
.analyzer-confidence {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
}
.confidence-label {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.8px;
  opacity: 0.85;
}
.analyzer-confidence strong {
  font-size: 20px;
  font-weight: 700;
}

.analyzer-result-body {
  padding: 18px 20px;
  display: grid;
  gap: 16px;
}
.analyzer-headline {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  line-height: 1.4;
}
.analyzer-summary {
  margin: -6px 0 0;
  font-size: 14px;
  line-height: 1.5;
  color: #465b50;
}

.analyzer-gate-failed {
  padding: 12px 16px;
  border: 1px solid #dc2626;
  border-left: 5px solid #b91c1c;
  border-radius: 8px;
  background: #fef2f2;
  color: #7f1d1d;
}
.gate-failed-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 14px;
  margin-bottom: 6px;
}
.gate-failure-list {
  margin: 6px 0 0;
  padding-left: 20px;
  display: grid;
  gap: 5px;
  font-size: 13px;
}
.gate-failure-list code {
  margin-left: 6px;
  font-size: 11px;
  opacity: 0.85;
}
.analyzer-gate-passed {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: #15803d;
}

.analyzer-section h4 {
  margin: 0 0 10px;
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: 1px;
  color: #5c7065;
}
.section-heading-inline {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.section-heading-inline h4 { margin: 0; }

.analyzer-risk-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
  gap: 12px 16px;
  margin: 0;
  padding: 12px 14px;
  border: 1px solid #e4ebe5;
  border-radius: 8px;
  background: #fafbf9;
}
.analyzer-risk-grid dt {
  font-size: 11px;
  text-transform: none;
  color: #6a7b70;
  margin: 0 0 3px;
}
.analyzer-risk-grid dd {
  font-size: 16px;
  font-weight: 650;
  margin: 0;
}
.analyzer-subnote {
  margin: 8px 0 0;
  font-size: 13px;
  color: #536a5e;
}

.analyzer-two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}
@media (max-width: 780px) {
  .analyzer-two-col { grid-template-columns: minmax(0, 1fr); }
}

.analyzer-flaws {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
}
.analyzer-flaws li {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 13px;
  line-height: 1.45;
  padding: 7px 10px;
  border-radius: 6px;
  border: 1px solid #e4ebe5;
  background: #fafbf9;
}
.flaw-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex: none;
  padding: 1px 7px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
}
.flaw-badge.flaw-high { background: #fee2e2; color: #991b1b; }
.flaw-badge.flaw-medium { background: #fef3c7; color: #92400e; }
.flaw-badge.flaw-low { background: #e8efe9; color: #385146; }

.analyzer-change-list {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 6px;
  font-size: 13px;
  line-height: 1.45;
}

.analyzer-delayed-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  background: #fef3c7;
  color: #92400e;
  border: 1px solid #f1d08a;
}

.analyzer-option-table {
  font-size: 12px;
}
.analyzer-option-table th,
.analyzer-option-table td {
  padding: 8px 10px;
  text-align: right;
}
.analyzer-option-table th:first-child,
.analyzer-option-table td:first-child {
  text-align: left;
}
.analyzer-greeks-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin: 10px 0 0;
  padding: 10px 14px;
  border: 1px solid #e4ebe5;
  border-radius: 8px;
  background: #fafbf9;
}
.analyzer-greeks-grid dt {
  font-size: 11px;
  color: #6a7b70;
  margin: 0 0 2px;
}
.analyzer-greeks-grid dd {
  font-size: 15px;
  font-weight: 600;
  margin: 0;
}

.analyzer-supporting {
  border: 1px solid #e4ebe5;
  border-radius: 8px;
  padding: 10px 14px;
  background: #fcfdfb;
}
.analyzer-supporting summary {
  cursor: pointer;
  font-size: 13px;
  font-weight: 650;
  color: #284c3f;
}
.supporting-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  margin-top: 12px;
}
@media (max-width: 780px) {
  .supporting-grid { grid-template-columns: minmax(0, 1fr); }
}
.supporting-box h5,
.supporting-backtest h5 {
  margin: 0 0 8px;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.8px;
  color: #6a7b70;
}
.supporting-dl {
  display: grid;
  grid-template-columns: minmax(0, auto) minmax(0, 1fr);
  gap: 5px 12px;
  margin: 0;
  font-size: 12px;
}
.supporting-dl dt {
  margin: 0;
  font-size: 12px;
  text-transform: none;
  color: #6a7b70;
}
.supporting-dl dd {
  margin: 0;
  font-size: 12px;
  font-weight: 600;
  text-align: right;
  overflow-wrap: anywhere;
}
.analyzer-news-list {
  margin: 8px 0 0;
  padding-left: 16px;
  display: grid;
  gap: 6px;
  font-size: 12px;
}
.analyzer-news-list small {
  display: block;
  margin-top: 2px;
}
.supporting-backtest {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid #e4ebe5;
}
.analyzer-backtest-note {
  margin: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  font-size: 13px;
  color: #536a5e;
}
.analyzer-inline-link {
  font-weight: 600;
  text-decoration: underline;
}

.analyzer-result-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px 18px;
  padding-top: 14px;
  border-top: 1px solid #e4ebe5;
}
.analyzer-ai-status {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  font-size: 12px;
  color: #536a5e;
}
.ai-overruled-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border-radius: 6px;
  background: #fee2e2;
  color: #991b1b;
  font-weight: 700;
  font-size: 12px;
}
.analyzer-plan-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px 14px;
}
.analyzer-plan-reason {
  font-size: 12px;
  color: #78350f;
}
.analyzer-disclaimer {
  font-size: 11px;
  color: #6a7b70;
}
</style>
