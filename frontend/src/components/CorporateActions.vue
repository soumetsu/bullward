<script setup>
// Distributions and splits behind a benchmark or Lab run (Prompt 101): what is covered for these stocks and dates, which
// source says so, what is missing, and the CSV import. Closed at first; its one line says whether anything is missing.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { requestJson } from '../api'
import { createRequestScope } from '../environment'
import {
  EVENT_LIMIT, answerRows, cleanSymbols, coverageRows, coverageUrls, eventRows, eventsUrl, gapNotes, massiveText,
  mergeCoverage, rangeText, splitProblems, statusOf,
} from '../corporateActions'
import CorporateActionImport from './CorporateActionImport.vue'
import CorporateActionTable from './CorporateActionTable.vue'

const props = defineProps({
  profile: { type: Object, required: true },
  symbols: { type: Array, default: () => [] },
  start: { type: String, default: '' },
  end: { type: String, default: '' },
  interval: { type: String, default: '1d' },      // the candles of the run: each interval is saved on its own share basis
})
const emit = defineEmits(['changed', 'session-lost'])      // changed: an import was stored or taken back
const VIEWS = [['gaps', 'Gaps'], ['sources', 'Sources'], ['records', 'Records'], ['import', 'Import']]
const GAPS = [['symbol', 'Stock', 'mono'], ['missing', 'Missing'], ['from', 'From', 'mono'], ['to', 'To', 'mono']]
const COVERED = [['symbol', 'Stock', 'mono'], ['kind', 'Kind'], ['dates', 'Dates', 'mono'], ['source', 'Source'], ['basis', 'Basis'], ['at', 'Verified']]
const ANSWERS = [['source', 'Source'], ['dataset', 'Data'], ['status', 'Result', 'wrap'], ['at', 'Asked'], ['published', 'File date']]
const RECORDS = [['date', 'Ex-date', 'mono'], ['kind', 'Kind'], ['amount', 'As paid', 'mono'], ['paid', 'Pay date', 'mono'], ['source', 'Source'],
  ['origin', 'Origin', 'wrap'], ['seen', 'First stored'], ['notes', 'Note', 'wrap']]

const open = ref(false), view = ref('gaps'), report = ref(null), error = ref(''), loading = ref(false)
const imports = ref(null)                  // this profile's own, kept while another choice is read
const picked = ref(''), history = ref(false), records = ref(null), recordsError = ref('')
const scope = createRequestScope(), recordScope = createRequestScope()
let timer = null

const names = computed(() => cleanSymbols(props.symbols))
const urls = computed(() => props.profile?.id ? coverageUrls(props.profile.id, names.value, props.start, props.end, props.interval) : [])
const status = computed(() => statusOf(report.value, names.value, error.value))
const problems = computed(() => splitProblems(report.value?.errors))
const notes = computed(() => gapNotes(problems.value.gaps, report.value?.end))
const covered = computed(() => coverageRows(report.value?.coverage))
const recordUrl = computed(() => open.value && view.value === 'records' && props.profile?.id && names.value.includes(picked.value)
  ? eventsUrl(props.profile.id, picked.value, history.value) : '')

function told(cause) {
  if (cause.status === 401) emit('session-lost')
  return cause.message
}

async function load() {
  clearTimeout(timer)
  scope.next()
  loading.value = false
  if (!urls.value.length) return
  loading.value = true
  if (await scope.run(signal => Promise.all(urls.value.map(url => requestJson(url, { signal }))),
    answers => {
      report.value = mergeCoverage(answers)
      imports.value = report.value.imports ?? []
      error.value = ''
    }, cause => { error.value = told(cause) })) loading.value = false
}

async function loadRecords() {
  recordScope.next()
  recordsError.value = ''
  if (!recordUrl.value) return
  await recordScope.run(signal => requestJson(recordUrl.value, { signal }), answer => { records.value = eventRows(answer.events) },
    cause => { recordsError.value = told(cause) })
}

// Another choice of stocks or dates: the old answer goes at once, and quick clicks make one request.
watch(() => urls.value.join(' '), (_, before) => {
  scope.next()
  clearTimeout(timer)
  report.value = null
  error.value = ''
  loading.value = false
  if (before === undefined) load()
  else timer = setTimeout(load, 300)
}, { immediate: true })
watch(names, list => { if (!list.includes(picked.value)) picked.value = list[0] ?? '' }, { immediate: true })
watch(recordUrl, () => { records.value = null; loadRecords() })

watch(() => props.profile?.id, () => { imports.value = null })

function refresh() {
  load()
  loadRecords()
}
function changed() {
  refresh()
  emit('changed')
}
onBeforeUnmount(() => { clearTimeout(timer); scope.dispose(); recordScope.dispose() })
</script>

<template>
  <details class="term-shell ca" data-testid="corporate-actions" @toggle="open = $event.target.open">
    <summary>
      <span class="ca-title">Distributions and splits</span>
      <span class="ca-status" :data-tone="status.tone" data-testid="ca-status">{{ status.text }}</span>
    </summary>
    <div class="ca-bar">
      <div class="ca-tabs" role="group" aria-label="Distributions and splits view">
        <button v-for="[id, label] in VIEWS" :key="id" type="button" class="mode-tab" :aria-pressed="view === id" @click="view = id">{{ label }}</button>
      </div>
      <span v-if="report" class="ca-dates">{{ rangeText(report.start, report.end) }}</span>
      <button type="button" class="term-row-btn" :disabled="loading || !names.length" @click="refresh">{{ loading ? 'Reading…' : 'Refresh' }}</button>
    </div>
    <div class="ca-body">
      <p v-if="error" class="term-alert-bar" role="alert">{{ error }}</p>

      <div v-if="view === 'gaps'" class="ca-part" data-testid="ca-gaps">
        <p v-if="!names.length" class="ca-muted">Choose at least one stock.</p>
        <p v-else-if="!report && !error" class="ca-muted" role="status">Checking coverage…</p>
        <template v-if="report">
          <p v-if="report.ready">Every trading day in this range has a verified record for each stock.</p>
          <p v-else>Total returns cannot be verified until these are resolved. Nothing is estimated.</p>
          <CorporateActionTable v-if="problems.gaps.length" label="Missing dates" :columns="GAPS" :rows="problems.gaps" />
          <p v-for="note in notes" :key="note" class="ca-muted">{{ note }}</p>
          <ul v-if="problems.other.length" class="ca-doubts" data-testid="ca-other"><li v-for="text in problems.other" :key="text">{{ text }}</li></ul>
          <template v-if="report.warnings.length">
            <h3>Notes</h3>
            <p class="ca-muted">Another source differs. The issuer's own list is used.</p>
            <ul class="ca-notes"><li v-for="text in report.warnings" :key="text">{{ text }}</li></ul>
          </template>
        </template>
      </div>

      <div v-else-if="view === 'sources'" class="ca-part" data-testid="ca-sources">
        <template v-if="report">
          <h3>Covered dates</h3>
          <CorporateActionTable v-if="covered.length" label="Covered dates by source" :columns="COVERED" :rows="covered" />
          <p v-else class="ca-muted">No source covers these stocks yet.</p>
          <h3>Latest answers</h3>
          <CorporateActionTable label="Latest answers by source" :columns="ANSWERS" :rows="answerRows(report.latest)" />
          <p class="ca-muted">{{ massiveText(report.massive) }}</p>
        </template>
        <p v-else-if="!error" class="ca-muted">{{ names.length ? 'Checking coverage…' : 'Choose at least one stock.' }}</p>
      </div>

      <div v-else-if="view === 'records'" class="ca-part" data-testid="ca-records">
        <div class="ca-pick">
          <label>Stock<select v-model="picked" :disabled="!names.length"><option v-for="name in names" :key="name" :value="name">{{ name }}</option></select></label>
          <label class="ca-tick"><input v-model="history" type="checkbox">Show corrected and withdrawn records</label>
        </div>
        <p v-if="recordsError" class="term-alert-bar" role="alert">{{ recordsError }}</p>
        <template v-if="records">
          <CorporateActionTable v-if="records.length" :label="'Records of ' + picked" :columns="RECORDS" :rows="records" />
          <p v-else class="ca-muted">No records for {{ picked }}. Look under Gaps to see whether that is verified.</p>
          <p class="ca-muted">All stored dates, not only the range above.<template v-if="records.length >= EVENT_LIMIT"> The newest {{ EVENT_LIMIT }} are shown.</template></p>
        </template>
        <p v-else-if="!recordsError" class="ca-muted">{{ picked ? 'Reading records…' : 'Choose at least one stock.' }}</p>
      </div>

      <CorporateActionImport v-show="view === 'import'" :key="profile.id" :profile="profile" :start="start" :end="end" :imports="imports"
        :columns="report?.csv_columns" @changed="changed" @session-lost="emit('session-lost')" />
    </div>
  </details>
</template>

<style scoped>
.ca { margin:0; min-width:0; }
summary { display:flex; flex-wrap:wrap; align-items:center; gap:6px 12px; min-height:36px; padding:6px 12px; cursor:pointer; background:var(--term-surface-alt); }
summary::before { content:'▸'; color:var(--term-text-muted); }
.ca[open] > summary::before { content:'▾'; }
.ca-title { font-weight:700; }
.ca-status { font-family:var(--term-mono); font-size:12px; }
#app .ca .ca-status[data-tone="ok"] { color:var(--term-pos); }
#app .ca .ca-status[data-tone="bad"] { color:var(--term-neg); }
#app .ca .ca-status[data-tone="idle"] { color:var(--term-text-muted); }
.ca-bar { display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; padding:8px 12px; border-block:1px solid var(--term-border); }
.ca-tabs { display:flex; flex-wrap:wrap; gap:4px; }
.ca-dates { font-family:var(--term-mono); font-size:12px; color:var(--term-text-muted); }
.ca-bar .term-row-btn { height:28px; margin-left:auto; padding:0 10px; }
.ca-body { padding:12px; }
.ca-part { display:grid; gap:10px; min-width:0; }
.ca-body p { margin:0; }
.ca-body > .term-alert-bar { margin-bottom:10px; }
.ca-muted { color:var(--term-text-muted); font-size:12px; }
h3 { margin:4px 0 0; font-size:13px; }
.ca-doubts, .ca-notes { display:grid; gap:4px; max-height:220px; margin:0; padding:8px 10px 8px 26px; overflow:auto; font-size:12px; overflow-wrap:anywhere; }
.ca-doubts { border-left:3px solid var(--term-neg); background:var(--term-sell-soft); }
.ca-notes { border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); }
.ca-pick { display:flex; flex-wrap:wrap; align-items:end; gap:8px 16px; }
.ca-pick label { display:grid; gap:4px; font-size:12px; font-weight:600; }
.ca-pick select { height:30px; min-width:110px; padding:0 8px; font-size:12.5px; }
.ca-pick .ca-tick { display:flex; align-items:center; gap:8px; min-height:30px; }
.ca-tick input { width:16px; height:16px; margin:0; }
@media (max-width: 640px) {
  #app .ca .ca-bar button { height:40px; }
  .ca-tabs { flex:1 0 100%; }
  .ca-tabs button { flex:1; padding:0 6px; }
  .ca-pick select { height:40px; font-size:16px; }
}
</style>
