<script setup>
// Option quote history (Prompt 101): what the recorder has stored, licensed CSV files, and replays of signals on those
// quotes. PAPER only. Nothing is asked of the backend before the section is opened, and nothing here can place an order.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { createRequestScope } from '../environment'
import { curveToLines, formatMoney, formatPct, formatR, formatSignedMoney, toneOf } from '../simLab'
import {
  IMPORT_URL, REPLAYS_URL, REPLAY_INTERVALS, RISK_BASES, SCHWAB_DATASET, STRUCTURES,
  comparisonView, contractsText, costRows, count, coverageRows, dailyCurve, datasetName, detailText, diskText, emptyImport, emptyReplay, evidenceView,
  failureView, fillRows, firstRows, healthView, importBody, importProblem, importedText, isRunning, labRunNote, labRunText, metricRows, openRows,
  optionHistoryUrl, premium, rangeNote, reasonText, recordedRange, recordedSymbols, rejectionRows, replayBody, replayProblem, secondsText, sourceText,
  statusText, timeText,
} from '../optionHistory'
import BullChart from './BullChart.vue'

const props = defineProps({ profile: { type: Object, required: true } })
const POLL_MS = 2_000, STATUS_MS = 60_000

const opened = ref(false)          // stays true once opened, so closing the section keeps what was typed
const open = ref(false)
const status = ref(null), datasets = ref([]), columns = ref({ required: [], optional: [] }), coverage = ref(null), labCoverage = ref(null), labRuns = ref([])
const replays = ref([]), selectedId = ref(''), replay = ref(null)
const datasetId = ref(SCHWAB_DATASET)
const form = reactive(emptyReplay()), upload = reactive(emptyImport())
const file = ref(null), picker = ref(0), importRows = ref([]), imported = ref('')
const errors = reactive({}), busy = ref(''), confirming = ref('')
/** Answers for another profile, dataset or replay are dropped: one scope for each. */
const page = createRequestScope(), quotes = createRequestScope(), detail = createRequestScope()
let pollTimer, statusTimer

const profileId = computed(() => props.profile?.id ?? '')
const health = computed(() => healthView(status.value))
const captured = computed(() => (status.value?.session?.symbols ?? []).map(row => ({ ...row, tone: row.captured >= status.value.session.slots_due ? 'good' : row.captured ? 'warn' : 'bad' })))
const dataset = computed(() => datasets.value.find(item => item.id === datasetId.value) ?? null)
const imports = computed(() => datasets.value.filter(item => item.source !== 'schwab'))
const table = computed(() => coverageRows(coverage.value))
const range = computed(() => recordedRange(coverage.value))
const cached = computed(() => new Set((labCoverage.value?.intervals?.[form.interval]?.symbols ?? []).map(row => row.symbol)))
/** Tickers of the dataset. Without cached candles of this interval, the strategy has nothing to read. */
const tickers = computed(() => recordedSymbols(coverage.value).map(symbol => ({ symbol, usable: !labCoverage.value || cached.value.has(symbol) })))
const chosen = computed(() => tickers.value.filter(item => item.usable && form.symbols.includes(item.symbol)).map(item => item.symbol))
const labRun = computed(() => labRuns.value.find(run => run.id === form.run_id) ?? null)
const note = computed(() => coverage.value ? rangeNote(range.value, form.start_date, form.end_date) : '')
const result = computed(() => replay.value?.result ?? null)
const evidence = computed(() => evidenceView(result.value))
const comparison = computed(() => result.value && comparisonView(result.value))
const costs = computed(() => result.value ? costRows(result.value) : [])
const rejected = computed(() => result.value ? rejectionRows(result.value) : [])
const refused = computed(() => firstRows(result.value?.rejections ?? []))
const trades = computed(() => firstRows(result.value?.trades ?? []))
const fills = computed(() => firstRows(result.value ? fillRows(result.value) : []))
const holding = computed(() => result.value ? openRows(result.value) : [])
const lines = computed(() => curveToLines(dailyCurve(result.value)))

// ---------------------------------------------------------------- reads

/** A failed read says so in its own part of the section and leaves the last answer on screen. */
const read = (scope, key, url, done) => scope.run(signal => requestJson(url, { signal }), value => { delete errors[key]; done(value) },
  cause => { errors[key] = cause.message })
const url = (path, query) => optionHistoryUrl(path, profileId.value, query)

const loadStatus = () => read(page, 'status', url('status'), value => { status.value = value })
const loadDatasets = () => read(page, 'datasets', url('datasets'), value => {
  datasets.value = value.datasets
  columns.value = value.columns
})
const loadLabRuns = () => read(page, 'labRuns', url('lab-runs'), value => { labRuns.value = value.runs })
const loadLabCoverage = () => read(page, 'candles', '/api/sim-lab/coverage', value => {
  labCoverage.value = value
  if (value.strategies?.length && !value.strategies.includes(form.strategy)) form.strategy = value.strategies[0]
})
const loadReplays = () => read(page, 'replays', url('replays'), value => { replays.value = value.replays })

function loadCoverage(fresh = false) {
  quotes.next()
  return read(quotes, 'coverage', url('coverage', { dataset_id: datasetId.value }), value => {
    coverage.value = value
    if (!fresh && form.start_date) return
    form.symbols = recordedSymbols(value)
    form.start_date = range.value?.start ?? ''
    form.end_date = range.value?.end ?? ''
  })
}
async function loadReplay(id) {
  detail.next()
  if (selectedId.value !== id) replay.value = null
  selectedId.value = id
  await read(detail, 'replay', url('replays/' + encodeURIComponent(id)), value => { replay.value = value })
}

async function refresh() {
  clearTimeout(pollTimer)
  clearTimeout(statusTimer)
  if (!open.value || !profileId.value) return
  const first = !coverage.value
  await Promise.all([loadStatus(), loadDatasets(), loadLabRuns(), loadLabCoverage(), loadReplays(), loadCoverage(first)])
  const latest = selectedId.value || replays.value[0]?.id
  if (latest && open.value) await loadReplay(latest)
  schedule()
}
function schedule() {
  clearTimeout(pollTimer)
  clearTimeout(statusTimer)
  if (!open.value) return
  if (replays.value.some(isRunning)) pollTimer = setTimeout(poll, POLL_MS)
  statusTimer = setTimeout(async () => {
    if (!document.hidden) await loadStatus()
    schedule()
  }, STATUS_MS)
}
/** Asks only for the replays that run: the list carries the summary of every stored one. */
async function poll() {
  const running = replays.value.filter(isRunning).map(item => item.id)
  let ended = false
  await Promise.all(running.map(id => read(page, 'replays', url('replays/' + encodeURIComponent(id)), value => {
    if (id === selectedId.value) replay.value = value
    ended ||= !isRunning(value)
  })))
  if (ended || errors.replays) await loadReplays()          // also when one is gone: another tab may have deleted it
  schedule()
}

function toggled(event) {
  open.value = event.target.open
  if (open.value) opened.value = true
  refresh()
}
function reset() {
  for (const scope of [page, quotes, detail]) scope.next()
  status.value = coverage.value = replay.value = file.value = null
  datasets.value = []
  labRuns.value = []
  replays.value = []
  importRows.value = []
  selectedId.value = busy.value = confirming.value = imported.value = ''
  datasetId.value = SCHWAB_DATASET
  picker.value += 1
  for (const key of Object.keys(errors)) delete errors[key]
  Object.assign(form, emptyReplay())
  Object.assign(upload, emptyImport())
}
watch(profileId, () => { reset(); refresh() })
watch(datasetId, (id, before) => {
  if (id === before) return
  coverage.value = null
  if (open.value) loadCoverage(true)
})
watch(() => form.run_id, () => {
  if (labRun.value) Object.assign(form, { start_date: labRun.value.start_date, end_date: labRun.value.end_date })
})
watch(() => upload.dataset_id, id => {
  const into = imports.value.find(item => item.id === id)
  if (into) Object.assign(upload, { name: into.name, vendor: into.vendor, license_ref: into.license_ref })
})
onBeforeUnmount(() => {
  open.value = false
  clearTimeout(pollTimer)
  clearTimeout(statusTimer)
  for (const scope of [page, quotes, detail]) scope.dispose()
})

// ---------------------------------------------------------------- writes

/** Sends one change at a time. The answer of a write that was sent is never cut off, only dropped after a profile change. */
async function write(kind, key, work, done, lostText) {
  if (busy.value) return
  busy.value = kind
  delete errors[key]
  let again = false
  const applied = await page.run(work, done, cause => {
    const failure = failureView(cause, lostText)
    errors[key] = failure.message
    if (key === 'import') importRows.value = failure.rows
    again = true
  })
  if (applied) busy.value = ''
  return applied && !again
}
function toggleTicker(symbol) {
  form.symbols = form.symbols.includes(symbol) ? form.symbols.filter(item => item !== symbol) : [...form.symbols, symbol]
}
async function launch() {
  const ready = { ...form, dataset_id: datasetId.value, symbols: chosen.value }
  const problem = replayProblem(ready)
  if (problem) { errors.launch = problem; return }
  const started = await write('launch', 'launch', () => postJson(REPLAYS_URL, replayBody(profileId.value, ready)), value => {
    detail.next()
    replays.value = [{ ...value, summary: null }, ...replays.value]
    selectedId.value = value.id
    replay.value = value
    delete errors.replay
  }, 'No answer arrived, so the replay may have started. Check the list below before you run it again.')
  if (started === false) await loadReplays()
  schedule()
}
function choose(event) {
  file.value = event.target.files[0] ?? null
  importRows.value = []
  imported.value = ''
  delete errors.import
}
async function importFile() {
  const problem = importProblem(upload, file.value)
  importRows.value = []
  imported.value = ''
  if (problem) { errors.import = problem; return }
  const body = { ...upload }, into = profileId.value, source = file.value
  let stored = ''
  const done = await write('import', 'import', async () => postJson(IMPORT_URL, importBody(into, body, await source.text())), value => {
    imported.value = importedText(value)
    stored = value.dataset_id
    file.value = null
    picker.value += 1
    Object.assign(upload, emptyImport())
  }, 'No answer arrived, so the file may have been stored. Check the datasets before you import it again.')
  if (done === undefined) return
  await loadDatasets()
  if (!stored) return
  if (datasetId.value === stored) await loadCoverage(true)
  else datasetId.value = stored
}
/** The first press asks, the second one deletes. */
async function remove(kind, id) {
  if (confirming.value !== id) { confirming.value = id; return }
  confirming.value = ''
  const done = await write('delete', kind === 'datasets' ? 'datasets' : 'replays', () => requestJson(url(kind + '/' + encodeURIComponent(id)), { method: 'DELETE' }), () => {
    if (kind === 'datasets') {
      if (datasetId.value === id) datasetId.value = SCHWAB_DATASET
      if (upload.dataset_id === id) Object.assign(upload, emptyImport())
      datasets.value = datasets.value.filter(item => item.id !== id)
      return
    }
    replays.value = replays.value.filter(item => item.id !== id)
    if (selectedId.value !== id) return
    detail.next()
    selectedId.value = ''
    replay.value = null
  })
  if (done) await (kind === 'datasets' ? loadStatus() : undefined)
}
</script>

<template>
  <details class="oh" data-testid="option-history" @toggle="toggled">
    <summary>
      <strong>Option quote history and replay</strong>
      <span>Test signals on recorded bid and ask quotes instead of modeled option prices. PAPER only.</span>
    </summary>

    <div v-if="opened" class="oh-body">
      <section data-testid="oh-health">
        <header class="oh-head">
          <h3>Data health</h3>
          <button type="button" class="oh-small" @click="refresh">Refresh</button>
        </header>
        <p v-if="errors.status" class="oh-error" role="alert">{{ errors.status }}{{ status ? ' The values below are from the last answer.' : '' }}</p>
        <template v-if="status">
          <p class="oh-verdict"><span class="oh-chip" :data-tone="health.tone">{{ health.label }}</span> {{ health.note }}</p>
          <dl class="oh-stats">
            <div><dt>Last snapshot</dt><dd>{{ timeText(status.last_success_at) }}</dd></div>
            <div><dt>Next snapshot</dt><dd>{{ timeText(status.next_capture_at) }}</dd></div>
            <div><dt>Storage (estimate)</dt><dd>{{ diskText(status.disk) }}</dd></div>
            <div><dt>Contracts recorded</dt><dd>{{ status.min_dte }}–{{ status.max_dte }} days, near the stock price</dd></div>
          </dl>
          <div v-if="status.session?.date" class="oh-today">
            <h4>Today, {{ status.session.date }} · {{ count(status.session.slots_due) }} snapshots due per ticker</h4>
            <ul class="oh-tickers">
              <li v-for="row in captured" :key="row.symbol" :title="`Last snapshot ${timeText(row.last_at)}, ${row.tracked_contracts} selected contracts followed to their exit`">
                <strong>{{ row.symbol }}</strong> <span class="oh-num" :data-tone="row.tone">{{ row.captured }}/{{ status.session.slots_due }}</span>
              </li>
            </ul>
          </div>
          <details v-if="status.gaps.length" class="oh-more" data-testid="oh-gaps">
            <summary>Missed today ({{ status.gaps.length }})</summary>
            <ul><li v-for="gap in status.gaps" :key="gap.symbol + gap.reason"><strong>{{ gap.symbol }}</strong> {{ reasonText(gap.reason) }}, {{ count(gap.attempts) }} {{ gap.attempts === 1 ? 'time' : 'times' }}, last {{ timeText(gap.last_at) }}</li></ul>
          </details>
        </template>
        <p v-else-if="!errors.status" class="oh-muted" role="status">Loading…</p>
      </section>

      <section data-testid="oh-coverage">
        <header class="oh-head">
          <h3>Coverage</h3>
          <label class="oh-inline">Dataset
            <select v-model="datasetId" :disabled="busy === 'launch'">
              <option v-if="!datasets.length" :value="datasetId">Recorded Schwab quotes</option>
              <option v-for="item in datasets" :key="item.id" :value="item.id">{{ datasetName(item) }}</option>
            </select>
          </label>
        </header>
        <p v-if="errors.coverage" class="oh-error" role="alert">{{ errors.coverage }}</p>
        <template v-if="coverage">
          <p class="oh-muted">{{ coverage.start_date }} to {{ coverage.end_date }} · {{ count(coverage.sessions) }} sessions · one snapshot expected every five minutes</p>
          <p v-if="!table.length || !range" class="oh-muted">No quotes are stored in this dataset yet.</p>
          <div v-if="table.length" class="oh-scroll">
            <table>
              <thead><tr><th>Ticker</th><th>Coverage</th><th>Snapshots</th><th>Quotes</th><th>Stored</th><th>Followed quotes missing</th><th class="oh-wide">Incomplete sessions</th></tr></thead>
              <tbody>
                <tr v-for="row in table" :key="row.symbol">
                  <th scope="row">{{ row.symbol }}</th>
                  <td class="oh-num" :data-tone="row.tone">{{ row.pct }}</td>
                  <td class="oh-num">{{ row.slots }}</td>
                  <td class="oh-num">{{ count(row.quotes) }}</td>
                  <td>{{ row.span }}</td>
                  <td class="oh-num">{{ count(row.tracked_missing) }} / {{ count(row.tracked_expected) }}</td>
                  <td class="oh-wide">
                    <details v-if="row.incomplete_sessions"><summary>{{ count(row.incomplete_sessions) }}</summary>{{ row.missing }}</details>
                    <template v-else>None</template>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <details v-if="coverage.reasons.length" class="oh-more">
            <summary>Why snapshots are missing ({{ coverage.reasons.length }})</summary>
            <ul><li v-for="row in coverage.reasons" :key="row.symbol + row.reason"><strong>{{ row.symbol }}</strong> {{ reasonText(row.reason) }}, {{ count(row.attempts) }} {{ row.attempts === 1 ? 'time' : 'times' }} in {{ count(row.sessions) }} {{ row.sessions === 1 ? 'session' : 'sessions' }}</li></ul>
          </details>
        </template>
        <p v-else-if="!errors.coverage" class="oh-muted" role="status">Loading…</p>
      </section>

      <section data-testid="oh-import">
        <details>
          <summary><h3>Import licensed quotes</h3><span class="oh-muted">{{ imports.length ? `${count(imports.length)} imported` : 'CSV, up to 25 MB' }}</span></summary>
          <p v-if="errors.datasets" class="oh-error" role="alert">{{ errors.datasets }}</p>
          <ul v-if="imports.length" class="oh-list">
            <li v-for="item in imports" :key="item.id">
              <span><strong>{{ item.name }}</strong> {{ item.vendor }} · {{ item.license_ref }} · {{ count(item.quote_rows) }} quotes</span>
              <button type="button" class="oh-small oh-danger" :disabled="Boolean(busy)" @click="remove('datasets', item.id)">{{ confirming === item.id ? 'Confirm: delete its quotes' : 'Delete' }}</button>
            </li>
          </ul>
          <form class="oh-form" data-testid="oh-import-form" @submit.prevent="importFile">
            <div class="oh-grid">
              <label>CSV file<input :key="picker" type="file" accept=".csv,text/csv" :disabled="busy === 'import'" @change="choose"></label>
              <label>Add to
                <select v-model="upload.dataset_id" :disabled="busy === 'import'">
                  <option value="">New dataset</option>
                  <option v-for="item in imports" :key="item.id" :value="item.id">{{ datasetName(item) }}</option>
                </select>
              </label>
              <label>Dataset name<input v-model="upload.name" type="text" maxlength="80" :disabled="busy === 'import' || Boolean(upload.dataset_id)"></label>
              <label>Vendor<input v-model="upload.vendor" type="text" maxlength="80" :disabled="busy === 'import' || Boolean(upload.dataset_id)"></label>
              <label>Licence or invoice reference<input v-model="upload.license_ref" type="text" maxlength="200" :disabled="busy === 'import'"></label>
            </div>
            <label class="oh-check"><input v-model="upload.license_confirmed" type="checkbox" :disabled="busy === 'import'"> My licence allows me to store and test with this data</label>
            <details class="oh-more"><summary>File format</summary>
              <p>Required columns: <code>{{ columns.required.join(', ') }}</code></p>
              <p>Optional columns: <code>{{ columns.optional.join(', ') }}</code></p>
              <p>Times need a UTC offset. Any invalid row refuses the whole file. Delayed quotes are refused. A contract needs delta to be selected.</p>
            </details>
            <div class="oh-actions"><button type="submit" class="oh-primary" :disabled="Boolean(busy)">{{ busy === 'import' ? 'Checking and storing…' : 'Import file' }}</button></div>
          </form>
          <p v-if="imported" class="oh-done" role="status">{{ imported }}</p>
          <p v-if="errors.import" class="oh-error" role="alert">{{ errors.import }}</p>
          <ul v-if="importRows.length" class="oh-rows" data-testid="oh-import-rows"><li v-for="row in importRows" :key="row.row"><strong>Row {{ row.row }}</strong> {{ row.reason }}</li></ul>
        </details>
      </section>

      <section data-testid="oh-replay-form">
        <h3>Replay signals on quotes</h3>
        <p class="oh-muted">Each signal picks a contract on one snapshot and fills on the next, at the ask to buy and the bid to sell. Quotes come from the dataset chosen under Coverage.</p>
        <form class="oh-form" @submit.prevent="launch">
          <div class="oh-tabs" role="group" aria-label="Signals">
            <button type="button" :aria-pressed="form.source === 'cached'" @click="form.source = 'cached'">Strategy on cached candles</button>
            <button type="button" :aria-pressed="form.source === 'lab_run'" @click="form.source = 'lab_run'">Existing Lab run</button>
          </div>
          <template v-if="form.source === 'cached'">
            <p v-if="errors.candles" class="oh-error" role="alert">{{ errors.candles }}</p>
            <div class="oh-grid">
              <label>Strategy
                <select v-model="form.strategy"><option v-for="name in (labCoverage?.strategies ?? [form.strategy])" :key="name" :value="name">{{ name }}</option></select>
              </label>
              <label>Candles
                <select v-model="form.interval"><option v-for="interval in REPLAY_INTERVALS" :key="interval" :value="interval">{{ interval }}</option></select>
              </label>
            </div>
            <div class="oh-chips" role="group" aria-label="Tickers">
              <button v-for="item in tickers" :key="item.symbol" type="button" :aria-pressed="chosen.includes(item.symbol)" :disabled="!item.usable"
                      :title="item.usable ? '' : `No cached ${form.interval} candles`" @click="toggleTicker(item.symbol)">{{ item.symbol }}</button>
              <span v-if="coverage && !tickers.length" class="oh-muted">No tickers with stored quotes.</span>
              <span v-else-if="tickers.some(item => !item.usable)" class="oh-muted">Greyed tickers have no cached {{ form.interval }} candles.</span>
            </div>
          </template>
          <template v-else>
            <p v-if="errors.labRuns" class="oh-error" role="alert">{{ errors.labRuns }}</p>
            <p v-if="!labRuns.length && !errors.labRuns" class="oh-muted">No finished Lab run with trades yet.</p>
            <div v-else class="oh-grid">
              <label class="oh-span">Lab run
                <select v-model="form.run_id"><option value="">Choose a run</option><option v-for="run in labRuns" :key="run.id" :value="run.id">{{ labRunText(run) }}</option></select>
              </label>
            </div>
            <p v-if="labRun" class="oh-muted">{{ labRunNote(labRun) }}</p>
          </template>
          <div class="oh-grid">
            <label>Replay name<input v-model="form.name" type="text" maxlength="120"></label>
            <label>First day<input v-model="form.start_date" type="date"></label>
            <label>Last day<input v-model="form.end_date" type="date"></label>
            <label>Structure
              <select v-model="form.structure"><option v-for="item in STRUCTURES" :key="item.id" :value="item.id">{{ item.label }}</option></select>
            </label>
            <label>Starting equity ($)<input v-model="form.starting_equity" type="number" min="1000" step="any"></label>
            <label>Risk per trade (%)<input v-model="form.risk_pct" type="number" min="0.1" max="5" step="any"></label>
          </div>
          <p v-if="note" class="oh-warn" role="status" data-testid="oh-range-note">{{ note }}</p>
          <details class="oh-more">
            <summary>Limits, exits and costs</summary>
            <div class="oh-grid">
              <label>Risk counts
                <select v-model="form.risk_basis"><option v-for="item in RISK_BASES" :key="item.id" :value="item.id">{{ item.label }}</option></select>
              </label>
              <label>Largest position (% of equity)<input v-model="form.max_position_pct" type="number" min="1" max="50" step="any"></label>
              <label>Open positions, at most<input v-model="form.max_positions" type="number" min="1" max="20"></label>
              <label>Contracts per trade, at most<input v-model="form.max_contracts" type="number" min="1" max="200"></label>
              <label>Entry window (minutes)<input v-model="form.entry_window_minutes" type="number" min="0" max="390"></label>
              <label>Exit without follow-through after (sessions, 0 = off)<input v-model="form.follow_through_sessions" type="number" min="0" max="20"></label>
              <label>Commission per contract ($)<input v-model="form.commission_per_contract" type="number" min="0.65" max="10" step="any"></label>
              <label>Slippage per share ($)<input v-model="form.slippage_per_share" type="number" min="0.01" max="1" step="any"></label>
            </div>
            <label class="oh-check"><input v-model="form.partial_exits" type="checkbox"> Trim winners in steps</label>
            <label class="oh-check"><input v-model="form.follow_signal_exit" type="checkbox"> Exit when the signal ends</label>
            <label class="oh-check"><input v-model="form.confirm_entry" type="checkbox"> Skip the entry if the stock moves against the signal first</label>
            <p class="oh-muted">Costs can be raised, never lowered below the defaults.</p>
          </details>
          <div class="oh-actions">
            <button type="submit" class="oh-primary" data-testid="oh-launch" :disabled="Boolean(busy)">{{ busy === 'launch' ? 'Starting…' : 'Run quote replay' }}</button>
            <p v-if="errors.launch" class="oh-error" role="alert">{{ errors.launch }}</p>
          </div>
        </form>
      </section>

      <section data-testid="oh-replays">
        <h3>Replays</h3>
        <p v-if="errors.replays" class="oh-error" role="alert">{{ errors.replays }}</p>
        <p v-if="!replays.length && !errors.replays" class="oh-muted">No replays yet.</p>
        <ul v-if="replays.length" class="oh-list">
          <li v-for="item in replays" :key="item.id">
            <button type="button" class="oh-pick" :aria-pressed="item.id === selectedId" @click="loadReplay(item.id)">
              <strong>{{ item.name }}</strong>
              <span>{{ statusText(item) }}<template v-if="item.summary"> · <b :class="toneOf(item.summary.metrics.net_pnl)">{{ formatSignedMoney(item.summary.metrics.net_pnl) }}</b> · {{ item.summary.evidence.coverage_complete ? 'complete data' : 'incomplete data' }}</template></span>
              <small>{{ item.request.start_date }} to {{ item.request.end_date }} · {{ sourceText(item.request) }}</small>
            </button>
            <button v-if="!isRunning(item)" type="button" class="oh-small oh-danger" :disabled="Boolean(busy)" :aria-label="`Delete ${item.name}`" @click="remove('replays', item.id)">{{ confirming === item.id ? 'Confirm' : 'Delete' }}</button>
          </li>
        </ul>
      </section>

      <section v-if="selectedId" data-testid="oh-result" aria-live="polite">
        <header class="oh-head"><h3>{{ replay?.name ?? 'Replay' }}</h3><span v-if="replay" class="oh-muted">{{ statusText(replay) }}</span></header>
        <p v-if="errors.replay" class="oh-error" role="alert">{{ errors.replay }}</p>
        <p v-if="replay?.error" class="oh-error" role="alert">{{ replay.error }}</p>
        <p v-if="isRunning(replay)" role="status">Replaying the recorded snapshots. This page updates by itself.</p>
        <p v-else-if="!replay && !errors.replay" class="oh-muted" role="status">Loading…</p>

        <template v-if="result">
          <div class="oh-evidence" :data-tone="evidence.tone" data-testid="oh-evidence">
            <p><span class="oh-chip" :data-tone="evidence.tone">{{ evidence.label }}</span> {{ evidence.note }}</p>
            <p class="oh-muted">Prices come from {{ evidence.origin }}. {{ count(result.range.sessions) }} sessions, {{ result.range.start_date }} to {{ result.range.end_date }}.</p>
            <details v-if="evidence.blockers.length" class="oh-more"><summary>What is missing ({{ count(result.evidence.blocker_count) }})</summary>
              <ul><li v-for="text in evidence.blockers" :key="text">{{ detailText(text) }}</li></ul>
              <p v-if="evidence.hidden" class="oh-muted">And {{ count(evidence.hidden) }} more.</p>
            </details>
          </div>

          <dl class="oh-stats" data-testid="oh-metrics">
            <div v-for="item in metricRows(result)" :key="item.label" :title="item.hint"><dt>{{ item.label }}</dt><dd :class="item.tone">{{ item.value }}</dd></div>
          </dl>
          <BullChart v-if="lines[0]?.points.length >= 2" :lines="lines" :tools="false" height="220px" label="Closing equity of the replay beside SPY on the same starting balance." :price-format="value => '$' + Math.round(value).toLocaleString('en-US')" />

          <div class="oh-pair">
            <div data-testid="oh-comparison">
              <h4>Quotes against the model</h4>
              <table>
                <tbody><tr v-for="row in comparison.rows" :key="row.label"><th scope="row">{{ row.label }}</th><td class="oh-num" :class="row.tone">{{ row.value }}</td></tr></tbody>
              </table>
              <p>{{ comparison.note }}</p>
              <p class="oh-muted">Closed contracts only, at the same fill times. Modeled prices are for comparison and never count as evidence.</p>
            </div>
            <div data-testid="oh-rejections">
              <h4>Signals: {{ count(result.signals.filled) }} filled, {{ count(result.signals.rejected) }} rejected of {{ count(result.signals.total) }}</h4>
              <table v-if="rejected.length">
                <tbody><tr v-for="row in rejected" :key="row.reason"><th scope="row">{{ row.label }}<small v-if="row.data" class="oh-flag">missing data</small></th><td class="oh-num">{{ count(row.count) }}</td></tr></tbody>
              </table>
              <p v-else class="oh-muted">No signal was rejected.</p>
            </div>
          </div>

          <details v-if="refused.rows.length" class="oh-more"><summary>Rejected signals ({{ count(result.signals.rejected) }})</summary>
            <div class="oh-scroll"><table>
              <thead><tr><th>Ticker</th><th>Direction</th><th>Signal</th><th>Rejected</th><th>Reason</th><th class="oh-wide">Detail</th></tr></thead>
              <tbody><tr v-for="(row, index) in refused.rows" :key="index">
                <th scope="row">{{ row.symbol }}</th><td>{{ row.direction ?? '—' }}</td><td>{{ timeText(row.decided_at) }}</td><td>{{ timeText(row.at) }}</td><td>{{ reasonText(row.reason) }}</td><td class="oh-wide">{{ detailText(row.detail) || '—' }}</td>
              </tr></tbody>
            </table></div>
            <p v-if="refused.more" class="oh-muted">{{ refused.more }}</p>
          </details>

          <details v-if="trades.rows.length" class="oh-more" data-testid="oh-trades"><summary>Trades ({{ count(result.trades.length) }})</summary>
            <div class="oh-scroll"><table>
              <thead><tr><th>Contract</th><th>Quantity</th><th>Entry</th><th>Exit</th><th>Paid</th><th>Received</th><th>Exit reason</th><th>R</th><th>Fees</th><th>P&amp;L</th><th>Modeled P&amp;L</th></tr></thead>
              <tbody><tr v-for="(trade, index) in trades.rows" :key="index">
                <th scope="row">{{ contractsText(trade.contracts) }}</th><td class="oh-num">{{ trade.quantity }}</td><td>{{ timeText(trade.entry_at) }}</td><td>{{ timeText(trade.exit_at) }}</td>
                <td class="oh-num">{{ premium(trade.entry_price) }}</td><td class="oh-num">{{ premium(trade.exit_price) }}</td><td>{{ reasonText(trade.exit_reason) }}</td><td class="oh-num" :class="toneOf(trade.r_multiple)">{{ formatR(trade.r_multiple) }}</td>
                <td class="oh-num">{{ formatMoney(trade.fees) }}</td><td class="oh-num" :class="toneOf(trade.realized_pnl)">{{ formatSignedMoney(trade.realized_pnl) }}</td><td class="oh-num">{{ formatSignedMoney(trade.theoretical.pnl) }}</td>
              </tr></tbody>
            </table></div>
            <p v-if="trades.more" class="oh-muted">{{ trades.more }}</p>
          </details>

          <details v-if="holding.length" class="oh-more" data-testid="oh-open"><summary>Still open at the end ({{ count(holding.length) }})</summary>
            <div class="oh-scroll"><table>
              <thead><tr><th>Contract</th><th>Quantity</th><th>Entry</th><th>Paid</th><th>Last mark (bid side)</th><th>Mid</th><th>Modeled</th><th>Unrealized P&amp;L</th></tr></thead>
              <tbody><tr v-for="row in holding" :key="row.id">
                <th scope="row">{{ contractsText(row.contracts) }}</th><td class="oh-num">{{ row.open_quantity }}</td><td>{{ timeText(row.entry_at) }}</td><td class="oh-num">{{ premium(row.entry_price) }}</td>
                <td class="oh-num">{{ premium(row.mark?.executable) }}<small v-if="row.mark?.stale" class="oh-flag">old</small><small v-if="row.mark?.residual" class="oh-flag">{{ row.mark.residual }} without a buyer</small></td><td class="oh-num">{{ premium(row.mark?.mid) }}</td><td class="oh-num">{{ premium(row.mark?.theoretical) }}</td>
                <td class="oh-num" :class="toneOf(row.unrealized_pnl)">{{ formatSignedMoney(row.unrealized_pnl) }}</td>
              </tr></tbody>
            </table></div>
          </details>

          <details v-if="costs.length" class="oh-more" data-testid="oh-costs"><summary>Costs by leg ({{ formatMoney(result.metrics.total_costs) }})</summary>
            <div class="oh-scroll"><table>
              <thead><tr><th>Leg</th><th>Contracts</th><th>Half spread</th><th>Slippage</th><th>Fees</th><th>Total</th></tr></thead>
              <tbody><tr v-for="row in costs" :key="row.role"><th scope="row">{{ row.label }}</th><td class="oh-num">{{ count(row.contracts) }}</td><td class="oh-num">{{ formatMoney(row.spread) }}</td><td class="oh-num">{{ formatMoney(row.slippage) }}</td><td class="oh-num">{{ formatMoney(row.fees) }}</td><td class="oh-num">{{ formatMoney(row.total) }}</td></tr></tbody>
            </table></div>
          </details>

          <details v-if="fills.rows.length" class="oh-more" data-testid="oh-fills"><summary>Quote behind every fill ({{ count(fillRows(result).length) }})</summary>
            <div class="oh-scroll"><table>
              <thead><tr><th>Filled</th><th>Why</th><th>Leg</th><th>Contract</th><th>Quantity</th><th>Bid × size</th><th>Ask × size</th><th>Quote time</th><th>Cost</th></tr></thead>
              <tbody><tr v-for="(row, index) in fills.rows" :key="index">
                <td>{{ secondsText(row.at) }}</td><td>{{ row.action }}</td><td>{{ row.role }}</td><th scope="row">{{ row.contract }}</th><td class="oh-num">{{ row.quantity }}</td><td class="oh-num">{{ row.bid }}</td><td class="oh-num">{{ row.ask }}</td><td>{{ secondsText(row.quote_at) }}</td><td class="oh-num">{{ formatMoney(row.cost) }}</td>
              </tr></tbody>
            </table></div>
            <p v-if="fills.more" class="oh-muted">{{ fills.more }}</p>
          </details>
          <p v-if="result.benchmark?.excess_cagr_pp != null" class="oh-muted">Yearly return {{ formatPct(result.benchmark.cagr_pct) }} against {{ formatPct(result.benchmark.spy_cagr_pct) }} for SPY with dividends.</p>
        </template>
      </section>
    </div>
  </details>
</template>

<style scoped>
/* `#app` lifts these above the dark theme's blanket rules in style.css. Colours come from the terminal tokens. */
.oh { min-width: 0; border: 1px solid var(--term-border); border-radius: var(--term-radius); font-size: 13px; line-height: 1.4; }
#app .oh, #app .oh details { background: var(--term-surface); color: var(--term-text); border-color: var(--term-border); }
.oh > summary { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 10px; padding: 10px 12px; cursor: pointer; }
.oh > summary::before { content: '▸'; color: var(--term-text-muted); }
.oh[open] > summary::before { content: '▾'; }
.oh > summary strong { font-size: 14px; }
#app .oh > summary span, #app .oh .oh-muted, #app .oh small, #app .oh dt { color: var(--term-text-muted); }
.oh summary { cursor: pointer; }
.oh-body > section { min-width: 0; padding: 12px; border-top: 1px solid var(--term-border); }
.oh h3 { display: inline; margin: 0; font-size: 13px; font-weight: 700; letter-spacing: 0; }
#app .oh summary h3 + .oh-muted { margin-left: 8px; }
.oh h4 { margin: 10px 0 4px; font-size: 12px; font-weight: 600; }
.oh p { margin: 6px 0; max-width: 90ch; }
.oh ul { margin: 6px 0; padding-left: 18px; }
.oh-muted { font-size: 12px; }
.oh-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 12px; }
#app .oh .oh-error { color: var(--term-neg); }
#app .oh .oh-warn { color: var(--term-warn); }
#app .oh .oh-done { color: var(--term-pos); }
#app .oh .gain { color: var(--term-pos); }
#app .oh .loss { color: var(--term-neg); }
.oh-num { font-family: var(--term-mono); font-variant-numeric: tabular-nums; }
#app .oh .oh-num[data-tone=good] { color: var(--term-pos); }
#app .oh .oh-num[data-tone=warn] { color: var(--term-warn); }
#app .oh .oh-num[data-tone=bad] { color: var(--term-neg); }
.oh-chip { display: inline-block; margin-right: 4px; padding: 1px 7px; border: 1px solid currentColor; border-radius: var(--term-radius); font-size: 12px; font-weight: 700; }
#app .oh .oh-chip[data-tone=good] { color: var(--term-pos); }
#app .oh .oh-chip[data-tone=warn] { color: var(--term-warn); }
#app .oh .oh-chip[data-tone=bad] { color: var(--term-neg); }
#app .oh .oh-chip[data-tone=info] { color: var(--term-accent); }
.oh-evidence { margin: 8px 0; padding: 6px 10px; border: 1px solid var(--term-border); border-left-width: 3px; }
#app .oh .oh-evidence[data-tone=good] { border-left-color: var(--term-pos); }
#app .oh .oh-evidence[data-tone=warn] { border-left-color: var(--term-warn); }
#app .oh .oh-evidence[data-tone=bad] { border-left-color: var(--term-neg); }
#app .oh .oh-evidence[data-tone=info] { border-left-color: var(--term-accent); }
.oh-stats { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(140px, 100%), 1fr)); gap: 8px 12px; margin: 8px 0; }
.oh-stats dt { margin: 0; font-size: 11px; text-transform: none; }
.oh-stats dd { font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums; }
.oh .oh-tickers { display: flex; flex-wrap: wrap; gap: 4px 14px; padding: 0; list-style: none; }
.oh-scroll { overflow-x: auto; }
.oh table { font-size: 12px; text-align: left; }
.oh :is(th, td) { padding: 4px 10px 4px 0; vertical-align: top; border-top: 1px solid var(--term-border); }
#app .oh :is(th, td) { background: transparent; color: var(--term-text); border-color: var(--term-border); }
.oh tbody th { font-weight: 600; }
.oh thead th { font-size: 11px; font-weight: 600; }
#app .oh thead th { color: var(--term-text-muted); }
.oh-wide { min-width: 180px; white-space: normal; }
.oh-flag { margin-left: 6px; }
.oh-pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(280px, 100%), 1fr)); gap: 0 24px; }
.oh-pair > div { min-width: 0; }
.oh-pair th { white-space: normal; }
.oh-pair td { text-align: right; padding-right: 0; }
.oh-more { margin: 6px 0; border: 0; }
.oh-more > summary { padding: 3px 0; font-size: 12px; font-weight: 600; }
.oh-form { display: grid; gap: 10px; margin-top: 8px; }
.oh-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(190px, 100%), 1fr)); gap: 8px 12px; align-items: end; margin: 4px 0; }
.oh-grid label { display: grid; gap: 3px; min-width: 0; font-size: 12px; font-weight: 600; }
.oh-span { grid-column: 1 / -1; }
.oh :is(input:not([type=checkbox]), select) { width: 100%; min-width: 0; height: 32px; padding: 4px 8px; font: inherit; font-weight: 400; border: 1px solid var(--term-border-strong); border-radius: var(--term-radius); }
#app .oh :is(input:not([type=checkbox]), select) { background: var(--term-surface); color: var(--term-text); border-color: var(--term-border-strong); }
.oh-inline { display: flex; align-items: center; gap: 8px; min-width: 0; font-size: 12px; font-weight: 600; }
.oh-check { display: flex; align-items: center; gap: 6px; margin: 4px 0; font-size: 12.5px; }
.oh button { padding: 5px 10px; font-size: 12px; border-radius: var(--term-radius); }
#app .oh button { background: var(--term-surface); color: var(--term-text); border-color: var(--term-border-strong); }
#app .oh button:hover:enabled { background: var(--term-hover); }
#app .oh button[aria-pressed=true] { background: var(--term-accent-soft); border-color: var(--term-accent); }
#app .oh button:disabled { opacity: .5; cursor: not-allowed; }
#app .oh .oh-primary { background: var(--term-accent); border-color: var(--term-accent); color: #fff; }
#app .oh .oh-primary:hover:enabled { background: var(--term-accent-hover); }
#app .oh .oh-danger { color: var(--term-neg); }
.oh-chips, .oh-tabs, .oh-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.oh .oh-list { display: grid; gap: 4px; padding: 0; list-style: none; }
.oh-list li { display: flex; align-items: center; gap: 8px; }
.oh-list li > :first-child { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.oh .oh-pick { display: grid; gap: 1px; text-align: left; font-weight: 400; }
.oh .oh-rows { max-height: 220px; overflow-y: auto; }
.oh code { font-family: var(--term-mono); font-size: 11.5px; overflow-wrap: anywhere; }
.oh :focus-visible { outline: 2px solid var(--term-accent); outline-offset: 1px; }
@media (max-width: 600px) {
  .oh-body > section { padding: 10px; }
  .oh-inline { width: 100%; }
  .oh :is(input:not([type=checkbox]), select), .oh button { min-height: 40px; }
}
</style>
