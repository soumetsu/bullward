<script setup>
// Preview and apply a holdings or watchlist CSV through an `…/import` route pair (backend/imports.py contract). The
// preview changes nothing; the server checks again on apply that nothing moved in between.
import { computed, onBeforeUnmount, ref } from 'vue'
import { postJson } from '../api'
import { createRequestScope } from '../environment'
import { GROUPS, afterApplyFailure, afterFailure, appliedText, canApply, diffTable, importCopy, importModes, totalsText } from '../csvImport'

const props = defineProps({ base: { type: String, required: true }, name: { type: String, required: true },
  kind: { type: String, default: 'holdings' } })
const emit = defineEmits(['applied', 'session-lost', 'busy'])
const modes = importModes(props.kind)
const mode = ref('update'), data = ref(''), preview = ref(null), confirm = ref(''), error = ref(''), busy = ref(''), picker = ref(0), done = ref('')
const scope = createRequestScope()
const copy = computed(() => importCopy(props.kind, props.name))
const table = computed(() => preview.value && diffTable(props.kind, preview.value.rows))
const ready = computed(() => canApply(preview.value, mode.value, confirm.value, props.name))

function failed(cause, apply = false) {
  const { sessionLost, dropPreview, lost, message } = apply ? afterApplyFailure(cause) : afterFailure(cause)
  if (sessionLost) return emit('session-lost')
  if (dropPreview) preview.value = null
  error.value = message
  if (lost) emit('applied', {})          // the page reads its own list again: that shows what became of it
}
function work(kind) {
  busy.value = kind
  error.value = ''
  emit('busy', kind === 'apply')
}
async function read() {
  scope.next()
  preview.value = null
  confirm.value = ''
  done.value = ''
  if (!data.value) return
  work('preview')
  if (await scope.run(signal => postJson(props.base + '/preview', { mode: mode.value, data: data.value }, signal),
    result => { preview.value = result }, cause => failed(cause))) busy.value = ''
}
async function choose(event) {
  const file = event.target.files[0]
  data.value = ''
  read()
  error.value = ''
  busy.value = ''
  if (!file) return
  if (file.size > 2_000_000) { error.value = 'Choose a CSV under 2 MB.'; return }
  await scope.run(() => file.text(), text => { data.value = text }, cause => failed(cause))
  read()
}
function setMode(id) {
  mode.value = id
  read()
}
async function apply() {
  if (busy.value || !ready.value) return
  work('apply')
  await scope.run(() => postJson(props.base + '/apply', { preview_id: preview.value.preview_id, confirm: mode.value === 'replace' ? confirm.value : null }),
    result => {
      data.value = ''
      preview.value = null
      confirm.value = ''
      picker.value += 1
      done.value = appliedText(props.kind, result.totals)
      emit('applied', result)
    }, cause => failed(cause, true))
  busy.value = ''
  emit('busy', false)
}
onBeforeUnmount(scope.dispose)
</script>

<template>
  <div class="csv-import" :class="{ 'csv-compact': kind !== 'holdings' }" data-testid="csv-import">
    <p>{{ copy.intro }}</p>
    <div class="csv-modes" role="group" aria-label="Import mode">
      <button v-for="item in modes" :key="item.id" type="button" :aria-pressed="mode === item.id" :disabled="busy === 'apply'" :title="item.help" @click="setMode(item.id)">{{ item.label }}</button>
      <small>{{ modes.find(item => item.id === mode).help }}</small>
    </div>
    <label class="csv-file">{{ copy.file }}<input :key="picker" type="file" accept=".csv,text/csv" :disabled="busy === 'apply'" @change="choose"></label>
    <small v-if="copy.hint">{{ copy.hint }}</small>
    <p v-if="busy === 'preview'" role="status">Reading the file…</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <button v-if="error && data && !preview && !busy" type="button" class="csv-again" @click="read">Preview the file again</button>
    <p v-if="done" role="status">{{ done }}</p>
    <template v-if="preview">
      <p class="csv-counts"><span v-for="[key, label] in GROUPS" :key="key"><strong>{{ preview.totals[key] }}</strong> {{ label.toLowerCase() }}</span></p>
      <p v-if="preview.can_apply && totalsText(kind, preview.totals)" class="csv-totals">{{ totalsText(kind, preview.totals) }}</p>
      <p v-for="warning in preview.warnings" :key="warning" class="csv-warning">{{ warning }}</p>
      <p v-for="blocker in preview.blockers" :key="blocker" role="alert">{{ blocker }}</p>
      <div class="table-scroll csv-rows"><table class="live-table">
        <thead><tr><th v-for="column in table.columns" :key="column" scope="col" :class="{ 'csv-note': column === 'Note' }">{{ column }}</th></tr></thead>
        <tbody><template v-for="(row, index) in table.rows" :key="index">
          <tr :data-group="row.key"><template v-for="(cell, at) in row.cells" :key="at">
            <th v-if="!at" scope="row">{{ cell }}<small v-if="row.label">{{ row.label }}</small></th>
            <td v-else :class="{ 'csv-note': table.columns[at] === 'Note' }">{{ cell }}</td></template></tr>
          <tr v-if="row.note" class="csv-note-row"><td :colspan="row.cells.length" class="csv-note">{{ row.note }}</td></tr>
        </template></tbody>
      </table></div>
      <label v-if="mode === 'replace' && preview.can_apply">{{ copy.confirm }}<input v-model="confirm" autocomplete="off" :disabled="busy === 'apply'"></label>
      <button type="button" class="primary-action" :disabled="!!busy || !ready" @click="apply">{{ busy === 'apply' ? 'Applying…' : 'Apply import' }}</button>
    </template>
  </div>
</template>

<style>
.csv-import { display:grid; gap:10px; font-size:13px; }
.csv-import p { margin:0; }
.csv-modes { display:flex; flex-wrap:wrap; align-items:center; gap:6px; }
#app .csv-modes button { padding:5px 10px; border-radius:var(--term-radius); font-size:12.5px; }
.csv-modes button[aria-pressed="true"] { border-color:var(--term-accent); background:var(--term-accent-soft); }
.csv-import label { display:grid; gap:4px; justify-items:start; font-weight:600; }
.csv-import .primary-action, .csv-import .csv-again { justify-self:start; }
.csv-counts { display:flex; flex-wrap:wrap; gap:4px 16px; }
.csv-counts strong { font-family:var(--term-mono); }
.csv-warning { padding:6px 10px; border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); }
.csv-rows { max-height:320px; overflow:auto; border:1px solid var(--term-border); }
#app .csv-rows .csv-note { white-space:normal; min-width:160px; text-align:left; }
.csv-compact [role="alert"] { color:var(--term-neg); font-weight:600; }
#app .csv-compact .live-table { min-width:0; }
#app .csv-compact .live-table :is(th, td) { min-width:0; padding:5px 6px; font-size:12px; white-space:normal; vertical-align:top; }
.csv-compact th small { display:block; font-weight:400; }
#app .csv-compact .csv-note-row td { padding-top:0; border-top:0; color:var(--term-text-muted); }
#app .csv-compact tr:has(+ .csv-note-row) :is(th, td) { border-bottom:0; }
</style>
