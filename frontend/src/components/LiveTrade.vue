<script setup>
// Orders of one connected LIVE account: ticket, orders, emergency controls, limits. Execution is locked in the backend;
// this page shows that and works the same way once the owner has it unlocked.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { PAGE_ENVIRONMENT, createRequestScope } from '../environment'
import { liveAccountPath } from '../liveAccounts'
import { keepOrders, statedPositions, ticketKey } from '../liveOrders'
import { liveStatus } from '../liveStatus'
import { contractParts } from '../contractLabel'
import LiveActivation from './LiveActivation.vue'
import LiveEmergency from './LiveEmergency.vue'
import LiveOrders from './LiveOrders.vue'
import LiveTicket from './LiveTicket.vue'

const props = defineProps({
  execution: { type: Object, required: true }, account: { type: Object, required: true },     // the backend's own status of both
  symbol: { type: String, default: '' }, session: String, tick: { type: Number, default: 0 }, activation: Boolean,
})
const emit = defineEmits(['execution', 'changed', 'busy', 'session-lost'])
const scope = createRequestScope()
const view = ref(null), loading = ref(false), error = ref('')
const entry = ref(''), chosen = ref(''), preset = ref(null), opened = ref(0), epoch = ref(0), sending = ref(false), replacing = ref(false)          // a new order, or a change of an open one, is being confirmed
const ticker = computed(() => props.symbol || chosen.value)
watch(() => sending.value || replacing.value, value => emit('busy', value))

async function load() {
  scope.next()
  loading.value = true
  error.value = ''
  if (await scope.run(signal => requestJson(liveAccountPath(props.account.account, 'orders'), { signal }), result => { view.value = keepOrders(view.value, result) }, cause => {
    if (cause.status === 401) return emit('session-lost')
    error.value = cause.message
    view.value = keepOrders(view.value, null)          // stays on screen, marked as old
  })) loading.value = false
}
/** The owner's Refresh: the orders, and what the backend says this account may do. */
function refresh() {
  load()
  emit('execution')
}
/** Something reached, or may have reached, the broker: read it again, and let the page read its balances and locks. */
function changed() {
  load()
  emit('changed')
}
function acted() {
  epoch.value += 1
  changed()
}
function choose() {
  const symbol = entry.value.trim().toUpperCase()
  if (sending.value || !symbol) return
  preset.value = null
  chosen.value = symbol
  entry.value = ''
}
/** From the positions table: a ticket that sells this holding. */
function sell(instrument) {
  if (sending.value) return
  const contract = contractParts(instrument)
  preset.value = { side: 'sell', ...(contract ? { kind: 'option', contract: instrument } : { kind: 'stock' }) }
  chosen.value = contract?.symbol ?? instrument
  opened.value += 1
}
defineExpose({ sell })
onMounted(load)
watch(() => props.tick, load)
watch(() => liveStatus.switched, acted)          // the kill switch was pulled or released
onBeforeUnmount(() => { scope.dispose(); emit('busy', false) })
</script>

<template>
  <section class="term-shell live-trade" aria-label="LIVE orders" data-testid="live-trade">
    <div class="term-workspace">
      <div class="term-ticket-col">
        <p v-if="!account.orders_available" class="live-message" data-testid="live-no-ticket"><strong>No orders from here.</strong> {{ account.reason }}</p>
        <template v-else>
          <div v-if="!symbol" class="live-ticker" role="group" aria-label="Choose what to trade">
            <label class="term-field">Ticker<input v-model="entry" maxlength="10" autocomplete="off" spellcheck="false" :placeholder="chosen || 'AAPL'" :disabled="sending"></label>
            <button type="button" :disabled="sending || !entry.trim()" @click="choose">Open ticket</button>
          </div>
          <p v-if="!ticker" class="live-hint">Enter a ticker for a LIVE ticket, or press Sell beside a position.</p>
          <!-- Another account or ticker is another ticket: its draft, review and late answers never carry over. -->
          <div v-else :key="opened"><LiveTicket :key="ticketKey(PAGE_ENVIRONMENT, account.account, ticker)" :account="account" :execution="execution" :symbol="ticker" :positions="statedPositions(view)" :positions-old="view?.positions_old"
            :session="session" :preset="preset" :epoch="epoch" @busy="sending = $event" @answered="changed" @session-lost="$emit('session-lost')" /></div>
        </template>
      </div>
      <div class="term-blotter-col">
        <LiveOrders :account="account" :execution="execution" :view="view" :loading="loading" :error="error" @refresh="refresh" @changed="acted" @busy="replacing = $event" @session-lost="$emit('session-lost')" />
        <LiveEmergency :account="account" :execution="execution" :view="view" @execution="$emit('execution')" @acted="acted" @session-lost="$emit('session-lost')" />
        <LiveActivation v-if="activation" :account="account" :execution="execution" @changed="epoch += 1; $emit('execution')" @session-lost="$emit('session-lost')" />
      </div>
    </div>
  </section>
</template>

<style>
.live-trade { margin-top:16px; }
.live-trade .term-blotter-col > .live-orders > .live-sub:first-child { margin-top:0; border-top:0; }
@media (min-width:951px) { .live-trade .term-ticket-col { border-right:0; } .live-trade .term-blotter-col { border-left:1px solid var(--term-border); } }
.live-money { display:flex; flex-wrap:wrap; justify-content:space-between; gap:2px 12px; margin:0 0 10px; padding:7px 10px; border-radius:var(--term-radius); background:var(--env-live); color:var(--env-live-text); font-size:13px; }
#app .live-money :is(strong, span) { color:inherit; font-weight:700; }
.live-hint { margin:0; color:var(--term-text-muted); font-size:12px; line-height:1.45; }
.live-warning { margin:0; padding:6px 10px; border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); color:var(--term-text); font-size:12.5px; line-height:1.45; }
.live-ticket .live-message { padding:6px 10px; }
.live-ticker { display:flex; align-items:end; gap:8px; margin-bottom:10px; }
.live-ticker .term-field { flex:1; }
#app .live-ticker button { min-height:32px; padding:4px 12px; font-size:13px; }
.live-ticket :is(input, .live-ticker input) { font-family:var(--term-mono); }
.live-ticket :is(.live-quote, .live-contracts, .live-hint) { grid-column:1 / -1; }
.live-quote b { font-family:var(--term-mono); }
.live-review { display:grid; gap:10px; margin-top:14px; padding:12px; border:1px solid var(--env-live-ink); border-radius:var(--term-radius); }
#app .live-review .live-new { justify-self:start; min-height:34px; padding:4px 16px; font-size:13px; }
.live-review h4 { margin:0; color:var(--env-live-ink); font-size:13px; }
.live-review p { margin:0; }
.live-order-line { font:700 14px/1.5 var(--term-mono); }
.live-order-line span { font-weight:400; font-size:12.5px; color:var(--term-text-muted); }
.live-gates { display:grid; gap:4px; margin:0; padding:0; list-style:none; font-size:12px; line-height:1.4; }
.live-gates li { display:grid; grid-template-columns:34px 1fr; gap:6px; }
#app .live-gates b { color:var(--term-pos); font-family:var(--term-mono); }
#app .live-gates li[data-ok="false"] b { color:var(--term-neg); }
.live-answer { display:grid; gap:6px; padding:8px 12px; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); background:var(--term-surface-alt); font-size:12.5px; line-height:1.45; }
.live-answer[data-kind="locked"] { border-color:var(--env-live-ink); background:var(--env-live-soft); }
.live-answer[data-kind="lost"] { border-color:var(--term-warn-border); background:var(--term-warn-soft); }
.live-answer p { margin:0; }
.live-answer ul, .live-plan ul, .live-reconcile ul { display:grid; gap:3px; margin:0; padding-left:18px; }
.live-countdown { font:600 12.5px/1.4 var(--term-mono); color:var(--term-text-muted); }
#app .live-countdown[data-late="true"] { color:var(--term-neg); }
#app .live-review .live-confirm { min-height:38px; border:1px solid var(--env-live); border-radius:var(--term-radius); background:var(--env-live); color:var(--env-live-text); font-size:13.5px; font-weight:700; }
#app .live-review .live-confirm:hover:enabled { background:var(--env-live); color:var(--env-live-text); filter:brightness(1.12); }
#app .live-trade button:disabled { opacity:.5; cursor:default; }
#app .live-trade td .quiet { margin-left:0; }
#app .live-trade .quiet { margin-left:8px; padding:3px 8px; border-radius:var(--term-radius); font-size:11.5px; }
.live-orders .live-message { margin:4px 0; }
.live-open tr > :last-child:not([colspan]) { position:sticky; right:0; background:var(--term-surface); }
.live-open thead tr > :last-child:not([colspan]) { background:var(--term-surface-alt); }
.live-blocked { padding:6px 12px; }
.live-unsettled { padding:4px 12px; font-size:12.5px; }
.live-unsettled p { margin:4px 0; }
.live-trade .live-answer { margin:8px 12px; }
.live-review .live-answer { margin:0; }
.live-reconcile { padding:4px 12px 10px; font-size:13px; }
.live-reconcile > .live-form { margin:8px 0; border:1px solid var(--term-border); }
.live-emergency { border-top:1px solid var(--term-border); }
#app .live-emergency summary { display:flex; align-items:center; gap:10px; padding:10px 12px; cursor:pointer; color:var(--term-neg); font-size:13px; font-weight:700; }
.live-emergency summary::before { content:"▸"; }
.live-emergency[open] summary::before { content:"▾"; }
.live-controls { display:grid; gap:10px; padding:0 12px 12px; }
.live-controls .live-answer { margin:0; }
.live-control { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px 16px; padding-top:10px; border-top:1px solid var(--term-border); font-size:13px; }
.live-control > div { flex:1 1 260px; }
.live-control small { display:block; margin-top:2px; color:var(--term-text-muted); font-size:12px; line-height:1.45; }
#app .live-trade :is(.live-control > button, .live-plan button, .live-activation button) { min-height:32px; padding:4px 12px; border-radius:var(--term-radius); font-size:12.5px; }
#app .live-trade .live-danger { border:1px solid var(--term-sell); background:var(--term-sell); color:#fff; font-weight:700; }
.live-plan { display:grid; gap:8px; padding:10px 12px; border:1px solid var(--term-sell); border-radius:var(--term-radius); font-size:12.5px; }
.live-plan p { margin:0; }
.live-activation h4 { margin:12px 0 4px; font-size:13px; }
.live-activation p { margin:4px 0 8px; font-size:12.5px; }
.live-activation .live-answer { margin:6px 0; }
.live-activation .live-form { padding:8px 0; border-top:0; }
.live-form label.live-check { display:flex; align-items:center; gap:8px; min-height:32px; }
</style>
