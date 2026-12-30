<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import OptionHistory from './OptionHistory.vue'
import CorporateActions from './CorporateActions.vue'
import SpyEvidence from './SpyEvidence.vue'
import SpyComparison from './SpyComparison.vue'
import BullChart from './BullChart.vue'
import {
  ACTIVE_VARIANTS, points, sampleNotes,
  SIM_AI_MODES,
  SIM_ENGINES,
  SIM_GRANULARITIES,
  TRIM_PRESET_LABELS,
  curveToLines,
  defaultDateSpan,
  formatMoney,
  formatPct,
  formatR,
  formatSignedMoney,
  sortRuns,
  toneOf,
} from '../simLab'

const props = defineProps({ profile: { type: Object, required: true } })

const coverage = ref(null)
const experiments = ref([])
const selectedExpId = ref('')
const selectedExp = ref(null)
const selectedRunId = ref('')
const runDetail = ref(null)
const loading = ref(true)
const launching = ref(false)
const error = ref('')
const sortKey = ref('start_date')
const sortDesc = ref(true)
const compareTrim = ref(false)
let pollTimer = null
let alive = true
let expTicket = 0
let detailTicket = 0
let runTicket = 0

const form = reactive({
  name: 'Active vs SPY',
  engine: 'multi_sleeve',
  granularity: 'continuous',
  interval: '1d',
  variant: 'control',
  fresh_entries: true,
  double_costs: false,
  delay: false,
  symbols: ['SPY', 'QQQ', 'NVDA', 'AMD', 'AAPL', 'MSFT', 'XLE', 'XLK', 'XLF', 'PLTR', 'JPM'],
  start_date: '',
  end_date: '',
  window_days: 5,
  max_runs: 15,
  starting_equity: 25000,
  ai_mode: 'none',
  blind_dates: true,
  ai_budget_usd: 1.0,
  workers: 8,
  strategy: 'ema',
  trim_preset: 'balanced_runner',
  compare_trim_preset: 'fixed_tp',
  allow_vertical_spreads: false,
})

const currentEngine = computed(() => SIM_ENGINES.find(e => e.id === form.engine) ?? SIM_ENGINES[0])
const availableSymbols = computed(() => (coverage.value?.intervals?.[form.interval]?.symbols ?? []).map(s => s.symbol))
const maxWorkers = computed(() => coverage.value?.system?.max_workers ?? 8)
const sortedRuns = computed(() => sortRuns(selectedExp.value?.runs ?? [], sortKey.value, sortDesc.value))
const chartLines = computed(() => curveToLines(runDetail.value?.curve ?? []))
const variantCards = computed(() => Object.entries(selectedExp.value?.summary?.variants ?? {}))

watch(() => form.engine, next => {
  const meta = SIM_ENGINES.find(e => e.id === next)
  if (meta && !meta.intervals.includes(form.interval)) {
    form.interval = meta.intervals[0]
  }
})

watch(() => form.interval, next => {
  if (!coverage.value) return
  const span = defaultDateSpan(coverage.value, next)
  if (span.start) form.start_date = span.start
  if (span.end) form.end_date = span.end
})

function applyPreset(name) {
  const list = coverage.value?.presets?.[name] ?? []
  const cached = new Set(availableSymbols.value)
  const filtered = cached.size ? list.filter(s => cached.has(s)) : list
  if (filtered.length) form.symbols = filtered.slice(0, 40)
}

function toggleSymbol(sym) {
  if (form.symbols.includes(sym)) form.symbols = form.symbols.filter(s => s !== sym)
  else if (form.symbols.length < 40) form.symbols = [...form.symbols, sym]
}

function toggleSort(key) {
  if (sortKey.value === key) sortDesc.value = !sortDesc.value
  else { sortKey.value = key; sortDesc.value = true }
}

async function loadCoverage() {
  try {
    coverage.value = await requestJson('/api/sim-lab/coverage')
    form.workers = coverage.value?.system?.recommended_workers ?? 8
    const span = defaultDateSpan(coverage.value, form.interval)
    if (span.start && !form.start_date) form.start_date = span.start
    if (span.end && !form.end_date) form.end_date = span.end
    if (form.engine === 'multi_sleeve') applyPreset('multi_sleeve')
    const cached = new Set(availableSymbols.value)
    if (cached.size) {
      const kept = form.symbols.filter(s => cached.has(s))
      form.symbols = kept.length ? kept : [...cached].slice(0, 10)
    }
  } catch (err) {
    error.value = err.message
  }
}

async function loadExperiments() {
  if (!props.profile?.id) return
  const ticket = ++expTicket
  try {
    const data = await requestJson('/api/sim-lab/experiments?limit=100&profile_id=' + encodeURIComponent(props.profile.id))
    if (!alive || ticket !== expTicket) return
    experiments.value = data.experiments ?? []
    if (!selectedExpId.value && experiments.value.length) {
      selectedExpId.value = experiments.value[0].id
      await loadExperiment(selectedExpId.value)
    }
  } catch (err) {
    if (alive && ticket === expTicket) error.value = err.message
  } finally {
    if (alive && ticket === expTicket) loading.value = false
  }
}

async function loadExperiment(id) {
  if (!id) { selectedExp.value = null; return }
  selectedExpId.value = id
  const ticket = ++detailTicket
  try {
    const data = await requestJson('/api/sim-lab/experiments/' + encodeURIComponent(id))
    if (!alive || ticket !== detailTicket || id !== selectedExpId.value) return
    if (selectedExp.value?.id !== id) {
      runTicket++
      runDetail.value = null
      selectedRunId.value = ''
    }
    selectedExp.value = data
    if (selectedExp.value?.runs?.length && !selectedExp.value.runs.some(r => r.id === selectedRunId.value)) {
      await loadRun(selectedExp.value.runs[0].id)
    }
    if (alive && ['queued', 'running'].includes(selectedExp.value?.status)) schedulePoll()
  } catch (err) {
    if (alive && ticket === detailTicket) error.value = err.message
  }
}

async function loadRun(runId) {
  if (!runId) { runDetail.value = null; return }
  selectedRunId.value = runId
  const ticket = ++runTicket
  try {
    const data = await requestJson('/api/sim-lab/runs/' + encodeURIComponent(runId))
    if (!alive || ticket !== runTicket || runId !== selectedRunId.value) return
    runDetail.value = data
  } catch (err) {
    if (alive && ticket === runTicket) error.value = err.message
  }
}

function schedulePoll() {
  clearTimeout(pollTimer)
  if (!alive) return
  pollTimer = setTimeout(async () => {
    if (!alive || !selectedExpId.value) return
    await loadExperiment(selectedExpId.value)
    if (alive) await loadExperiments()
  }, 1500)
}

async function launch() {
  error.value = ''
  if (!form.symbols.length) { error.value = 'Select at least one cached symbol.'; return }
  launching.value = true
  try {
    const cfg = {
      strategy: form.strategy,
      ...(form.engine === 'multi_sleeve'
        ? { variant: form.variant, risk_level: 'aggressive', max_positions: 5, max_position_pct: form.variant === 'D' ? 0.6 : 0.2, risk_pct: 0.015 }
        : { fresh_entries: form.fresh_entries }),
      cost_multiplier: form.double_costs ? 2 : 1,
      delay_bars: form.delay ? 1 : 0,
      trim_preset: form.trim_preset || null,
      allow_vertical_spreads: form.allow_vertical_spreads,
    }
    const compare_config = compareTrim.value && form.ai_mode !== 'paired_ab'
      ? { trim_preset: form.compare_trim_preset || null }
      : null
    const created = await postJson('/api/sim-lab/experiments', {
      profile_id: props.profile.id,
      name: form.name,
      engine: form.engine,
      granularity: form.granularity,
      interval: form.interval,
      symbols: form.symbols,
      start_date: form.start_date,
      end_date: form.end_date,
      window_days: Number(form.window_days),
      max_runs: Number(form.max_runs),
      starting_equity: Number(form.starting_equity),
      ai_mode: form.ai_mode,
      blind_dates: Boolean(form.blind_dates),
      ai_budget_usd: Number(form.ai_budget_usd),
      workers: Number(form.workers),
      config: cfg,
      compare_config,
    })
    runTicket++
    detailTicket++
    runDetail.value = null
    selectedRunId.value = ''
    selectedExpId.value = created.id
    selectedExp.value = created
    await loadExperiments()
    schedulePoll()
  } catch (err) {
    error.value = err.message
  } finally {
    launching.value = false
  }
}

async function cancelActive() {
  if (!selectedExpId.value) return
  try {
    selectedExp.value = await postJson(`/api/sim-lab/experiments/${encodeURIComponent(selectedExpId.value)}/cancel`, {})
    await loadExperiments()
  } catch (err) {
    error.value = err.message
  }
}

onMounted(async () => {
  alive = true
  await loadCoverage()
  if (alive) await loadExperiments()
})
onBeforeUnmount(() => { alive = false; clearTimeout(pollTimer) })
</script>

<template>
  <section class="lab-page" data-testid="automation-lab">
    <div class="page-heading">
      <div>
        <p class="eyebrow">HISTORICAL SIMULATION · PAPER ONLY</p>
        <h1>Automation Testing Lab</h1>
        <p class="lab-sub">
          Compare one compounded account with buy-and-hold SPY over the same trading sessions.
          Use shorter independent windows to examine specific setups or market conditions.
        </p>
      </div>
      <div v-if="coverage?.system" class="lab-hw-pill">
        <span>{{ coverage.system.cpu_count }} CPU cores</span>
        <span v-if="coverage.system.mem_total_gb">· {{ coverage.system.mem_available_gb }} / {{ coverage.system.mem_total_gb }} GB RAM free</span>
      </div>
    </div>

    <p v-if="error" class="lab-error" role="alert">{{ error }}</p>

    <SpyComparison :profile="profile" expanded @inspect="loadExperiment" />
    <OptionHistory :profile="profile" />
    <CorporateActions :profile="profile" :symbols="form.symbols" :start="form.start_date" :end="form.end_date" :interval="form.interval" />
    <section class="panel lab-builder">
      <form class="lab-form" @submit.prevent="launch">
        <div class="lab-grid">
          <label>
            <span>Experiment name</span>
            <input v-model="form.name" type="text" maxlength="120" required>
          </label>
          <label>
            <span>Automation engine</span>
            <select v-model="form.engine">
              <option v-for="item in SIM_ENGINES" :key="item.id" :value="item.id">{{ item.label }}</option>
            </select>
          </label>
          <label>
            <span>Run granularity</span>
            <select v-model="form.granularity">
              <option v-for="g in SIM_GRANULARITIES" :key="g.id" :value="g.id">{{ g.label }}</option>
            </select>
          </label>
          <label>
            <span>Candle interval</span>
            <select v-model="form.interval">
              <option v-for="iv in currentEngine.intervals" :key="iv" :value="iv">
                {{ iv }} ({{ coverage?.intervals?.[iv]?.symbol_count ?? 0 }} cached symbols)
              </option>
            </select>
          </label>
          <label>
            <span>Start date</span>
            <input v-model="form.start_date" type="date" required>
          </label>
          <label>
            <span>End date</span>
            <input v-model="form.end_date" type="date" required>
          </label>
          <label v-if="form.engine === 'multi_sleeve'">
            <span>Active strategy</span>
            <select v-model="form.variant">
              <option v-for="(label,key) in ACTIVE_VARIANTS" :key="key" :value="key">{{ label }}</option>
            </select>
          </label>
          <label v-if="['walk_forward','multi_day'].includes(form.granularity)">
            <span>Trading days per run</span>
            <input v-model.number="form.window_days" type="number" min="2" max="260">
          </label>
          <label v-if="form.granularity !== 'continuous'">
            <span>Max runs</span>
            <input v-model.number="form.max_runs" type="number" min="1" max="120">
          </label>
          <label>
            <span>Starting equity ($)</span>
            <input v-model.number="form.starting_equity" type="number" min="500" step="100">
          </label>
          <label v-if="form.engine === 'single_strategy' || form.engine === 'options_sim'">
            <span>Strategy</span>
            <select v-model="form.strategy">
              <option v-for="s in (coverage?.strategies ?? ['ema', 'sma', 'rsi', 'macd'])" :key="s" :value="s">{{ s }}</option>
            </select>
          </label>
          <label>
            <span>Winner trimming preset</span>
            <select v-model="form.trim_preset">
              <option v-for="(label, key) in TRIM_PRESET_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </label>
          <label>
            <span>AI mode</span>
            <select v-model="form.ai_mode">
              <option v-for="m in SIM_AI_MODES" :key="m.id" :value="m.id">{{ m.label }}</option>
            </select>
          </label>
          <label>
            <span>Parallel CPU workers (1–{{ maxWorkers }})</span>
            <input v-model.number="form.workers" type="number" min="1" :max="maxWorkers">
          </label>
          <label v-if="form.ai_mode !== 'none'">
            <span>AI spend cap ($)</span>
            <input v-model.number="form.ai_budget_usd" type="number" min="0" max="25" step="0.25">
          </label>
        </div>

        <div class="lab-toggles">
          <label v-if="form.engine !== 'multi_sleeve'" class="lab-check"><input v-model="form.fresh_entries" type="checkbox">Require a fresh trigger</label>
          <label class="lab-check"><input v-model="form.double_costs" type="checkbox">Double spread and slippage</label>
          <label class="lab-check"><input v-model="form.delay" type="checkbox">Delay entries one more bar</label>
          <label v-if="form.ai_mode !== 'none'" class="lab-check">
            <input v-model="form.blind_dates" type="checkbox">
            <span>Blind-Date &amp; Ticker Masking (hides dates and symbols from reviewers)</span>
          </label>
          <label v-if="form.ai_mode !== 'paired_ab'" class="lab-check">
            <input v-model="compareTrim" type="checkbox">
            <span>Compare side-by-side against</span>
            <select v-if="compareTrim" v-model="form.compare_trim_preset">
              <option v-for="(label, key) in TRIM_PRESET_LABELS" :key="key" :value="key">{{ label }}</option>
            </select>
          </label>
          <label v-if="form.engine === 'options_sim'" class="lab-check">
            <input v-model="form.allow_vertical_spreads" type="checkbox">
            <span>Use vertical debit spreads when volatility is elevated</span>
          </label>
        </div>

        <div class="lab-symbols">
          <div class="lab-sym-head">
            <strong>Stocks ({{ form.symbols.length }} of 40 selected)</strong>
            <div class="lab-presets">
              <button type="button" @click="applyPreset('spy_qqq')">SPY + QQQ</button>
              <button type="button" @click="applyPreset('curated')">Curated</button>
              <button type="button" @click="applyPreset('multi_sleeve')">Multi-Sleeve</button>
              <button type="button" @click="form.symbols = availableSymbols.slice(0, 20)">Top 20 cached</button>
            </div>
          </div>
          <div class="lab-sym-chips">
            <button v-for="sym in availableSymbols" :key="sym" type="button"
                    class="sym-chip" :class="{ active: form.symbols.includes(sym) }"
                    @click="toggleSymbol(sym)">{{ sym }}</button>
          </div>
        </div>

        <div class="lab-actions">
          <button type="submit" class="primary-action" :disabled="launching">
            {{ launching ? 'Launching…' : 'Run causal simulation' }}
          </button>
          <small class="lab-note">Historical simulation does not guarantee future performance. Costs, spreads, and next-bar fills are modeled deterministically.</small>
        </div>
      </form>
    </section>

    <div class="lab-layout">
      <aside class="panel lab-history">
        <h2>Experiments</h2>
        <p v-if="loading" class="muted">Loading experiments…</p>
        <p v-else-if="!experiments.length" class="muted">No simulations run yet.</p>
        <ul v-else class="exp-list">
          <li v-for="exp in experiments" :key="exp.id">
            <button type="button" :class="{ selected: exp.id === selectedExpId }" @click="loadExperiment(exp.id)">
              <strong>{{ exp.name }}</strong>
              <span class="exp-meta">{{ exp.mode }} · {{ exp.interval }} · {{ exp.ai_mode }}</span>
              <span class="exp-status" :data-status="exp.status">
                {{ exp.status }} ({{ exp.progress_done }}/{{ exp.progress_total }})
              </span>
            </button>
          </li>
        </ul>
      </aside>

      <div class="lab-main">
        <section v-if="selectedExp" class="panel">
          <div class="lab-exp-head">
            <div>
              <h2>{{ selectedExp.name }}</h2>
              <p class="muted">
                {{ selectedExp.mode }} · {{ selectedExp.granularity }} · {{ selectedExp.interval }}
                · AI: {{ selectedExp.ai_mode }}
                <span v-if="selectedExp.ai_mode !== 'none'">({{ selectedExp.blind_dates ? 'Blind-Date verified' : 'Unmasked dates' }} · spent ${{ Number(selectedExp.ai_spent_usd || 0).toFixed(4) }})</span>
              </p>
            </div>
            <button v-if="['queued','running'].includes(selectedExp.status)" type="button" class="danger-btn" @click="cancelActive">
              Cancel run
            </button>
          </div>

          <p v-if="selectedExp.error" class="lab-error" role="alert">{{ selectedExp.error }}</p>

          <p v-for="note in sampleNotes(selectedExp)" :key="note" class="lab-sub">{{ note }}</p>
          <p v-if="selectedExp.ai_mode === 'paired_ab' && selectedExp.status === 'completed'" class="lab-sub">
            <strong v-if="selectedExp.summary?.paired_ai?.complete">Average net AI advantage {{ formatSignedMoney(selectedExp.summary.paired_ai.avg_lift_pnl) }} across {{ selectedExp.summary.paired_ai.matched_runs }} matched pairs.</strong>
            <span v-else>Complete matched AI reviews are unavailable. Lift is withheld.</span>
            New AI spend {{ formatMoney(selectedExp.ai_spent_usd) }}. Replay returns also charge the original cost of cached answers.
          </p>
          <div v-if="variantCards.length" class="variant-grid">
            <article v-for="[vName, stats] in variantCards" :key="vName" class="variant-card">
              <h3>{{ vName }}</h3>
              <dl>
                <div><dt>Runs</dt><dd>{{ stats.runs }} ({{ stats.positive_run_pct }}% green)</dd></div>
                <div v-if="stats.runs === 1"><dt>Net P&amp;L</dt><dd :class="toneOf(stats.total_net_pnl)">{{ formatSignedMoney(stats.total_net_pnl) }}</dd></div>
                <div><dt>Avg Return</dt><dd :class="toneOf(stats.avg_return_pct)">{{ formatPct(stats.avg_return_pct) }}</dd></div>
                <div><dt>Mean lead over SPY</dt><dd :class="toneOf(stats.avg_alpha_pct)">{{ points(stats.avg_alpha_pct) }}</dd></div>
                <div><dt>Profit factor</dt><dd>{{ stats.pooled_profit_factor ?? stats.avg_profit_factor ?? '—' }}</dd></div>
                <div><dt>Worst Drawdown</dt><dd class="loss">-{{ Number(stats.worst_drawdown_pct || 0).toFixed(2) }}%</dd></div>
                <div><dt>Trades / Trims</dt><dd>{{ stats.total_trades }} ({{ stats.trimmed_trades }} trims)</dd></div>
                <div v-if="stats.ai_vetoes"><dt>AI Vetoes</dt><dd>{{ stats.ai_vetoes }}</dd></div>
              </dl>
              <p v-if="stats.coverage" class="lab-sub">
                {{ stats.coverage.gap_sessions }} sessions outside sampled windows · {{ stats.coverage.overlap_sessions }} repeated · {{ stats.coverage.missing_sessions }} missing
                <span v-if="stats.coverage.truncated"> · Partial period</span>
                <span v-if="stats.coverage.unverified"> · Coverage unverified</span>
              </p>
            </article>
          </div>

          <div class="table-wrap" v-if="sortedRuns.length">
            <table class="lab-table">
              <thead>
                <tr>
                  <th><button type="button" @click="toggleSort('start_date')">Window</button></th>
                  <th>Variant</th>
                  <th><button type="button" @click="toggleSort('net_pnl')">Net P&amp;L</button></th>
                  <th><button type="button" @click="toggleSort('return_pct')">Return</button></th>
                  <th><button type="button" @click="toggleSort('alpha_pct')">vs SPY</button></th>
                  <th><button type="button" @click="toggleSort('win_rate')">Win %</button></th>
                  <th><button type="button" @click="toggleSort('profit_factor')">PF</button></th>
                  <th><button type="button" @click="toggleSort('expectancy_r')">Exp R</button></th>
                  <th><button type="button" @click="toggleSort('max_drawdown_pct')">Max DD</button></th>
                  <th>Trades / Trims</th>
                  <th>AI Vetoes</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in sortedRuns" :key="r.id" :class="{ selected: r.id === selectedRunId }" @click="loadRun(r.id)">
                  <td>{{ r.start_date === r.end_date ? r.start_date : `${r.start_date} → ${r.end_date}` }}</td>
                  <td><span class="pill">{{ r.variant }}</span></td>
                  <td :class="toneOf(r.net_pnl)">{{ formatSignedMoney(r.net_pnl) }}</td>
                  <td :class="toneOf(r.return_pct)">{{ formatPct(r.return_pct) }}</td>
                  <td :class="toneOf(r.alpha_pct)">{{ points(r.alpha_pct) }}</td>
                  <td>{{ r.win_rate != null ? r.win_rate.toFixed(1) + '%' : '—' }}</td>
                  <td>{{ r.profit_factor != null ? r.profit_factor.toFixed(2) : '—' }}</td>
                  <td :class="toneOf(r.expectancy_r)">{{ formatR(r.expectancy_r) }}</td>
                  <td class="loss">-{{ Number(r.max_drawdown_pct || 0).toFixed(2) }}%</td>
                  <td>{{ r.total_trades }} / {{ r.trimmed_trades }}</td>
                  <td>{{ r.ai_vetoes ? `${r.ai_vetoes}` : '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <section v-if="runDetail" class="panel lab-detail">
          <div class="lab-exp-head">
            <div>
              <h3>Run Detail · {{ runDetail.start_date === runDetail.end_date ? runDetail.start_date : `${runDetail.start_date} → ${runDetail.end_date}` }} ({{ runDetail.variant }})</h3>
              <p class="muted">
                Trim P&amp;L: <strong :class="toneOf(runDetail.metrics.trim_realized_pnl)">{{ formatSignedMoney(runDetail.metrics.trim_realized_pnl) }}</strong>
                · Full-exit P&amp;L: <strong :class="toneOf(runDetail.metrics.full_exit_realized_pnl)">{{ formatSignedMoney(runDetail.metrics.full_exit_realized_pnl) }}</strong>
                · Costs: {{ formatMoney(runDetail.metrics.total_costs) }}
                · Avg MFE / MAE: {{ formatR(runDetail.metrics.avg_mfe_r) }} / {{ formatR(runDetail.metrics.avg_mae_r) }}
                <span v-if="runDetail.metrics.ai_lift_pnl != null">· Matched portfolio lift after AI costs <strong :class="toneOf(runDetail.metrics.ai_lift_pnl)">{{ formatSignedMoney(runDetail.metrics.ai_lift_pnl) }}</strong></span>
              </p>
            </div>
          </div>

          <SpyEvidence v-if="runDetail.metrics.benchmark" :report="runDetail.metrics.benchmark" />
          <p v-else class="lab-sub">Earlier simulation · SPY price comparison only. Re-run for distribution and qualification checks.</p>
          <p v-if="runDetail.metrics.modeled_options" class="lab-sub">Modeled premiums · excluded from qualification. Use recorded quotes for executable comparisons.</p>
          <p class="lab-sub">Sharpe {{ runDetail.sharpe?.toFixed(2) ?? '—' }} · Sortino {{ runDetail.sortino?.toFixed(2) ?? '—' }} · Cost drag {{ formatPct(runDetail.cost_drag_pct) }} · Gross P&amp;L {{ formatSignedMoney(runDetail.metrics.gross_pnl) }}</p>
          <p v-if="runDetail.metrics.spread_cost != null" class="lab-sub">
            Spread {{ formatMoney(runDetail.metrics.spread_cost) }} · Slippage {{ formatMoney(runDetail.metrics.slippage_cost) }}
            · Fees {{ formatMoney(runDetail.metrics.fees) }} · AI USD {{ runDetail.metrics.ai_cost_usd.toFixed(4) }}
            · Dividends {{ formatMoney(runDetail.metrics.dividend_income) }} · Average exposure {{ formatPct(runDetail.metrics.exposure_pct) }}
          </p>
          <details v-for="field in ['playbook','regime','cluster','holding_period'].filter(key => runDetail.metrics['by_' + key]?.length)" :key="field">
            <summary v-if="runDetail.metrics['by_' + field]?.length">Results by {{ field.replace('_',' ') }}</summary>
            <div class="table-wrap"><table class="lab-table">
              <thead><tr><th>Group</th><th>Entries</th><th>Win rate</th><th>Gross</th><th>Trading costs</th><th>Net before AI</th></tr></thead>
              <tbody><tr v-for="row in runDetail.metrics['by_' + field]" :key="row[field]">
                <td>{{ row[field] }}</td><td>{{ row.trades }}</td><td>{{ formatPct(row.win_rate) }}</td>
                <td>{{ formatSignedMoney(row.gross_pnl) }}</td><td>{{ formatMoney(row.trading_costs) }}</td><td>{{ formatSignedMoney(row.net_pnl) }}</td>
              </tr></tbody>
            </table></div>
          </details>
          <BullChart v-if="chartLines.length && chartLines[0].points.length >= 2" :lines="chartLines" :tools="false" height="240px"
                     :price-format="v => '$' + Number(v).toFixed(0)" />

          <div v-if="runDetail.metrics.per_symbol?.length" class="sub-section">
            <h4>Per-Stock Breakdown</h4>
            <div class="table-wrap">
              <table class="lab-table">
                <thead>
                  <tr><th>Symbol</th><th>Trades</th><th>Trims</th><th>Win %</th><th>Expectancy</th><th>Net P&amp;L</th></tr>
                </thead>
                <tbody>
                  <tr v-for="s in runDetail.metrics.per_symbol" :key="s.symbol">
                    <td><strong>{{ s.symbol }}</strong></td>
                    <td>{{ s.trades }}</td>
                    <td>{{ s.trims }}</td>
                    <td>{{ s.win_rate.toFixed(1) }}%</td>
                    <td :class="toneOf(s.expectancy_r)">{{ formatR(s.expectancy_r) }}</td>
                    <td :class="toneOf(s.net_pnl)">{{ formatSignedMoney(s.net_pnl) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <div v-if="runDetail.trades?.length" class="sub-section">
            <h4>Trades &amp; Partial Trims ({{ runDetail.trades.length }})</h4>
            <div class="table-wrap">
              <table class="lab-table">
                <thead>
                  <tr><th>Symbol</th><th>Playbook</th><th>Type</th><th>Qty</th><th>Entry</th><th>Exit</th><th>Reason</th><th>R</th><th>MFE / MAE</th><th>P&amp;L</th><th>AI</th></tr>
                </thead>
                <tbody>
                  <tr v-for="t in runDetail.trades.slice(0, 150)" :key="t.id">
                    <td><strong>{{ t.symbol }}</strong></td>
                    <td>{{ t.playbook }}</td>
                    <td><span class="pill" :class="{ trim: t.is_trim }">{{ t.is_trim ? `Trim #${t.trim_level}` : 'Full exit' }}</span></td>
                    <td>{{ t.quantity }}</td>
                    <td>${{ Number(t.entry_price).toFixed(2) }}</td>
                    <td>${{ Number(t.exit_price).toFixed(2) }}</td>
                    <td>{{ t.exit_reason }}</td>
                    <td :class="toneOf(t.r_multiple)">{{ formatR(t.r_multiple) }}</td>
                    <td>{{ formatR(t.mfe_r) }} / {{ formatR(t.mae_r) }}</td>
                    <td :class="toneOf(t.realized_pnl)">{{ formatSignedMoney(t.realized_pnl) }}</td>
                    <td>{{ t.ai_verdict || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </div>
    </div>
  </section>
</template>

<style scoped>
.lab-page { display: grid; grid-template-columns:minmax(0,1fr); gap: 16px; }
.lab-sub { margin: 4px 0 0; color: var(--term-text-muted, #52606d); font-size: 13px; max-width: 78ch; }
.lab-hw-pill { display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border: 1px solid var(--term-border, #d5dce2); border-radius: 6px; font-size: 12px; font-family: var(--term-mono, monospace); height: fit-content; }
.lab-error { padding: 10px 12px; border: 1px solid #dc2626; border-radius: 6px; background: #fef2f2; color: #991b1b; font-size: 13px; }
.lab-form { display: grid; gap: 14px; }
.lab-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 10px; }
.lab-grid label { display: grid; gap: 4px; font-size: 12px; font-weight: 600; }
.lab-toggles { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; font-size: 13px; }
.lab-check { display: inline-flex; align-items: center; gap: 6px; }
.lab-symbols { display: grid; gap: 8px; }
.lab-sym-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; font-size: 13px; }
.lab-presets { display: flex; flex-wrap: wrap; gap: 6px; }
.lab-presets button { padding: 3px 8px; font-size: 12px; }
.lab-sym-chips { display: flex; flex-wrap: wrap; gap: 5px; max-height: 112px; overflow-y: auto; }
.sym-chip { padding: 3px 8px; font-size: 12px; border-radius: 4px; border: 1px solid var(--term-border, #cbd5e1); background: transparent; cursor: pointer; }
.sym-chip.active { background: var(--term-accent, #1d4ed8); color: #fff; border-color: var(--term-accent, #1d4ed8); }
.lab-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.lab-note { color: var(--term-text-muted, #64748b); font-size: 12px; }
.lab-layout { display: grid; grid-template-columns: minmax(220px, 280px) minmax(0,1fr); gap: 14px; align-items: start; }
@media (max-width: 960px) { .lab-layout { grid-template-columns: 1fr; } }
.exp-list { list-style: none; padding: 0; margin: 0; display: grid; gap: 6px; }
.exp-list button { width: 100%; display: grid; gap: 2px; text-align: left; padding: 8px 10px; border: 1px solid var(--term-border, #d5dce2); border-radius: 6px; background: transparent; cursor: pointer; }
.exp-list button.selected { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); }
.exp-meta, .exp-status { font-size: 11.5px; color: var(--term-text-muted, #64748b); }
.lab-main { display: grid; gap: 14px; min-width: 0; }
.lab-exp-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: start; gap: 10px; margin-bottom: 10px; }
.variant-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 10px; margin-bottom: 12px; }
.variant-card { border: 1px solid var(--term-border, #d5dce2); border-radius: 6px; padding: 10px 12px; }
.variant-card h3 { margin: 0 0 8px; font-size: 13px; text-transform: uppercase; letter-spacing: .04em; }
.variant-card dl { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 10px; margin: 0; font-size: 12px; }
.variant-card dt { color: var(--term-text-muted, #64748b); }
.variant-card dd { margin: 0; font-weight: 600; }
.table-wrap { overflow-x: auto; }
.lab-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
.lab-table th, .lab-table td { padding: 6px 8px; border-bottom: 1px solid var(--term-border, #e2e8f0); text-align: left; white-space: nowrap; }
.lab-table th button { border: 0; background: transparent; padding: 0; font: inherit; font-weight: 700; cursor: pointer; }
.lab-table tbody tr { cursor: pointer; }
.lab-table tbody tr.selected { background: var(--term-accent-soft, #eff6ff); }
.pill { display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 11px; border: 1px solid var(--term-border, #cbd5e1); }
.pill.trim { border-color: #16a34a; color: #15803d; }
.gain { color: #15803d; font-weight: 600; }
.loss { color: #dc2626; font-weight: 600; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12.5px; }
.sub-section { margin-top: 14px; }
.sub-section h4 { margin: 0 0 6px; font-size: 13px; }
.danger-btn { border: 1px solid #dc2626; color: #dc2626; background: transparent; padding: 5px 10px; border-radius: 5px; cursor: pointer; }
</style>
