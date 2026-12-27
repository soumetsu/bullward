<script setup>
import { computed } from 'vue'
import {
  formatEvidenceScope,
  formatExitProfile,
  formatFolds,
  formatMoney,
  formatParams,
  formatPercent,
  formatPeriod,
  formatProfitFactor,
  formatR,
  formatRatePercent,
  formatRatio,
  formatSignedMoney,
  formatSignedPercent,
  getHorizon,
  intervalLabel,
  metricTone,
  normalizeScorecard,
  scorecardVerdict,
} from '../horizons'
import { formatCostProfile } from '../scorecardCosts'
import { formatBenchmark } from '../scorecardBenchmark'

const props = defineProps({
  scorecard: { type: Object, required: true },
  compact: Boolean,
})

const card = computed(() => normalizeScorecard(props.scorecard))
const verdict = computed(() => scorecardVerdict(card.value))
const scopeText = computed(() => formatEvidenceScope(card.value.evidenceScope))
const horizonInfo = computed(() => getHorizon(card.value.horizon))
const paramsText = computed(() => formatParams(card.value.params))
const exitText = computed(() => formatExitProfile(card.value.exitProfile))
const periodText = computed(() => formatPeriod(card.value.period))
const benchmarkLine = computed(() => formatBenchmark(props.scorecard?.benchmark))
const costText = computed(() => formatCostProfile(props.scorecard?.cost_profile, card.value.symbol))
const foldsText = computed(() => formatFolds(card.value.metrics.folds_positive, card.value.metrics.folds_total))

const metricCells = computed(() => {
  const m = card.value.metrics
  return [
    { label: 'Net after tax', value: formatSignedMoney(m.net_pnl_after_tax), tone: metricTone(m.net_pnl_after_tax) },
    { label: 'Net pre-tax', value: formatSignedMoney(m.net_pnl), tone: metricTone(m.net_pnl) },
    { label: 'Tax', value: formatMoney(m.tax), tone: '' },
    { label: 'Return', value: formatSignedPercent(m.return_pct), tone: metricTone(m.return_pct) },
    { label: 'Profit factor', value: formatProfitFactor(m.profit_factor), tone: '' },
    { label: 'Max drawdown', value: formatPercent(m.max_drawdown_pct), tone: '' },
    { label: 'Trades', value: m.trades === null ? '—' : String(Math.round(m.trades)), tone: '' },
    { label: 'Win rate', value: formatPercent(m.win_rate), tone: '' },
    { label: 'Expectancy', value: formatR(m.expectancy_r), tone: metricTone(m.expectancy_r) },
    { label: 'Sharpe / Sortino', value: `${formatRatio(m.sharpe)} / ${formatRatio(m.sortino)}`, tone: '' },
    { label: 'Cost drag', value: formatPercent(m.cost_drag_pct), tone: '' },
    { label: 'Folds positive', value: foldsText.value, tone: '' },
  ]
})
</script>

<template>
  <article
    class="scorecard"
    :class="[verdict.key, { compact }]"
    :aria-label="`${card.strategy || 'Strategy'} scorecard: ${verdict.label.toLowerCase()}`"
    data-testid="strategy-scorecard"
  >
    <header class="scorecard-header" :class="verdict.key">
      <div class="scorecard-title">
        <span class="scorecard-badge" :class="verdict.key" data-testid="scorecard-verdict">
          <span aria-hidden="true">{{ verdict.mark }}</span>
          {{ verdict.label }}
        </span>
        <strong>{{ card.strategy || 'Unnamed strategy' }}</strong>
        <span v-if="card.symbol" class="scorecard-meta">{{ card.symbol }}</span>
        <span class="scorecard-meta">{{ horizonInfo.label }} · {{ intervalLabel(card.interval) }}</span>
      </div>
      <div class="scorecard-submeta">
        <span>Tax {{ formatRatePercent(card.taxRate) }}</span>
        <span v-if="card.metrics.trials !== null">· {{ Math.round(card.metrics.trials) }} trials</span>
        <span v-if="periodText">· {{ periodText }}</span>
      </div>
    </header>

    <ul v-if="card.evidenceReasons.length" class="scorecard-evidence" aria-label="Why automatic selection does not use this result"
        data-testid="scorecard-evidence">
      <li v-for="reason in card.evidenceReasons" :key="reason">{{ reason }}</li>
    </ul>

    <div v-if="paramsText || exitText" class="scorecard-config">
      <span v-if="paramsText"><strong>Params:</strong> {{ paramsText }}</span>
      <span v-if="exitText"><strong>Exit:</strong> {{ exitText }}</span>
    </div>

    <ul v-if="card.checks.length" class="scorecard-checks" aria-label="Validation checks">
      <li v-for="check in card.checks" :key="check.name" :class="check.ok ? 'check-ok' : 'check-fail'">
        <span class="check-mark" aria-hidden="true">{{ check.ok ? '✓' : '✗' }}</span>
        <span class="check-status sr-only">{{ check.ok ? 'Passed:' : 'Failed:' }}</span>
        <span class="check-label">{{ check.label }}</span>
        <span class="check-values numeric">{{ check.valueText }} <small>(bar {{ check.thresholdText }})</small></span>
      </li>
    </ul>
    <p v-else class="scorecard-empty">No individual check breakdown provided.</p>

    <dl class="scorecard-metrics">
      <div v-for="cell in metricCells" :key="cell.label">
        <dt>{{ cell.label }}</dt>
        <dd class="numeric" :class="cell.tone">{{ cell.value }}</dd>
      </div>
    </dl>

    <p v-if="costText" class="scorecard-costs" data-testid="scorecard-costs">{{ costText }}</p>
    <p v-if="benchmarkLine" class="scorecard-costs scorecard-benchmark" :class="{ warn: benchmarkLine.warn }"
       data-testid="scorecard-benchmark">{{ benchmarkLine.text }}</p>

    <p v-if="scopeText" class="scorecard-costs scorecard-benchmark" :class="{ warn: card.evidenceWarnings.length }"
       data-testid="scorecard-scope">{{ scopeText }}</p>

    <ul v-if="card.notes.length" class="scorecard-notes" aria-label="Scorecard notes">
      <li v-for="(note, index) in card.notes" :key="index">{{ note }}</li>
    </ul>
  </article>
</template>

<style scoped>
.scorecard {
  border: 1px solid var(--term-border);
  border-radius: 8px;
  background: var(--term-surface);
  color: var(--term-text);
  overflow: hidden;
}
.scorecard.passed {
  border-color: var(--term-pos);
}
.scorecard.weak {
  border-color: var(--term-warn-border);
}
.scorecard.failed {
  border-color: var(--term-sell);
}
.scorecard-header {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px 14px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--term-border);
}
.scorecard-header.passed {
  background: var(--term-buy-soft);
  border-bottom-color: var(--term-pos);
  color: var(--term-text);
}
.scorecard-header.weak {
  background: var(--term-warn-soft);
  border-bottom-color: var(--term-warn-border);
  color: var(--term-text);
}
.scorecard-evidence {
  margin: 0;
  padding: 8px 14px 8px 30px;
  font-size: 12px;
  color: var(--term-text);
  background: var(--term-warn-soft);
  border-bottom: 1px solid var(--term-warn-border);
}
.scorecard-header.failed {
  background: var(--term-sell-soft);
  border-bottom-color: var(--term-sell);
  color: var(--term-text);
}
.scorecard-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 14px;
}
.scorecard-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.6px;
}
.scorecard-badge.passed {
  background: #15803d;
  color: #ffffff;
}
.scorecard-badge.weak {
  background: #b45309;
  color: #ffffff;
}
.scorecard-badge.failed {
  background: #b91c1c;
  color: #ffffff;
}
.scorecard-meta {
  font-size: 12px;
  font-weight: 500;
  opacity: 0.9;
}
.scorecard-submeta {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  opacity: 0.85;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.scorecard-config {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  padding: 8px 14px;
  font-size: 12px;
  border-bottom: 1px solid var(--term-border);
  color: var(--term-text-muted);
}
.scorecard-checks {
  list-style: none;
  margin: 0;
  padding: 10px 14px;
  display: grid;
  gap: 5px;
  border-bottom: 1px solid var(--term-border);
}
.scorecard-checks li {
  display: flex;
  align-items: baseline;
  gap: 7px;
  font-size: 12px;
  flex-wrap: wrap;
}
.scorecard-checks .check-mark {
  font-weight: 700;
  width: 14px;
  flex: none;
}
.scorecard-checks li.check-ok .check-mark {
  color: var(--term-pos);
}
.scorecard-checks li.check-fail {
  color: var(--term-neg);
  font-weight: 600;
}
.scorecard-checks li.check-fail .check-mark {
  color: var(--term-neg);
}
.scorecard-checks .check-label {
  flex: 1 1 140px;
}
.scorecard-checks .check-values {
  font-weight: 600;
}
.scorecard-checks .check-values small {
  font-weight: 400;
}
.scorecard-empty {
  margin: 0;
  padding: 10px 14px;
  font-size: 12px;
  color: var(--term-text-muted);
  border-bottom: 1px solid var(--term-border);
}
.scorecard-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 10px 14px;
  margin: 0;
  padding: 10px 14px;
}
.scorecard.compact .scorecard-metrics {
  grid-template-columns: repeat(auto-fit, minmax(105px, 1fr));
  gap: 8px 12px;
}
.scorecard-metrics dt {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  color: var(--term-text-muted);
  margin: 0 0 2px;
}
.scorecard-metrics dd {
  font-size: 14px;
  font-weight: 600;
  margin: 0;
}
.scorecard-costs {
  margin: 0;
  padding: 6px 14px;
  font-size: 11px;
  color: var(--term-text-muted);
  border-top: 1px solid var(--term-border);
}
.scorecard-benchmark {
  border-top: none;
  padding-top: 0;
}
.scorecard-benchmark.warn {
  color: var(--term-warn);
}
.scorecard-notes {
  margin: 0;
  padding: 8px 14px 10px 28px;
  border-top: 1px solid var(--term-border);
  font-size: 12px;
  color: var(--term-text-muted);
  display: grid;
  gap: 3px;
}
</style>
