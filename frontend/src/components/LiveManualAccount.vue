<script setup>
// One manually tracked account: what the owner typed or imported, priced by the server from stored prices.
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { patchJson, postJson, putJson, requestJson } from '../api'
import { contractLabel } from '../contractLabel'
import { createRequestScope } from '../environment'
import {
  accountTypeText, amountError, archiveNeedsName, asOfText, liveAccountPath, moneyText, occSymbol, priceText, quantityText, sourceLabel, totalText,
} from '../liveAccounts'
import CsvImport from './CsvImport.vue'
import ExplainButton from './ExplainButton.vue'
import LiveHistory from './LiveHistory.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ account: { type: Object, required: true }, tick: { type: Number, default: 0 } })
const emit = defineEmits(['updated', 'loaded', 'session-lost', 'busy'])
const SECTION = 'LIVE accounts'
const path = (...parts) => liveAccountPath(props.account.id, ...parts)
const scope = createRequestScope()
const detail = ref(null), history = ref(null), historyError = ref('')
const error = ref(''), busy = ref(false), importing = ref(false), open = ref('')     // open: rename, cash, archive, add, edit:X or remove:X
const form = reactive({ name: '', confirm: '', cash: '', kind: 'stock', symbol: '', underlying: '', expiry: '', type: 'C', strike: '', quantity: '', cost: '' })
const active = computed(() => props.account.status === 'active')
const total = computed(() => totalText(detail.value?.total))
const locked = computed(() => busy.value || importing.value)
watch(locked, value => emit('busy', value))

function failed(cause) {
  if (cause.status === 401) emit('session-lost')
  else error.value = cause.message
}
function show(result) {
  detail.value = result
  emit('loaded', result)
}
async function loadHistory() {
  historyError.value = ''
  await scope.run(signal => requestJson(path('valuations'), { signal }), result => { history.value = result.valuations },
    cause => { if (cause.status === 401) emit('session-lost'); else historyError.value = cause.message })
}
async function load({ keepError = false } = {}) {
  scope.next()
  if (!keepError) error.value = ''
  if (await scope.run(signal => requestJson(path('holdings'), { signal }), show, failed)) loadHistory()
}
/**
 * A write starts a new generation, so a read that began before it cannot put the old state back on screen. That also drops
 * reads that were needed, so afterwards the account (`reread`, or never read) or its history is read again.
 */
async function write(send, done, { reread = false } = {}) {
  if (locked.value) return
  busy.value = true
  error.value = ''
  scope.next()
  let saved = false
  const applied = await scope.run(send, result => { saved = true; open.value = ''; done(result) }, failed)
  busy.value = false
  if (!applied) return        // the page moved on, so nothing more is read for it
  if (detail.value && !(saved && reread)) loadHistory()
  else load({ keepError: !saved })
}

function start(what, holding = null) {
  error.value = ''
  open.value = open.value === what ? '' : what
  Object.assign(form, { name: props.account.name, confirm: '', cash: props.account.cash ?? '', kind: 'stock', symbol: '', underlying: '', expiry: '',
    type: 'C', strike: '', quantity: holding ? holding.quantity : '', cost: holding?.cost_basis ?? '' })
}
const editing = computed(() => open.value.startsWith('edit:') ? open.value.slice(5) : '')
const removing = computed(() => open.value.startsWith('remove:') ? open.value.slice(7) : '')

const rename = () => write(() => patchJson(path(), { name: form.name.trim() }), result => emit('updated', result))
function saveCash() {
  const problem = amountError(form.cash, { decimals: 2 })
  if (problem) { error.value = problem; return }
  write(() => putJson(path('cash'), { amount: String(form.cash).trim() }), result => emit('updated', result), { reread: true })
}
const nameNeeded = computed(() => archiveNeedsName(props.account, detail.value?.holdings) && form.confirm !== props.account.name)
const archive = () => !nameNeeded.value && write(() => postJson(path('archive'), {}), result => emit('updated', result))

function amounts() {
  const problem = amountError(form.quantity, { decimals: 8, positive: true }) || amountError(form.cost, { decimals: 8, optional: true })
  if (problem) { error.value = problem; return null }
  return { quantity: String(form.quantity).trim(), cost_basis: String(form.cost ?? '').trim() || null }
}
function add() {
  const instrument = form.kind === 'stock' ? form.symbol.trim().toUpperCase() : occSymbol(form)
  if (!instrument) { error.value = form.kind === 'stock' ? 'Enter a stock ticker.' : 'Enter the stock, expiration and strike of the contract.'; return }
  const body = amounts()
  if (body) write(() => postJson(path('holdings'), { instrument, ...body }), show)
}
function edit() {
  const body = amounts()
  if (body) write(() => putJson(path('holdings', editing.value), body), show)
}
const remove = () => write(() => requestJson(path('holdings', removing.value), { method: 'DELETE' }), show)

onMounted(load)
watch(() => props.tick, () => load())
onBeforeUnmount(() => { scope.dispose(); emit('busy', false) })
</script>

<template>
  <section class="term-shell" aria-labelledby="live-manual-title" data-testid="live-manual-account">
    <header class="term-header">
      <h2 id="live-manual-title">{{ account.name }}</h2>
      <div class="term-header-meta">
        <span class="live-chip">{{ active ? 'Manual · not connected' : 'Archived' }}</span>
        <span class="live-chip">{{ accountTypeText(account) }}</span>
        <template v-if="active">
          <button type="button" class="quiet" :disabled="locked" @click="start('rename')">Rename</button>
          <button type="button" class="quiet" :disabled="locked" @click="start('archive')">Archive account</button>
        </template>
      </div>
    </header>
    <p v-if="error" class="live-message" role="alert">{{ error }}</p>
    <form v-if="open === 'rename'" class="live-form" @submit.prevent="rename">
      <label>New name<input v-model="form.name" maxlength="48" required :disabled="busy"></label>
      <button class="primary-action" :disabled="busy || !form.name.trim()">Save name</button><button type="button" @click="open = ''">Cancel</button>
    </form>
    <div v-if="open === 'archive'" class="live-form" role="group" aria-label="Confirm archive">
      <p>Archive “{{ account.name }}”? You can still view it, but it can no longer be changed and cannot be restored.</p>
      <label v-if="archiveNeedsName(account, detail?.holdings)">Type “{{ account.name }}” to archive it<input v-model="form.confirm" autocomplete="off" :disabled="busy"></label>
      <button type="button" class="primary-action" :disabled="busy || nameNeeded" @click="archive">Archive now</button><button type="button" @click="open = ''">Keep account</button>
    </div>
    <p v-if="!detail && !error" class="live-empty" role="status">Loading…</p>
    <template v-if="detail">
      <dl class="live-figures">
        <div><dt>Total <ExplainButton v-if="total.partial" term="partial total" :section="SECTION" /></dt>
          <dd data-testid="live-total">{{ total.text }} <span v-if="total.partial" class="live-chip" data-tone="warn" title="Not every holding has a stored price">Partial</span></dd></div>
        <div><dt>Cash</dt><dd>{{ moneyText(account.cash, 'Not set') }}</dd>
          <small v-if="account.cash_at">Set {{ asOfText(account.cash_at) }}</small>
          <button v-if="active" type="button" class="quiet" :disabled="locked" @click="start('cash')">Set cash</button></div>
        <div><dt>Positions</dt><dd>{{ moneyText(detail.total?.positions_value, 'Unavailable') }} <span v-if="total.partial" class="live-chip" data-tone="warn" title="Not every holding has a stored price">Partial</span></dd></div>
      </dl>
      <p class="live-as-of">{{ detail.total ? 'As of ' + asOfText(detail.total.as_of) + (detail.holdings.some(item => item.source === 'mark') ? ' (the oldest price used)' : ' (your last entry)') : 'Nothing is valued yet.' }}</p>
      <form v-if="open === 'cash'" class="live-form" @submit.prevent="saveCash">
        <label>Cash balance (USD)<input v-model="form.cash" inputmode="decimal" autocomplete="off" :disabled="busy"></label>
        <button class="primary-action" :disabled="busy">Save cash</button><button type="button" @click="open = ''">Cancel</button>
      </form>

      <div class="live-sub"><h3>Holdings <ExplainButton term="price source" :section="SECTION" /></h3>
        <button v-if="active" type="button" class="quiet" :disabled="locked" :aria-expanded="open === 'add'" @click="start('add')">Add a holding</button></div>
      <form v-if="open === 'add'" class="live-form" @submit.prevent="add">
        <div class="csv-modes" role="group" aria-label="Holding type">
          <button type="button" :aria-pressed="form.kind === 'stock'" @click="form.kind = 'stock'">Stock</button>
          <button type="button" :aria-pressed="form.kind === 'option'" @click="form.kind = 'option'">Option contract</button>
        </div>
        <label v-if="form.kind === 'stock'">Ticker symbol<input v-model="form.symbol" maxlength="16" autocomplete="off" :disabled="busy"></label>
        <template v-else>
          <label>Stock<input v-model="form.underlying" maxlength="6" autocomplete="off" :disabled="busy"></label>
          <label>Expiration<input v-model="form.expiry" type="date" :disabled="busy"></label>
          <label>Type<select v-model="form.type" :disabled="busy"><option value="C">Call</option><option value="P">Put</option></select></label>
          <label>Strike<input v-model="form.strike" inputmode="decimal" autocomplete="off" :disabled="busy"></label>
        </template>
        <label>{{ form.kind === 'stock' ? 'Shares' : 'Contracts' }}<input v-model="form.quantity" inputmode="decimal" autocomplete="off" :disabled="busy"></label>
        <label>Total cost (USD, optional)<input v-model="form.cost" inputmode="decimal" autocomplete="off" :disabled="busy"></label>
        <button class="primary-action" :disabled="busy">Add holding</button><button type="button" @click="open = ''">Cancel</button>
      </form>
      <p v-if="!detail.holdings.length" class="live-empty">No holdings yet.</p>
      <div v-else class="table-scroll"><table class="live-table" data-testid="live-holdings">
        <thead><tr><th scope="col">Holding</th><th scope="col">Quantity</th><th scope="col">Total cost</th><th scope="col">Price</th><th scope="col">Value</th><th scope="col">Price source</th><th scope="col">Price time</th><th v-if="active" scope="col"><span class="sr-only">Actions</span></th></tr></thead>
        <tbody>
          <template v-for="item in detail.holdings" :key="item.instrument">
            <tr :data-instrument="item.instrument"><th scope="row" :title="item.instrument">{{ contractLabel(item.instrument) }}</th>
              <td>{{ quantityText(item.quantity) }}</td><td>{{ moneyText(item.cost_basis) }}</td><td>{{ priceText(item.price) }}</td><td>{{ moneyText(item.value) }}</td>
              <td><span class="live-chip" :data-tone="item.source === 'mark' ? '' : 'warn'">{{ sourceLabel(item.source) }}</span></td><td>{{ item.price_at ? asOfText(item.price_at) : '—' }}</td>
              <td v-if="active" class="live-row-actions"><button type="button" class="quiet" :disabled="locked" :aria-label="'Edit ' + item.instrument" @click="start('edit:' + item.instrument, item)">Edit</button>
                <button type="button" class="quiet" :disabled="locked" :aria-label="'Delete ' + item.instrument" @click="start('remove:' + item.instrument)">Delete</button></td></tr>
            <tr v-if="editing === item.instrument || removing === item.instrument"><td colspan="8" class="live-row-form">
              <form v-if="editing" class="live-form" @submit.prevent="edit">
                <label>New quantity<input v-model="form.quantity" inputmode="decimal" autocomplete="off" :disabled="busy"></label>
                <label>New total cost (USD)<input v-model="form.cost" inputmode="decimal" autocomplete="off" :disabled="busy"></label>
                <button class="primary-action" :disabled="busy">Save holding</button><button type="button" @click="open = ''">Cancel</button>
              </form>
              <div v-else class="live-form" role="group" aria-label="Confirm delete"><p>Delete {{ contractLabel(item.instrument) }} from this account?</p>
                <button type="button" class="primary-action" :disabled="busy" @click="remove">Delete holding</button><button type="button" @click="open = ''">Keep holding</button></div>
            </td></tr>
          </template>
        </tbody>
      </table></div>
      <ShowMore v-if="active" class="live-more" storage-key="live-import" label="Import holdings from a CSV">
        <CsvImport :base="path('import')" :name="account.name" @applied="load" @busy="importing = $event" @session-lost="$emit('session-lost')" />
      </ShowMore>
    </template>
  </section>
  <LiveHistory :rows="history" :error="historyError" />
</template>
