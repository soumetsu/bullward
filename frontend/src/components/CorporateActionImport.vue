<script setup>
// The CSV import of distributions and splits: check (nothing is stored), import, and take back one's own imports.
// The server reads the file and decides. What was checked is sent again unchanged, so a later edit needs a new check.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { createRequestScope } from '../environment'
import {
  MAX_FILE_BYTES, claimDates, claimText, conflictText, draftProblem, emptyDraft, firstLines, importBody, importCounts,
  importRows, importUrl, importedText, problemList, unclear, withdrawUrl,
} from '../corporateActions'

const props = defineProps({
  profile: { type: Object, required: true },
  start: { type: String, default: '' },
  end: { type: String, default: '' },
  imports: { type: Array, default: null },          // null: not read yet
  columns: { type: Array, default: () => [] },
})
const emit = defineEmits(['changed', 'session-lost'])
const draft = reactive(emptyDraft())
const checked = ref(null), problems = ref([]), done = ref(''), busy = ref(''), picker = ref(0), asking = ref(''), withdrawError = ref('')
const scope = createRequestScope()          // reads and checks: a changed form drops their answer
const writes = createRequestScope()         // a write that was sent is never cut off
const missing = computed(() => draftProblem(draft))
const sample = computed(() => draft.csv ? firstLines(draft.csv) : null)
const own = computed(() => importRows(props.imports))

function dropCheck() {
  scope.next()
  checked.value = null
  if (busy.value === 'check') busy.value = ''
}
watch(draft, () => { dropCheck(); problems.value = [] }, { deep: true, flush: 'sync' })
watch(() => draft.complete, on => {
  if (on && !draft.start && !draft.end) Object.assign(draft, claimDates(props.start, props.end))
})

async function choose(event) {
  const file = event.target.files[0]
  draft.csv = ''
  dropCheck()
  problems.value = []
  done.value = ''
  if (!file) return
  if (file.size > MAX_FILE_BYTES) { problems.value = ['Choose a CSV file under 1 MB.']; return }
  await scope.run(() => file.text(), text => {
    if (text.trim()) draft.csv = text
    else problems.value = ['The file is empty.']
  }, () => { problems.value = ['The file could not be read. Choose it again.'] })
}

function refused(cause) {
  if (cause.status === 401) emit('session-lost')
  return problemList(cause)
}

async function check() {
  if (busy.value || missing.value) return
  dropCheck()
  problems.value = []
  done.value = ''
  busy.value = 'check'
  const body = importBody(props.profile.id, draft)
  if (await scope.run(signal => postJson(importUrl, body, signal), result => { checked.value = { body, result } },
    cause => { problems.value = refused(cause) })) busy.value = ''
}

async function store() {
  if (busy.value || !checked.value) return
  busy.value = 'import'
  problems.value = []
  const body = { ...checked.value.body, dry_run: false }
  await writes.run(() => postJson(importUrl, body), result => {
    Object.assign(draft, emptyDraft())
    picker.value += 1
    done.value = importedText(result)
    emit('changed')
  }, cause => {
    checked.value = null
    problems.value = unclear(cause)
      ? ['No clear answer arrived, so the file may have been imported. Look at your imports below before you try again.'] : refused(cause)
    if (unclear(cause)) emit('changed')
  })
  busy.value = ''
}

async function withdraw(id) {
  if (busy.value) return
  busy.value = 'withdraw'
  withdrawError.value = ''
  done.value = ''
  await writes.run(() => requestJson(withdrawUrl(props.profile.id, id), { method: 'DELETE' }), result => {
    done.value = `Import withdrawn: ${result.withdrawn} ${result.withdrawn === 1 ? 'record' : 'records'} taken back.`
    checked.value = null
    emit('changed')
  }, cause => {
    withdrawError.value = unclear(cause) ? 'No clear answer arrived, so the import may have been withdrawn. The list below was read again.' : refused(cause)[0]
    if (unclear(cause) || cause.status === 404) emit('changed')
  })
  asking.value = ''
  busy.value = ''
}
onBeforeUnmount(() => { scope.dispose(); writes.dispose() })
</script>

<template>
  <div class="ca-import" data-testid="ca-import">
    <p>Add history that no source has. Only this profile uses and sees what it imports.</p>
    <form @submit.prevent="check">
      <fieldset :disabled="busy === 'import' || busy === 'withdraw'">
        <label>CSV file<input :key="picker" type="file" accept=".csv,text/csv" data-testid="ca-file" @change="choose"></label>
        <label>Where the figures come from<input v-model="draft.origin" type="text" maxlength="300" autocomplete="off" placeholder="Example: fund company distribution history"></label>
        <small v-if="columns.length" class="ca-columns">Columns: <code>{{ columns.join(', ') }}</code>. Dates are YYYY-MM-DD. Amounts are US dollars per share as paid, not adjusted for later splits.</small>
        <template v-if="sample">
          <pre data-testid="ca-sample" tabindex="0" aria-label="First lines of the file">{{ sample.lines.join('\n') }}</pre>
          <small v-if="sample.more">and {{ sample.more }} more lines</small>
        </template>
        <label class="ca-tick"><input v-model="draft.complete" type="checkbox" data-testid="ca-complete">The file is the complete history for certain dates</label>
        <div v-if="draft.complete" class="ca-claim">
          <p>These dates then count as verified. A payment or split that is missing from the file is treated as if it never happened.</p>
          <label class="ca-tick"><input v-model="draft.distribution" type="checkbox">Distributions</label>
          <label class="ca-tick"><input v-model="draft.split" type="checkbox" data-testid="ca-splits">Splits</label>
          <label>First complete date<input v-model="draft.start" type="date"></label>
          <label>Last complete date<input v-model="draft.end" type="date"></label>
          <small v-if="draft.split" class="ca-wide">Splits are needed up to yesterday, because a later split changes the older prices.</small>
          <label class="ca-wide">Stocks that had none (not in the file)<input v-model="draft.symbols" type="text" maxlength="4000" autocomplete="off" placeholder="Example: BRK.B, AMZN"></label>
        </div>
      </fieldset>
      <div class="ca-row">
        <button type="submit" class="term-row-btn" :disabled="!!busy || !!missing">{{ busy === 'check' ? 'Checking…' : 'Check file' }}</button>
        <small v-if="missing && draft.csv">{{ missing }}</small>
        <small v-else>The check stores nothing.</small>
      </div>
    </form>

    <div v-if="problems.length" class="ca-problems" role="alert" data-testid="ca-problems">
      <p v-for="(problem, index) in problems" :key="index">{{ problem }}</p>
    </div>
    <p v-if="done" class="term-status-bar" role="status">{{ done }}</p>

    <div v-if="checked" class="term-confirm-box" data-testid="ca-preview">
      <p class="ca-counts"><span><strong>{{ checked.result.rows }}</strong> {{ checked.result.rows === 1 ? 'row' : 'rows' }}</span>
        <span v-for="item in importCounts(checked.result)" :key="item.key"><strong>{{ item.value }}</strong> {{ item.label }}</span></p>
      <p>Stocks: <span class="ca-mono">{{ checked.result.symbols.join(', ') }}</span></p>
      <p v-if="claimText(checked.body, checked.result)" class="ca-warning">{{ claimText(checked.body, checked.result) }}</p>
      <div v-if="checked.result.conflicts.length" class="ca-warning ca-conflicts">
        <p v-for="(row, index) in checked.result.conflicts" :key="index">{{ conflictText(row) }}</p>
        <p>Both stay stored. The difference shows up under Gaps or as a note.</p>
      </div>
      <div class="term-confirm-actions">
        <button type="button" class="primary-action" :disabled="!!busy" @click="store">{{ busy === 'import' ? 'Importing…' : 'Import file' }}</button>
        <button type="button" class="term-confirm-cancel" :disabled="!!busy" @click="dropCheck">Cancel</button>
      </div>
    </div>

    <h3>Your imports</h3>
    <p v-if="withdrawError" class="ca-problems" role="alert">{{ withdrawError }}</p>
    <p v-if="!own.length" class="ca-muted">{{ imports ? 'No imports yet.' : 'Your imports show here once the coverage of a stock has been read.' }}</p>
    <ul v-else data-testid="ca-imports">
      <li v-for="row in own" :key="row.id">
        <div class="ca-row"><span class="ca-origin"><strong>{{ row.origin }}</strong><small>{{ row.at }} · {{ row.text }}</small></span>
          <button v-if="row.active && asking !== row.id" type="button" class="term-row-btn term-row-btn-danger" :aria-label="'Withdraw ' + row.origin" :disabled="!!busy" @click="asking = row.id">Withdraw</button></div>
        <div v-if="row.active && asking === row.id" class="term-confirm-box close">
          <p>Take back this import? Its records go, and so do your complete dates that rely on them.<template v-if="row.corrected"> Older figures that it corrected do not come back.</template></p>
          <div class="term-confirm-actions">
            <button type="button" class="term-row-btn-danger" data-testid="ca-withdraw-confirm" :disabled="!!busy" @click="withdraw(row.id)">{{ busy === 'withdraw' ? 'Withdrawing…' : 'Withdraw import' }}</button>
            <button type="button" class="term-confirm-cancel" :disabled="!!busy" @click="asking = ''">Keep it</button>
          </div>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.ca-import, form, fieldset { display:grid; gap:10px; min-width:0; }
fieldset { margin:0; padding:0; border:0; }
p { margin:0; }
label { display:grid; gap:4px; justify-items:start; font-size:12px; font-weight:600; }
input:is([type="text"], [type="date"], [type="file"]) { width:100%; max-width:420px; min-width:0; height:32px; padding:4px 8px; border:1px solid var(--term-border); border-radius:var(--term-radius); font-size:12.5px; }
.ca-tick { display:flex; align-items:center; gap:8px; }
.ca-tick input { width:16px; height:16px; margin:0; }
.ca-claim { display:grid; grid-template-columns:repeat(2, minmax(0, 210px)); gap:10px; padding:10px; border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); }
.ca-claim p, .ca-wide { grid-column:1 / -1; }
.ca-row { display:flex; flex-wrap:wrap; align-items:center; gap:6px 10px; }
#app .ca-row button, #app .term-confirm-actions button { height:30px; padding:0 12px; font-size:12px; }
#app .term-confirm-actions .term-row-btn-danger { border:1px solid var(--term-neg); }
.ca-columns { overflow-wrap:anywhere; }
small, .ca-muted { color:var(--term-text-muted); font-size:12px; }
pre { max-width:100%; margin:0; padding:8px; overflow:auto; border:1px solid var(--term-border); border-radius:var(--term-radius); background:var(--term-surface-alt); font:12px/1.45 var(--term-mono); }
.ca-problems { display:grid; gap:4px; max-height:220px; overflow:auto; padding:8px 10px; border:1px solid var(--term-neg); border-radius:var(--term-radius); background:var(--term-sell-soft); overflow-wrap:anywhere; }
#app .ca-import .ca-problems, #app .ca-import .ca-problems p { color:var(--term-neg); }
.ca-counts { display:flex; flex-wrap:wrap; gap:4px 16px; }
.ca-counts strong, .ca-mono { font-family:var(--term-mono); overflow-wrap:anywhere; }
.ca-warning { padding:6px 10px; border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); overflow-wrap:anywhere; }
.ca-conflicts { display:grid; gap:4px; max-height:180px; overflow:auto; }
h3 { margin:6px 0 0; font-size:13px; }
ul { display:grid; gap:0; margin:0; padding:0; list-style:none; border-bottom:1px solid var(--term-border); }
li { display:grid; gap:8px; padding:8px 0; border-top:1px solid var(--term-border); }
li .ca-row { flex-wrap:nowrap; justify-content:space-between; }
.ca-origin { display:grid; gap:2px; min-width:0; overflow-wrap:anywhere; }
@media (max-width: 640px) {
  input:is([type="text"], [type="date"], [type="file"]) { height:40px; max-width:none; font-size:16px; }
  .ca-claim { grid-template-columns:minmax(0, 1fr); }
  #app .ca-row button, #app .term-confirm-actions button { height:40px; }
}
</style>
