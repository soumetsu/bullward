<script setup>
// LIVE automation of the signed-in profile (Prompt 87 F). The engine runs in the backend: this page reads its state, keeps the last
// one with its age when nothing answers, and passes on what the owner decides. A run observes until the owner arms it.
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, useTemplateRef, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { createRequestScope, liveAccountKey } from '../environment'
import { asOfText } from '../liveAccounts'
import { LIVE_AUTOMATION_URL, answerWithin, automationAnswer, pageAccounts, pageAlerts, pickAutomationAccount, runsOf, serverNow, sessionText, standing, withRun } from '../liveAutomation'
import { liveStatus, untilAnswered } from '../liveStatus'
import { routeHref } from '../routes'
import LiveAnswer from './LiveAnswer.vue'
import LiveAutomationRun from './LiveAutomationRun.vue'
import LiveAutomationSetup from './LiveAutomationSetup.vue'

const TICK_MS = 5000, READ_MS = 10_000, HANGS_MS = 30_000, OLD_MS = 45_000, ENGINE_START_MS = 8000
const props = defineProps({ profile: { type: String, required: true } })
const emit = defineEmits(['session-lost'])
const reads = createRequestScope(), writes = createRequestScope()
const view = ref(null), at = ref(0), now = ref(Date.now()), error = ref(''), chosen = ref(null), created = ref(0)
const busy = reactive({}), answers = reactive({})          // by account: what is under way, and what came of the last request. `note` is the word of `standing` that says it, so it stays true, or a text
const root = useTemplateRef('root')
let asked = 0, loading = false, sent = 0

const accounts = computed(() => view.value ? pageAccounts(view.value) : [])
const account = computed(() => accounts.value.find(row => row.id === chosen.value) ?? null)
const runs = computed(() => account.value ? runsOf(view.value, account.value.id) : [])
const old = computed(() => Boolean(view.value && (error.value || now.value - at.value > OLD_MS)))
const clock = computed(() => view.value ? serverNow(view.value, at.value, now.value) : 0)
const engine = computed(() => now.value - created.value < ENGINE_START_MS ? null : view.value.engine)          // it starts with the first run
const all = computed(() => standing(view.value?.runs ?? [])), here = computed(() => standing(runs.value))
const shown = (answer, stands) => answer.note ? { kind: 'done', title: stands[answer.note] ?? answer.note } : answer
const running = computed(() => old.value || view.value?.runs.some(run => run.state === 'running'))
/** What is wrong in an account that is not on screen. */
const elsewhere = computed(() => !view.value ? [] : view.value.runs.filter(run => run.account !== chosen.value)
  .flatMap(run => pageAlerts(run, engine.value).filter(alert => alert.level !== 'info').map(alert => ({ ...alert, run }))))

function apply(next) {
  view.value = next
  if (!accounts.value.some(row => row.id === chosen.value)) {
    let saved = null
    try { saved = localStorage.getItem(liveAccountKey(props.profile)) } catch { /* storage blocked */ }
    chosen.value = pickAutomationAccount(accounts.value, saved)
  }
}
function fresh(next) {
  apply(next)
  at.value = now.value = Date.now()
  error.value = ''
  if (answers.all?.note && next.runs.some(run => run.state === 'running')) delete answers.all
}
async function read() {
  reads.next()          // only the newest read counts
  asked = Date.now()
  loading = true
  await reads.run(signal => requestJson(LIVE_AUTOMATION_URL, { signal }), result => { loading = false; fresh(result) }, cause => {
    loading = false
    error.value = cause.message
    if (cause.status === 401) emit('session-lost')
  })
}
function due() {
  now.value = Date.now()
  if (document.hidden || now.value - asked < (loading ? HANGS_MS : READ_MS)) return
  if (loading) error.value = 'The workstation did not answer.'
  read()
}
function choose(id) {
  chosen.value = id
  try { localStorage.setItem(liveAccountKey(props.profile), id) } catch { /* storage blocked */ }
}

/**
 * One decision of the owner. A slow one never blocks another: Pause and Stop work while something else waits. Only the answer
 * to the newest is shown at once, and the state is read again after each. What went wrong stays with its account.
 */
async function act(id, name, send, { done = withRun, note = '' } = {}) {
  const key = id + ':' + name, mine = ++sent
  if (busy[key]) return false
  let worked = false
  busy[key] = true
  delete answers[id]
  delete answers.all
  await writes.run(() => untilAnswered(() => answerWithin(send())), result => {
    worked = true
    if (mine === sent) { reads.next(); apply(done(view.value, result)) }
    if (note) answers[id] = { note: typeof note === 'function' ? note(result) : note }
  }, cause => {
    if (cause.status === 401) return emit('session-lost')
    answers[id] = automationAnswer(cause)
    nextTick(() => root.value?.querySelector?.('[data-testid="live-answer"]')?.scrollIntoView({ block: 'center' }))          // its button can be far below
  })
  delete busy[key]
  read()
  return worked
}
const allOff = () => act('all', 'off', () => postJson(LIVE_AUTOMATION_URL + '/off', {}), { done: (_, page) => page, note: 'offDone' })
const actions = computed(() => ({ act: (...request) => act(account.value.id, ...request), busy: Object.fromEntries(Object.keys(busy).filter(key => key.startsWith(chosen.value)).map(key => [key.split(':')[1], true])) }))
async function create(send) {
  if (await act(account.value.id, 'save', send)) created.value = Date.now()
}

read()
watch(() => liveStatus.switched, read)          // the kill switch ends every arming
const timer = setInterval(due, TICK_MS)
onMounted(() => document.addEventListener('visibilitychange', due))
onBeforeUnmount(() => { clearInterval(timer); document.removeEventListener('visibilitychange', due); reads.dispose(); writes.dispose() })
</script>

<template>
  <div ref="root" class="live-accounts live-automation" data-testid="live-automation">
    <div class="page-heading">
      <div><h1>Live Automation</h1><p class="intro" data-testid="live-automation-intro">{{ all.intro }}</p></div>
      <button v-if="view?.runs.length" type="button" :disabled="!running || !!busy['all:off']" :title="all.buys ?? 'Pauses every live run. Manual trading is not touched.'" data-testid="live-automation-off" @click="allOff">{{ busy['all:off'] ? 'Waiting for the answer…' : all.off }}</button>
    </div>
    <LiveAnswer v-if="answers.all" :answer="shown(answers.all, all)" />
    <p v-if="!view" :class="{ 'live-message': error }" :role="error ? 'alert' : 'status'" data-testid="live-automation-first">{{ error || 'Loading live automation…' }} <button v-if="error" type="button" @click="read">Retry</button></p>
    <template v-else>
      <p v-if="old" class="live-message" role="alert" data-testid="live-automation-old"><strong>Old, from {{ asOfText(at) }}.</strong> {{ error }} What this page shows may have changed since. <button type="button" class="quiet" @click="read">Read again</button></p>
      <ul v-if="elsewhere.length" class="auto-alerts" data-testid="live-automation-elsewhere">
        <li v-for="(alert, index) in elsewhere" :key="index" :data-level="alert.level" role="alert"><strong>{{ alert.run.name }}:</strong> {{ alert.text }} <button type="button" class="quiet" @click="choose(alert.run.account)">Open</button></li>
      </ul>
      <section v-if="!accounts.length" class="term-shell auto-empty" data-testid="live-automation-no-account">
        <h2>No connected account</h2><p>Live automation needs a connected Schwab account that you marked as taxable.</p><a :href="routeHref('accounts')">Connect one on the Accounts page</a>
      </section>
      <template v-else>
        <div class="auto-account">
          <label v-if="accounts.length > 1">Account<select :value="chosen" @change="choose($event.target.value)"><option v-for="row in accounts" :key="row.id" :value="row.id">{{ row.name }}{{ row.run ? ' · has a run' : row.supported ? '' : ' · not available' }}</option></select></label>
          <strong v-else>{{ account.name }}</strong>
          <small>{{ sessionText(view.session, clock) }}</small>
        </div>
        <!-- Keyed by account and run: typed words, choices and lists never carry over to another one. -->
        <LiveAnswer v-if="answers[account.id]" :key="account.id" :answer="shown(answers[account.id], here)" />
        <LiveAutomationRun v-for="run in runs" :key="run.id" :run="run" :account="account" :page="view" :engine="engine" :now="clock" :old="old" v-bind="actions" @session-lost="$emit('session-lost')" />
        <template v-if="!account.run">
          <section class="term-shell auto-head" data-testid="live-automation-idle">
            <p class="auto-sentence">{{ here.idle }}</p>
            <p v-if="!account.supported" class="live-message" data-testid="live-automation-unsupported"><strong>Not available for this account.</strong> {{ account.reason }}</p>
          </section>
          <LiveAutomationSetup v-if="account.supported" :key="account.id" :account="account" :page="view" :old="old" :busy="!!actions.busy.save" @save="create" @session-lost="$emit('session-lost')" />
        </template>
      </template>
    </template>
  </div>
</template>

<style>
#app a[href*="source=live-automation"] { color:var(--env-live-ink); }
/* The chat button stays in the corner of every LIVE page: the last line can be scrolled clear of it. */
.live-accounts { padding-bottom:92px; }
#app .live-automation .page-heading > button { flex:none; min-height:34px; padding:4px 14px; border-radius:var(--term-radius); font-size:13px; }
.live-automation .term-shell > .live-sub:first-child { margin-top:0; border-top:0; }
.auto-account { display:flex; flex-wrap:wrap; align-items:end; justify-content:space-between; gap:6px 16px; margin-bottom:10px; font-size:13px; }
.auto-account label { display:grid; gap:4px; font-size:12px; font-weight:600; color:var(--term-text-muted); }
.auto-empty { padding:16px; }
#app .auto-empty h2 { margin:0 0 6px; font-size:15px; }
#app .auto-empty p { margin:0 0 8px; }
.live-automation > .live-answer { margin-bottom:12px; }
#app .live-automation .auto-head { border-left:4px solid var(--env-live-ink); }
.auto-top { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px 16px; padding:12px 14px; }
#app .auto-sentence { margin:0; font-size:17px; font-weight:700; line-height:1.4; }
.auto-head > .auto-sentence { padding:12px 14px; }
.auto-buttons { display:flex; flex-wrap:wrap; gap:8px; }
#app .live-automation :is(.auto-buttons, .auto-panel, .auto-setup) button:not(.explain-button) { min-height:32px; padding:4px 14px; border-radius:var(--term-radius); font-size:13px; }
.auto-alerts { display:grid; gap:1px; margin:0; padding:0; list-style:none; font-size:13px; line-height:1.45; }
#app .auto-alerts li { padding:8px 14px; border-left:4px solid var(--term-border-strong); background:var(--term-surface-alt); color:var(--term-text); }
#app .auto-alerts li[data-level="danger"] { border-left-color:var(--term-sell); background:var(--term-sell-soft); }
#app .auto-alerts li[data-level="warning"] { border-left-color:var(--term-warn-border); background:var(--term-warn-soft); }
.auto-alerts small { display:block; }
.auto-settle { display:flex; flex-wrap:wrap; align-items:end; gap:8px; margin-top:8px; }
#app .auto-settle button { min-height:32px; padding:4px 14px; border-radius:var(--term-radius); font-size:13px; }
.live-automation > .auto-alerts { margin-bottom:12px; }
.auto-panel { display:grid; gap:10px; padding:12px 14px; border-top:1px solid var(--term-border); font-size:13px; line-height:1.45; }
#app .auto-panel :is(p, h3) { margin:0; }
.auto-panel h3 { font-size:14px; }
.auto-panel .term-field { max-width:340px; }
.auto-panel fieldset { display:grid; gap:8px; margin:0; padding:0; border:0; }
.auto-panel fieldset label { display:flex; align-items:start; gap:8px; }
.auto-panel fieldset input { flex:none; width:16px; height:16px; min-height:0; margin:2px 0 0; }
#app .live-automation .live-danger { border:1px solid var(--term-sell); background:var(--term-sell); color:#fff; font-weight:700; }
#app .live-automation .auto-arm { border:1px solid var(--env-live); background:var(--env-live); color:var(--env-live-text); font-weight:700; }
#app .live-automation .auto-arm[aria-disabled="true"] { background:transparent; color:var(--env-live-ink); }
.auto-locks { display:grid; gap:6px; margin:0; padding:0; list-style:none; }
.auto-locks li { display:grid; grid-template-columns:64px minmax(0, 1fr); gap:10px; align-items:start; }
.auto-locks .live-chip { text-align:center; }
.auto-locks small { display:block; }
#app .auto-locks .auto-exact { display:block; overflow-wrap:anywhere; }
.auto-rows { margin:0; padding:0; list-style:none; }
.auto-rows li { display:grid; grid-template-columns:110px minmax(0, 1fr); gap:4px 12px; padding:9px 14px; border-top:1px solid var(--term-border); font-size:13px; line-height:1.45; }
.auto-rows b { font-family:var(--term-mono); }
.auto-rows b small { font-weight:400; }
.auto-rows p { margin:0; }
#app .auto-rows p + p { margin-top:4px; }
.live-automation .live-table td small { display:block; }
.auto-lot { padding:0 14px 10px; font-size:13px; line-height:1.5; }
.auto-lot p { margin:4px 0; }
.auto-lot > .live-figures { margin:0 -12px 4px; }
#app .auto-protection { padding:7px 10px; border-left:3px solid var(--term-border-strong); background:var(--term-surface-alt); }
#app .auto-protection[data-tone="good"] { border-left-color:var(--term-pos); }
#app .auto-protection[data-tone="bad"] { border-left-color:var(--term-sell); background:var(--term-sell-soft); }
#app .auto-setup { display:grid; gap:12px; padding:12px 14px; font-size:13px; line-height:1.45; }
#app .auto-setup :is(p, h2) { margin:0; }
.auto-setup h2 { font-size:15px; }
.auto-tickers { display:grid; gap:8px; justify-items:start; }
.auto-ticker { display:flex; align-items:end; gap:8px; }
.auto-setup .term-field { width:150px; }
.auto-setup .term-field.wide { width:auto; }
.auto-limits { display:grid; grid-template-columns:repeat(auto-fit, minmax(170px, 1fr)); gap:10px 16px; }
.auto-limits > div { max-width:220px; }
#app .auto-setup .term-field small { text-transform:none; letter-spacing:0; font-weight:400; }
#app .live-automation .auto-setup .primary-action { font-weight:700; }
[data-theme=dark] #app .live-automation .auto-head { border-left-color:var(--env-live-ink); }
[data-theme=dark] #app .live-automation .auto-alerts li[role] { color:var(--term-text); }
[data-theme=dark] #app nav a[href*="source=live-automation"][href] { color:var(--env-live-ink); }
@media (max-width:560px) {
  #app .live-automation .live-table :is(th, td) { min-width:0; padding:6px; font-size:12px; }
  .auto-rows li { grid-template-columns:minmax(0, 1fr); }
  .auto-buttons { width:100%; }
  .auto-buttons button { flex:1 1 auto; }
}
/* Two short lines per row instead of a table that is cut off. The cells name themselves, because the head is out of sight. */
@media (max-width:480px) {
  .auto-stack thead { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }
  .auto-stack :is(table, tbody) { display:block; }
  .auto-stack tr { display:flex; flex-wrap:wrap; align-items:baseline; gap:2px 12px; padding:8px 14px; border-top:1px solid var(--term-border); }
  #app .live-automation .auto-stack :is(th, td) { padding:0; border:0; text-align:left; white-space:normal; }
  .auto-stack .auto-main { order:-1; margin-left:auto; }
  #app .live-automation .auto-stack th[scope="row"] { order:-2; min-width:0; }
  .auto-stack tr::before { content:""; flex:0 0 100%; }
  .auto-stack td[data-label]::before { content:attr(data-label) " "; color:var(--term-text-muted); }
  .auto-stack td { order:1; }
  .live-automation .auto-stack .live-table :is(th[scope="row"], td) small { display:inline; margin-left:6px; }
}
</style>
