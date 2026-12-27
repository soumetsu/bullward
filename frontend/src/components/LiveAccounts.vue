<script setup>
// The LIVE accounts page: real accounts of the signed-in profile. Connected ones come from the broker, manual ones are typed in.
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { postJson, requestJson } from '../api'
import { createRequestScope, liveAccountKey } from '../environment'
import { liveStatus, readLiveStatus } from '../liveStatus'
import {
  ACCOUNT_TYPES, LIVE_ACCOUNTS_URL, LIVE_BROKERS_URL, PROVIDER_NAMES, accountState, accountTypeText, amountError, asOfText, brokerAccountPath,
  connectionState, isConnected, liveAccountPath, loginProblem, pickAccount, totalText,
} from '../liveAccounts'
import ComparePanel from './ComparePanel.vue'
import LiveBrokerAccount from './LiveBrokerAccount.vue'
import LiveConnect from './LiveConnect.vue'
import LiveExecution from './LiveExecution.vue'
import LiveManualAccount from './LiveManualAccount.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ profile: { type: Object, required: true }, session: String })
const emit = defineEmits(['session-lost', 'order-busy'])
const scope = createRequestScope()
const storageKey = liveAccountKey(props.profile.id)
const accounts = ref(null), providers = ref([]), states = ref(null)
const totals = reactive({}), ticks = reactive({}), kept = {}       // by account id
const changes = ref(0)                 // of what the accounts hold, as far as this page made or asked for them
const selectedId = ref(null), error = ref(''), refreshing = ref(''), locked = ref(false), creating = ref(false), saving = ref(false)
const sending = ref(false)             // an order waits for its answer: nothing may take its ticket off the screen
const execution = computed(() => liveStatus.view)     // the order locks and each account's status
const blocked = computed(() => locked.value || sending.value || saving.value || !!refreshing.value)      // one change at a time
const draft = reactive({ name: '', type: 'unknown', cash: '' })

const active = computed(() => (accounts.value ?? []).filter(item => item.status === 'active'))
const archived = computed(() => (accounts.value ?? []).filter(item => item.status !== 'active'))
const selected = computed(() => accounts.value?.find(item => item.id === selectedId.value) ?? null)
const connection = account => {
  const own = accountState(account, states.value)
  return own && { ...own, ...connectionState(own.state, { message: own.message }) }
}
const cards = computed(() => active.value.map(account => {
  const known = totals[account.id]
  return { account, connection: connection(account), total: known === undefined ? null : totalText(known), as_of: known?.as_of ?? null }
}))

function failed(cause) {
  if (cause.status === 401) emit('session-lost')
  error.value = cause.status === 401 ? 'Your sign-in ended. Sign in again.' : cause.message
}
/** The order locks have their own reads: these must not drop the list's, and the other way round. */
const readExecution = () => readLiveStatus(() => emit('session-lost'))
/** A manual account was read. The first read says what it holds; a later one with something else is a change. */
function loaded(id, { total, holdings, account }) {
  const now = JSON.stringify([account?.cash, holdings?.map(item => [item.instrument, item.quantity, item.cost_basis])])
  if (kept[id] !== undefined && kept[id] !== now) changes.value += 1
  kept[id] = now
  totals[id] = total
}
function select(id) {
  selectedId.value = id
  try { if (id) localStorage.setItem(storageKey, id) } catch { /* storage blocked */ }
}
function apply(result) {
  accounts.value = result.accounts
  providers.value = result.providers
  let saved = selectedId.value
  try { saved ??= localStorage.getItem(storageKey) } catch { /* storage blocked */ }
  selectedId.value = pickAccount(result.accounts, saved)
}
/** The totals and connection states of the list. Every broker answer comes from one short-lived server snapshot. */
function readStates() {
  if (active.value.some(item => item.kind === 'broker')) {
    scope.run(signal => requestJson(LIVE_BROKERS_URL + '/accounts', { signal }), result => { states.value = result.providers }, cause => {
      if (cause.status === 401) return emit('session-lost')
      const down = { state: 'unavailable', message: cause.message, as_of: null, accounts: [] }
      states.value = Object.keys(PROVIDER_NAMES).map(provider => ({ provider, ...down }))
    })
  } else states.value = []
  for (const account of active.value) {
    const manual = account.kind === 'manual'
    scope.run(signal => requestJson(manual ? liveAccountPath(account.id, 'holdings') : brokerAccountPath(account.fingerprint, 'balances'), { signal }),
      result => {
        totals[account.id] = manual ? result.total
          : isConnected(result.state) && result.balances ? { equity: result.balances.equity, as_of: result.as_of } : null
      }, cause => { if (cause.status === 401) emit('session-lost'); else totals[account.id] = null })
  }
}
async function load({ keepError = false } = {}) {
  scope.next()
  readExecution()
  if (!keepError) error.value = ''
  if (await scope.run(signal => requestJson(LIVE_ACCOUNTS_URL, { signal }), apply, failed) && accounts.value) readStates()
}
function changed(result) {
  scope.next()
  readExecution()
  apply(result)
  readStates()
}
function updated(account) {
  accounts.value = accounts.value.map(item => item.id === account.id ? account : item)
}
async function refresh(account) {
  if (refreshing.value) return
  refreshing.value = account.id
  error.value = ''
  let problem = null
  const applied = account.kind !== 'broker' ||
    await scope.run(() => postJson(`${LIVE_BROKERS_URL}/${account.provider}/refresh`, {}), () => {}, cause => { problem = cause })
  refreshing.value = ''
  if (!applied) return               // the page moved on
  if (problem) {
    failed(problem)
    if (loginProblem(problem).reload) load({ keepError: true })       // the login changed: read the list again, nothing else
    return
  }
  for (const item of active.value) if (item.id === account.id || (account.kind === 'broker' && item.provider === account.provider)) ticks[item.id] = (ticks[item.id] ?? 0) + 1
  changes.value += 1
  load()
}
/** A taxable account gets its type from the broker, so read it again. That is a refresh, never a connect. */
function classChanged(account) {
  updated(account)
  if (account.account_class === 'taxable') refresh(account)        // reads the locks too
  else readExecution()
}
async function create() {
  const problem = amountError(draft.cash, { decimals: 2, optional: true })
  if (problem) { error.value = problem; return }
  if (blocked.value) return
  saving.value = true
  error.value = ''
  await scope.run(() => postJson(LIVE_ACCOUNTS_URL, { name: draft.name.trim(), account_type: draft.type, cash: draft.cash.trim() || null }), account => {
    creating.value = false
    Object.assign(draft, { name: '', type: 'unknown', cash: '' })
    accounts.value = [...accounts.value, account]
    select(account.id)
  }, failed)
  saving.value = false
}
onMounted(() => load())
onBeforeUnmount(scope.dispose)
</script>

<template>
  <div class="live-accounts" data-testid="live-accounts">
    <div class="page-heading">
      <div><h1>Accounts</h1><p class="intro">Your real accounts, connected or tracked by hand.</p></div>
      <button type="button" class="primary-action" :disabled="!accounts || blocked" :aria-expanded="creating" @click="creating = !creating">Add manual account</button>
    </div>
    <LiveExecution :view="execution" :loading="liveStatus.loading" :error="liveStatus.error" :at="liveStatus.at" @session-lost="$emit('session-lost')" />
    <p v-if="error" class="live-message" role="alert">{{ error }} <button v-if="!accounts" type="button" @click="load()">Retry</button></p>
    <form v-if="creating" class="term-shell live-form" @submit.prevent="create">
      <label>Account name<input v-model="draft.name" maxlength="48" required autocomplete="off" :disabled="saving"></label>
      <label>Account type<select v-model="draft.type" :disabled="saving"><option v-for="(label, id) in ACCOUNT_TYPES" :key="id" :value="id">{{ label }}</option></select></label>
      <label>Cash (USD, optional)<input v-model="draft.cash" inputmode="decimal" autocomplete="off" :disabled="saving"></label>
      <button class="primary-action" :disabled="blocked || !draft.name.trim()">Create account</button><button type="button" @click="creating = false">Cancel</button>
      <p>For an account Bullward cannot connect to. You keep its cash and holdings up to date yourself.</p>
    </form>
    <p v-if="!accounts && !error" role="status">Loading accounts…</p>
    <div v-if="accounts" class="live-layout">
      <div class="live-side">
        <section class="term-shell" aria-label="Accounts">
          <p v-if="!active.length" class="live-empty">No accounts yet. Connect a brokerage below, or add one by hand.</p>
          <ul v-else class="live-list">
            <li v-for="{ account, connection: link, total, as_of } in cards" :key="account.id" :data-account="account.id" :data-current="account.id === selectedId">
              <button type="button" class="live-pick" :aria-current="account.id === selectedId ? 'true' : undefined" :disabled="locked || sending" @click="select(account.id)">
                <span class="live-line"><strong>{{ account.name }}</strong><span class="term-mono">{{ total ? total.text : '…' }}</span></span>
                <span class="live-line"><small>{{ account.kind === 'manual' ? 'Manual · not connected' : PROVIDER_NAMES[account.provider] + ' ' + account.mask }} · {{ accountTypeText(account) }}</small>
                  <span v-if="link" class="live-chip" :data-tone="link.tone">{{ link.label }}</span><span v-else-if="total?.partial" class="live-chip" data-tone="warn">Partial</span></span>
                <small v-if="link?.message && link.tone !== 'good'">{{ link.message }}</small>
              </button>
              <div class="live-line live-card-foot"><small>{{ as_of || link?.as_of ? 'As of ' + asOfText(as_of ?? link.as_of) : 'Not valued yet' }}</small>
                <button type="button" class="quiet" :disabled="blocked" :aria-label="'Refresh ' + account.name" @click="refresh(account)">{{ refreshing === account.id ? 'Refreshing…' : 'Refresh' }}</button></div>
            </li>
          </ul>
        </section>
        <ShowMore storage-key="live-connect" label="Connect a brokerage" :default-open="!active.length">
          <LiveConnect :disabled="saving || !!refreshing || sending" :providers="providers" :states="states ?? []" @changed="changed" @reload="load()" @busy="locked = $event" @session-lost="$emit('session-lost')" />
        </ShowMore>
        <ShowMore v-if="archived.length" storage-key="live-archived" :label="'Archived (' + archived.length + ')'">
          <ul class="live-list term-shell" data-testid="live-archived">
            <li v-for="account in archived" :key="account.id" :data-current="account.id === selectedId">
              <button type="button" class="live-pick" :aria-current="account.id === selectedId ? 'true' : undefined" :disabled="locked || sending" @click="select(account.id)">
                <strong>{{ account.name }}</strong><small>{{ account.kind === 'manual' ? 'Manual' : PROVIDER_NAMES[account.provider] + ' ' + account.mask }} · archived {{ asOfText(account.archived_at) }}</small></button>
            </li>
          </ul>
        </ShowMore>
      </div>
      <div class="live-main">
        <!-- Keyed by account and status: another account never shows through, and an archived one starts read-only. -->
        <LiveManualAccount v-if="selected?.kind === 'manual'" :key="selected.id + selected.status" :account="selected" :tick="ticks[selected.id] ?? 0"
                           @updated="updated" @loaded="loaded(selected.id, $event)" @busy="locked = $event" @session-lost="$emit('session-lost')" />
        <LiveBrokerAccount v-else-if="selected" :key="selected.id + selected.status" :account="selected" :state="accountState(selected, states)" :tick="ticks[selected.id] ?? 0"
                           :execution="execution" :session="session" @busy="locked = $event" @order-busy="sending = $event; $emit('order-busy', $event)" @execution="readExecution"
                           @class-changed="classChanged" @session-lost="$emit('session-lost')" />
      </div>
    </div>
    <ComparePanel v-if="active.length" class="live-compare" :profile="profile" :accounts="active" :version="changes + ' ' + active.map(item => item.id).join(' ')" @session-lost="$emit('session-lost')" />
  </div>
</template>

<style>
main:has(.live-accounts) { max-width:1580px; }
#app :is(.live-accounts, .live-gate) button:disabled { opacity:.5; cursor:default; }
/* Holds the visually hidden heading of a table inside its own scroll area, or it widens the page on a phone. */
.live-accounts .table-scroll { position:relative; }
.live-accounts .page-heading { margin-bottom:16px; }
.live-layout { display:grid; grid-template-columns:minmax(300px, 380px) minmax(0, 1fr); gap:16px; align-items:start; }
.live-side, .live-main { min-width:0; }
.live-compare { margin-top:22px; }
.live-list { list-style:none; margin:0; padding:0; }
.live-list li { border-bottom:1px solid var(--term-border); border-left:3px solid transparent; }
.live-list li:last-child { border-bottom:0; }
.live-list li[data-current="true"] { border-left-color:var(--env-live); background:var(--term-surface-alt); }
#app .live-pick { display:grid; gap:3px; width:100%; padding:9px 12px 2px; border:0; border-radius:0; background:transparent; color:var(--term-text); text-align:left; font-weight:400; }
#app .live-pick:hover:enabled { background:var(--term-hover); }
.live-pick strong { overflow-wrap:anywhere; }
.live-line { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:2px 10px; }
.live-card-foot { padding:0 12px 8px; }
.live-accounts small { color:var(--term-text-muted); font-size:12px; line-height:1.4; }
#app .live-accounts .quiet { padding:3px 8px; border-radius:var(--term-radius); font-size:11.5px; }
.live-chip { display:inline-block; padding:1px 6px; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); font:600 11px/1.5 var(--term-mono); color:var(--term-text-muted); white-space:nowrap; }
#app .live-chip[data-tone="good"] { color:var(--term-pos); border-color:currentColor; }
#app .live-chip[data-tone="warn"] { color:var(--term-warn); border-color:currentColor; }
#app .live-chip[data-tone="bad"] { color:var(--term-neg); border-color:currentColor; }
.live-figures { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); margin:0; }
.live-figures > div { padding:10px 12px 6px; min-width:0; }
.live-figures dt { margin:0 0 2px; font-size:11.5px; text-transform:none; color:var(--term-text-muted); }
.live-figures dd { font:600 17px/1.4 var(--term-mono); overflow-wrap:anywhere; }
.live-figures small { display:block; }
.live-as-of, .live-empty, .live-message { margin:0; padding:6px 12px; font-size:12.5px; color:var(--term-text-muted); }
.live-message { border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); color:var(--term-text); }
.live-sub { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:4px 12px; margin-top:8px; padding:8px 12px; border-top:1px solid var(--term-border); }
.live-sub h3 { margin:0; font-size:13px; }
.live-more { padding:2px 12px 8px; }
.live-form { display:flex; flex-wrap:wrap; align-items:end; gap:8px 12px; padding:10px 12px; border-top:1px solid var(--term-border); font-size:13px; }
.live-form p { flex:1 1 100%; margin:0; }
.live-form label { display:grid; gap:4px; font-size:12px; font-weight:600; color:var(--term-text-muted); }
#app .live-form :is(input, select), #app .csv-import input:not([type=file]) { min-height:32px; padding:4px 8px; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); background:var(--term-surface); color:var(--term-text); font:inherit; font-weight:400; }
#app .live-form > button { min-height:32px; padding:4px 12px; border-radius:var(--term-radius); font-size:13px; }
#app .live-table :is(th, td) { padding:6px 12px; font-size:12.5px; border-top:1px solid var(--term-border); }
.live-table thead th { background:var(--term-surface-alt); color:var(--term-text-muted); font-size:11.5px; font-weight:600; }
.live-table td { font-family:var(--term-mono); }
.live-table th[scope="row"] { font-weight:600; white-space:normal; min-width:150px; }
.live-table th[scope="row"] small { display:block; font-weight:400; }
#app .live-table td[data-trend="up"] { color:var(--term-pos); }
#app .live-table td[data-trend="down"] { color:var(--term-neg); }
.live-row-actions button + button { margin-left:6px; }
#app .live-table td.live-row-form { padding:0; text-align:left; font-family:inherit; white-space:normal; }
.live-connect { display:grid; gap:12px; font-size:13px; }
.live-connect p { margin:0; line-height:1.45; }
.live-provider { display:grid; gap:10px; padding:12px; border:1px solid var(--term-border); border-radius:var(--term-radius); background:var(--term-surface); }
.live-provider-head { display:flex; flex-wrap:wrap; align-items:center; gap:4px 10px; }
.live-provider h3 { margin:0; font-size:14px; }
.live-provider .schwab-compact { margin:0; }
.live-choices { display:grid; gap:8px; justify-items:start; }
.live-choice { display:flex; flex-wrap:wrap; align-items:center; gap:4px 12px; min-height:30px; }
#app .live-choice select { min-height:28px; padding:2px 6px; font-size:12.5px; }
.live-execution { margin:0 0 14px; font-size:13px; }
.live-execution p { margin:0; }
#app .live-execution .live-form { margin:8px 0; padding:10px 12px; }
.live-execution :is(.live-execution-note, small) { margin-left:8px; }
.live-execution ul { list-style:none; margin:0 0 6px; padding:0; display:grid; gap:5px; }
.live-choices label { display:flex; align-items:center; gap:8px; }
@media (max-width:950px) { .live-layout { grid-template-columns:minmax(0, 1fr); } }
[data-theme=dark] #app .live-message { background:var(--term-warn-soft); color:var(--term-text); }
[data-theme=dark] #app .live-list li { border-left-color:transparent; }
[data-theme=dark] #app .live-list li[data-current="true"] { border-left-color:var(--env-live-ink); background:var(--term-hover); }
[data-theme=dark] #app .live-pick { background:transparent; color:var(--term-text); }
[data-theme=dark] #app .live-pick:hover:enabled { background:var(--term-hover); }
[data-theme=dark] #app .live-accounts small { color:var(--term-text-muted); }
[data-theme=dark] #app .live-chip { color:var(--term-text-muted); }
[data-theme=dark] #app .live-chip[data-tone="good"], [data-theme=dark] #app .live-table td[data-trend="up"] { color:var(--term-pos); }
[data-theme=dark] #app .live-chip[data-tone="warn"] { color:var(--term-warn); }
[data-theme=dark] #app .live-chip[data-tone="bad"], [data-theme=dark] #app .live-table td[data-trend="down"] { color:var(--term-neg); }
</style>
