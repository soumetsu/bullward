<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef } from 'vue'
import { postJson, requestJson } from '../api'
import {
  COST_FIELDS, RISK_FIELDS, buildRequest, equityGeometry, metricRows, money, planSummary, pollJob,
  strategyOptions, tone, validateForm,
} from '../backtestView'
import Scorecard from './Scorecard.vue'
import {
  HORIZON_LIST,
  buildComparisonRows,
  extractComparisonSymbols,
  fetchRecommendations,
  intervalLabel,
} from '../horizons'

const recordings = ref([])
const recording = ref(null)
const start = ref('')
const end = ref('')
const short = ref(2)
const long = ref(3)
const interval = ref(1)
const strategy = ref('sma')
const catalog = shallowRef(null)
const settings = reactive({ zero_dte: false, flatten_time: '15:30', flatten_eod: true, allow_short: false, train_days: 5 })
const busy = ref(false)
const error = ref('')
const result = shallowRef(null)
const showTrades = ref(false)
const options = computed(() => strategyOptions(catalog.value))
const report = computed(() => result.value?.report ?? null)
const rows = computed(() => metricRows(report.value?.metrics))
const geometry = computed(() => equityGeometry(report.value?.equity_curve))
const plan = computed(() => planSummary(report.value?.plan))
const trades = computed(() => {
  const list = report.value?.trades ?? []
  return showTrades.value ? list : list.slice(0, 10)
})
const utc = value => value?.slice(0, 19).replace('T', ' ') ?? '—'
const price = value => value === null || value === undefined ? '—' : Number(value).toFixed(4)

// Side-by-side scorecard comparison across horizons from /api/recommendations
const comparisonPayloads = ref([])
const comparisonLoading = ref(false)
const comparisonHorizon = ref('all')
const comparisonSymbol = ref('all')
const comparisonSort = ref('net_after_tax')
const comparisonIncludeFailing = ref(true)
const inspectedIds = ref(new Set())
let comparisonAbort = null

const comparisonAvailable = computed(() => comparisonPayloads.value.some(p => p?.available))
const comparisonSymbols = computed(() => extractComparisonSymbols(comparisonPayloads.value))
const comparisonRows = computed(() => buildComparisonRows(comparisonPayloads.value, {
  horizon: comparisonHorizon.value,
  symbol: comparisonSymbol.value,
  includeFailing: comparisonIncludeFailing.value,
  sortBy: comparisonSort.value,
}))
const inspectedRows = computed(() => comparisonRows.value.filter(row => inspectedIds.value.has(row.id)))

function toggleInspect(id) {
  const next = new Set(inspectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  inspectedIds.value = next
}

async function loadComparison() {
  comparisonAbort?.abort()
  const controller = new AbortController()
  comparisonAbort = controller
  comparisonLoading.value = true
  try {
    const results = await Promise.all(
      HORIZON_LIST.map(h => fetchRecommendations({ horizon: h.id }, globalThis.fetch, { signal: controller.signal })),
    )
    if (!controller.signal.aborted) {
      comparisonPayloads.value = results
    }
  } catch (cause) {
    if (cause?.name !== 'AbortError') {
      comparisonPayloads.value = []
    }
  } finally {
    if (comparisonAbort === controller) {
      comparisonAbort = null
      comparisonLoading.value = false
    }
  }
}

function dates() {
  start.value = recording.value.first_receipt.slice(0, 10)
  end.value = recording.value.last_receipt.slice(0, 10)
}

onMounted(async () => {
  loadComparison()
  try {
    const [symbols, choices] = await Promise.all([
      requestJson('/api/replay/symbols'), requestJson('/api/backtest/strategies'),
    ])
    catalog.value = choices
    for (const field of [...COST_FIELDS, ...RISK_FIELDS]) settings[field.key] = choices.defaults?.[field.key] ?? ''
    recordings.value = symbols.symbols
    recording.value = recordings.value[0]
    if (recording.value) dates()
    else error.value = 'Record a session before running a backtest.'
  } catch (cause) { error.value = cause.message }
})
onBeforeUnmount(() => { comparisonAbort?.abort() })

async function run() {
  error.value = ''
  result.value = null
  showTrades.value = false
  const problem = validateForm({ start: start.value, end: end.value, strategy: strategy.value, short: short.value, long: long.value })
  if (problem) { error.value = problem; return }
  busy.value = true
  try {
    const job = await postJson('/api/backtests', buildRequest({
      recording: recording.value, start: start.value, end: end.value, strategy: strategy.value,
      short: short.value, long: long.value, interval: interval.value, settings,
    }))
    result.value = await pollJob(id => requestJson(`/api/backtests/${id}`), job.id)
  } catch (cause) { error.value = cause.message }
  finally { busy.value = false }
}
</script>

<template>
  <div class="page-heading"><div><p class="eyebrow">HISTORICAL SIMULATION</p><h1>Strategy backtest</h1></div></div>
  <section class="panel tool-panel">
    <form v-if="recording" class="tool-form backtest-form" @submit.prevent="run">
      <label>Recording<select v-model="recording" :disabled="busy" @change="dates">
        <option v-for="r in recordings" :key="r.symbol + r.source" :value="r">{{ r.symbol }} · {{ r.label }}</option>
      </select></label>
      <label>Start (UTC)<input v-model="start" type="date" required :disabled="busy"></label>
      <label>Through (UTC)<input v-model="end" type="date" required :disabled="busy"></label>
      <label>Strategy<select v-model="strategy" :disabled="busy" aria-label="Strategy">
        <option v-for="o in options" :key="o.value" :value="o.value">{{ o.label }}</option>
      </select></label>
      <label>Bars<select v-model.number="interval" :disabled="busy">
        <option :value="1">1 minute</option><option :value="5">5 minutes</option><option :value="15">15 minutes</option>
      </select></label>
      <template v-if="strategy === 'sma'">
        <label>Short SMA<input v-model.number="short" type="number" min="1" required :disabled="busy"></label>
        <label>Long SMA<input v-model.number="long" type="number" min="2" required :disabled="busy"></label>
      </template>
      <label v-if="strategy === 'ai'">Training sessions<input v-model.number="settings.train_days" type="number" min="1" max="30" :disabled="busy"></label>
      <button class="primary-action" :disabled="busy">{{ busy ? (strategy === 'ai' ? 'Planning and running…' : 'Running…') : 'Run backtest' }}</button>
    </form>
    <details v-if="recording" class="backtest-settings">
      <summary>Risk, costs and exits</summary>
      <div class="tool-form">
        <label v-for="f in RISK_FIELDS" :key="f.key">{{ f.label }}<input v-model.number="settings[f.key]" type="number" :step="f.step" min="0" :disabled="busy"></label>
      </div>
      <div class="tool-form">
        <label v-for="f in COST_FIELDS" :key="f.key">{{ f.label }}<input v-model.number="settings[f.key]" type="number" :step="f.step" min="0" :disabled="busy"></label>
      </div>
      <div class="tool-form">
        <label class="check"><input v-model="settings.flatten_eod" type="checkbox" :disabled="busy"> Flatten at each session close</label>
        <label class="check"><input v-model="settings.allow_short" type="checkbox" :disabled="busy"> Allow short entries</label>
        <label class="check"><input v-model="settings.zero_dte" type="checkbox" :disabled="busy"> 0DTE flatten</label>
        <label v-if="settings.zero_dte">Flatten (ET)<input v-model="settings.flatten_time" type="time" min="15:30" max="15:45" :disabled="busy"></label>
      </div>
    </details>
    <p>Signals use completed bars only. An order decided on one bar's close fills at the next bar's open, crossing half the spread plus slippage. Stops and targets are checked against each bar's high and low; the stop wins if both are touched. Size is set by dollar risk and an ATR stop.</p>
    <p class="muted" v-if="strategy === 'ai'">AI picks: a reasoning model sees only anonymized data from before the start date and returns a plan from the indicator registry. The plan is checked against fixed bounds, and the backtest then runs with no AI calls. Without a model the best pre-start candidate is used.</p>
    <p class="muted">Simulation only. Your portfolios stay unchanged.</p>
    <p v-if="error" role="alert">{{ error }}</p>
  </section>

  <section v-if="result" class="panel tool-panel backtest-result" aria-live="polite">
    <h2>{{ result.symbol }} · {{ (report?.strategy ?? result.strategy) === 'sma' ? `SMA ${result.short} / ${result.long}` : (report?.strategy ?? result.strategy) }}</h2>
    <p v-if="!report" role="alert">{{ result.report_error }}</p>
    <template v-if="report">
    <p class="muted">{{ report.bars.count.toLocaleString() }} completed {{ report.bars.interval_minutes }}-minute bars · {{ utc(report.bars.first) }} to {{ utc(report.bars.last) }} UTC ·
      fills priced from {{ report.fills_by_quote.recorded }} recorded and {{ report.fills_by_quote.assumed }} assumed spreads</p>

    <article v-if="plan" class="ai-plan" aria-label="AI strategy plan">
      <h3>✦ AI plan · {{ plan.source }}</h3>
      <p v-if="plan.fallbackReason" class="muted">{{ plan.fallbackReason }}</p>
      <p>{{ plan.rationale }}</p>
      <ol>
        <li v-for="c in plan.candidates" :key="c.strategy"><strong>{{ c.strategy }}</strong><span v-if="c.settings" class="muted"> · {{ c.settings }}</span><br v-if="c.rationale"><small>{{ c.rationale }}</small></li>
      </ol>
      <p v-if="plan.schedule.length"><strong>Regime schedule:</strong> {{ plan.schedule.join(' · ') }}</p>
      <p><strong>Risk:</strong> {{ (plan.risk.risk_pct * 100).toFixed(2) }}% per trade · stop {{ plan.risk.stop_atr }}× ATR · target {{ plan.risk.target_atr }}× ATR</p>
      <p v-if="plan.window" class="muted">Trained on bars before {{ utc(plan.window.before) }} UTC.</p>
      <details v-if="plan.adjustments.length"><summary>{{ plan.adjustments.length }} validation adjustments</summary>
        <ul><li v-for="a in plan.adjustments" :key="a">{{ a }}</li></ul>
      </details>
    </article>

    <dl class="backtest-metrics">
      <div v-for="m in rows" :key="m.label" :title="m.hint"><dt>{{ m.label }}</dt><dd :class="m.tone">{{ m.value }}</dd></div>
    </dl>

    <h3>Equity curve</h3>
    <figure v-if="geometry" class="equity-curve">
      <svg :viewBox="`0 0 ${geometry.width} ${geometry.height}`" preserveAspectRatio="none" role="img"
           :aria-label="`Equity from ${money(geometry.low)} to ${money(geometry.high)}`">
        <line x1="0" :x2="geometry.width" :y1="geometry.baseline" :y2="geometry.baseline" class="baseline" />
        <polyline :points="geometry.line" :class="geometry.rising ? 'rising' : 'falling'" />
      </svg>
      <figcaption class="muted">{{ money(geometry.low) }} – {{ money(geometry.high) }} · {{ utc(geometry.first) }} to {{ utc(geometry.last) }} UTC · dashed line = starting equity</figcaption>
    </figure>
    <p v-else class="muted">Not enough bars to draw a curve.</p>

    <h3>Trades · UTC</h3>
    <p v-if="!report.trades.length">No trades. The strategy did not signal an entry, or sizing rounded below one unit ({{ report.skipped_count }} skipped signals).</p>
    <div v-else class="table-scroll">
      <table aria-label="Cost-aware trades">
        <thead><tr><th>Entry</th><th>Exit</th><th>Side</th><th>Qty</th><th>Entry fill</th><th>Exit fill</th><th>Exit reason</th><th>Gross</th><th>Costs</th><th>Net</th><th>R</th></tr></thead>
        <tbody><tr v-for="t in trades" :key="t.entry_time + t.exit_time">
          <td>{{ utc(t.entry_time) }}</td><td>{{ utc(t.exit_time) }}</td><td>{{ t.direction }}</td><td>{{ t.quantity }}</td>
          <td>{{ price(t.entry_price) }}</td><td>{{ price(t.exit_price) }}</td><td>{{ t.exit_reason.replaceAll('_', ' ') }}</td>
          <td :class="tone(t.gross_pnl)">{{ money(t.gross_pnl) }}</td><td>{{ money(t.costs) }}</td>
          <td :class="tone(t.net_pnl)">{{ money(t.net_pnl) }}</td><td :class="tone(t.r_multiple)">{{ t.r_multiple?.toFixed(2) ?? '—' }}</td>
        </tr></tbody>
      </table>
    </div>
    <button v-if="report.trades.length > 10" type="button" class="link-button" @click="showTrades = !showTrades">
      {{ showTrades ? 'Show fewer trades' : `Show all ${report.trades.length} trades` }}</button>

    <details class="backtest-assumptions"><summary>Assumptions and limitations</summary>
      <ul><li v-for="a in report.assumptions" :key="a">{{ a }}</li></ul>
      <p>A backtest on recorded prices cannot establish future profitability. Gaps, late data and a different period can change the result.</p>
    </details>
    </template>
    <details v-if="result.signals" class="backtest-assumptions receipt-audit" :open="result.strategy === 'sma'">
      <summary>Receipt-clock SMA {{ result.short }} / {{ result.long }} audit (one share, frictionless)</summary>
      <p class="muted">{{ result.receipt_audit }}</p>
      <p>{{ result.receipts.toLocaleString() }} receipts · {{ result.candles.length }} completed candles · {{ result.signals.length }} crossovers · {{ result.orders }} orders · {{ result.fills }} fills</p>
      <dl class="paper-balances">
        <div v-for="(value, label) in {
          'Ending equity': money(result.equity), 'Return': Number(result.return_percent).toFixed(4) + '%',
          Cash: money(result.cash), Shares: result.shares, 'Realized P&L': money(result.realized),
          'Unrealized P&L': money(result.unrealized), 'Total P&L': money(result.profit),
        }" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div>
      </dl>
      <p v-if="!result.signals.length">No crossover after warm-up.</p>
      <div v-else class="table-scroll">
        <table aria-label="Backtest trades">
          <thead><tr><th>Decision time</th><th>Cross</th><th>Order</th><th>Outcome</th><th>Fill time</th><th>Cash</th><th>Shares</th><th>Realized P&amp;L</th></tr></thead>
          <tbody><tr v-for="s in result.signals" :key="s.minute">
            <td>{{ utc(s.decided_at) }}</td><td>{{ s.crossover }}</td><td>{{ s.side ? s.side + ' 1' : '—' }}</td>
            <td>{{ s.status }} {{ s.fill_price ? 'at ' + money(s.fill_price) : s.reason }}</td><td>{{ utc(s.filled_at) }}</td>
            <td>{{ s.cash != null ? money(s.cash) : '—' }}</td><td>{{ s.shares ?? '—' }}</td><td>{{ s.realized != null ? money(s.realized) : '—' }}</td>
          </tr></tbody>
        </table>
      </div>
    </details>
  </section>

  <section class="panel tool-panel comparison-section" data-testid="scorecard-comparison" aria-labelledby="comparison-heading">
    <div class="comparison-head">
      <div>
        <h2 id="comparison-heading">Strategy scorecard comparison</h2>
        <p class="muted">Compare validated scorecards side by side across horizons and symbols returned by recommendations.</p>
      </div>
      <button type="button" class="quiet" :disabled="comparisonLoading" @click="loadComparison">
        {{ comparisonLoading ? 'Loading…' : 'Reload scorecards' }}
      </button>
    </div>

    <p v-if="comparisonLoading && !comparisonAvailable" class="muted">Checking strategy scorecards…</p>
    <p v-else-if="!comparisonAvailable" class="comparison-empty" data-testid="comparison-unavailable">
      Recommendations are not available yet.
    </p>
    <template v-else>
      <div class="tool-form comparison-filters">
        <label>Horizon
          <select v-model="comparisonHorizon" aria-label="Filter comparison by horizon">
            <option value="all">All horizons</option>
            <option v-for="h in HORIZON_LIST" :key="h.id" :value="h.id">{{ h.label }} ({{ h.intervalText }})</option>
          </select>
        </label>
        <label>Symbol
          <select v-model="comparisonSymbol" aria-label="Filter comparison by symbol">
            <option value="all">All symbols</option>
            <option v-for="sym in comparisonSymbols" :key="sym" :value="sym">{{ sym }}</option>
          </select>
        </label>
        <label>Sort by
          <select v-model="comparisonSort" aria-label="Sort comparison rows">
            <option value="net_after_tax">Net after tax (highest)</option>
            <option value="profit_factor">Profit factor (highest)</option>
            <option value="drawdown">Max drawdown (lowest)</option>
            <option value="trades">Trades (most)</option>
            <option value="symbol">Symbol (A–Z)</option>
          </select>
        </label>
        <label class="check">
          <input v-model="comparisonIncludeFailing" type="checkbox">
          Include failing candidates
        </label>
      </div>

      <p v-if="!comparisonRows.length" class="comparison-empty" data-testid="comparison-empty">
        No scorecards match the selected filters.
      </p>
      <div v-else class="table-scroll">
        <table class="comparison-table" aria-label="Strategy scorecard comparison">
          <thead>
            <tr>
              <th>Status</th>
              <th>Symbol</th>
              <th>Horizon</th>
              <th>Strategy</th>
              <th>Net after tax</th>
              <th>Profit factor</th>
              <th>Drawdown</th>
              <th>Trades</th>
              <th>Folds positive</th>
              <th>Details</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in comparisonRows" :key="row.id" :class="{ selected: inspectedIds.has(row.id) }">
              <td>
                <span class="cmp-badge" :class="row.verdict.key">
                  <span aria-hidden="true">{{ row.verdict.mark }}</span>
                  {{ row.verdict.short }}
                </span>
              </td>
              <td><strong>{{ row.symbol }}</strong></td>
              <td>{{ row.horizonLabel }} <small>({{ intervalLabel(row.interval) }})</small></td>
              <td>{{ row.strategy }}</td>
              <td :class="row.netTone">{{ row.netAfterTaxText }}</td>
              <td>{{ row.profitFactorText }}</td>
              <td>{{ row.maxDrawdownText }}</td>
              <td>{{ row.tradesText }}</td>
              <td>{{ row.foldsText }}</td>
              <td>
                <button
                  type="button"
                  class="quiet"
                  :aria-expanded="inspectedIds.has(row.id)"
                  @click="toggleInspect(row.id)"
                >
                  {{ inspectedIds.has(row.id) ? 'Hide' : 'Compare card' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="inspectedRows.length" class="comparison-cards" aria-label="Selected scorecards side by side">
        <Scorecard v-for="row in inspectedRows" :key="row.id" :scorecard="row.scorecard" compact />
      </div>
    </template>
  </section>
</template>

<style scoped>
input[type=number] { width: 7rem; }
.table-scroll { max-height: 30rem; }
.backtest-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 14px 24px; margin: 12px 0; }
.backtest-metrics dd { margin: 3px 0 0; }
.backtest-metrics dd { font-size: 1.15rem; font-variant-numeric: tabular-nums; }
.backtest-settings { margin: 10px 0 14px; }
.backtest-settings summary, .backtest-assumptions summary { cursor: pointer; font-weight: 600; padding: 8px 0; }
.backtest-settings .tool-form { margin-top: 8px; }
.check { flex-direction: row; align-items: center; gap: 6px; }
.ai-plan { margin: 14px 0; padding: 12px 16px; border: 1px solid #d6c27a; border-left: 4px solid #d4a72c; border-radius: 8px; background: #fffbeb; }
.ai-plan h3 { margin-top: 0; }
.ai-plan ol { margin: 6px 0; padding-left: 20px; }
.equity-curve { margin: 8px 0 16px; }
.equity-curve svg { display: block; width: 100%; height: 180px; border: 1px solid #dfe6df; border-radius: 8px; background: #ffffff; }
.equity-curve polyline { fill: none; stroke-width: 1.6; vector-effect: non-scaling-stroke; }
.equity-curve polyline.rising { stroke: #15803d; }
.equity-curve polyline.falling { stroke: #b91c1c; }
.equity-curve .baseline { stroke: #94a3b8; stroke-dasharray: 4 4; vector-effect: non-scaling-stroke; }
.link-button { margin-top: 8px; background: transparent; border: 0; border-bottom: 1px solid currentColor; border-radius: 0; color: #2563eb; padding: 2px 0; }
.comparison-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.comparison-head h2 { margin: 0; }
.comparison-head p { margin: 4px 0 0; }
.comparison-filters { margin-bottom: 12px; }
.comparison-empty { margin: 6px 0 0; font-size: 13px; color: #536a5e; }
.comparison-table th:nth-child(-n+4), .comparison-table td:nth-child(-n+4) { text-align: left; }
.cmp-badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 700; letter-spacing: 0.4px; }
.cmp-badge.passed { background: #ecfdf3; border: 1px solid #86efac; color: #14532d; }
.cmp-badge.weak { background: var(--term-warn-soft); border: 1px solid var(--term-warn-border); color: var(--term-warn); }
.cmp-badge.failed { background: #fef2f2; border: 1px solid #fca5a5; color: #991b1b; }
.comparison-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; margin-top: 14px; }
:global([data-theme=dark] #app .ai-plan) { background: #17130a; border-color: #5c4a1a; border-left-color: #d4a72c; }
:global([data-theme=dark] #app .equity-curve svg) { background: #0a0a0a; border-color: #262626; }
:global([data-theme=dark] #app .equity-curve polyline.rising) { stroke: #4ade80; }
:global([data-theme=dark] #app .equity-curve polyline.falling) { stroke: #f87171; }
:global([data-theme=dark] #app button.link-button) { background: transparent; border-color: #60a5fa; color: #60a5fa; }
</style>
