<script setup>
// Stop, cancel and close, for one account, and the kill switch for all. Each answer shows what the broker still lists.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson } from '../api'
import { contractLabel } from '../contractLabel'
import { createRequestScope } from '../environment'
import { asOfText, killMode, liveAccountPath, moneyText } from '../liveAccounts'
import { accountRearm, cancelBlock, cancelPlan, closedLocks, consentLeft, countdownText, describeOrder, orderAnswer, orderState, typedMatches } from '../liveOrders'
import { haltPending, liveStatus, pullKill, readLiveStatus, untilAnswered } from '../liveStatus'
import { routeHref } from '../routes'
import ExplainButton from './ExplainButton.vue'
import LiveAnswer from './LiveAnswer.vue'

const props = defineProps({ account: { type: Object, required: true }, execution: { type: Object, required: true }, view: Object })
const emit = defineEmits(['execution', 'acted', 'session-lost'])
const scope = createRequestScope()
const busy = ref(''), plan = ref(null), planNote = ref(''), answers = ref([]), rearmed = ref(false), typed = reactive({ all: '', liquidate: '', rearm: '' })
const now = ref(Date.now()), receivedAt = ref(0)
const path = (...parts) => liveAccountPath(props.account.account, ...parts)
const kill = computed(() => props.execution.kill)
const waiting = computed(() => accountRearm(props.account, kill.value))
const mode = computed(() => killMode(props.execution))
const entries = computed(() => cancelPlan(props.view?.open ?? [], 'entries'))
const blocked = computed(() => cancelBlock(props.account, props.execution))
const known = computed(() => props.view?.read === true)
const left = computed(() => plan.value ? consentLeft(receivedAt.value, props.execution.consent_seconds, now.value) : 0)
const list = rows => rows.map(row => describeOrder(row) + ' ' + contractLabel(row.symbol ?? '')).join(', ')

/** Each control replaces its own last answer only. The bar shows what came of a kill. */
const answered = (from, ...items) => { answers.value = [...answers.value.filter(item => item.from !== from), ...items.map(item => ({ ...item, from }))] }
/** One request at a time. The kill switch is not one of them: it never waits, and ends no other one. */
async function act(name, send, done, refused) {
  if (busy.value) return
  busy.value = name
  answered(name)
  await scope.run(() => untilAnswered(send), result => { done(result) }, cause => {
    if (cause.status === 401) return emit('session-lost')
    if (refused?.(cause)) return
    const failure = orderAnswer(cause)
    answered(name, failure)
    if (failure.kind === 'lost') emit('acted')
  })
  busy.value = ''
}
const after = title => result => {
  plan.value = null
  planNote.value = typed.all = typed.liquidate = ''
  answered(busy.value, { kind: 'done', title, ...result })
  emit('acted')
}
function show(next) {
  plan.value = next
  planNote.value = ''
  receivedAt.value = now.value = Date.now()
}
// The listed orders are what the owner agrees to cancel, so another read of the orders ends that plan.
watch(() => JSON.stringify([props.view?.as_of, props.view?.open.map(row => row.ref)]), () => {
  if (plan.value?.kind !== 'all') return
  plan.value = null
  planNote.value = 'The orders were read again. Press Cancel all orders to see the current list.'
})
const cancelEntries = () => act('entries', () => postJson(path('orders', 'cancel-entries'), {}), after('Entry orders: cancel requested'))
/** Without the typed words the route only lists what would go, from a fresh read. */
const askAll = () => act('all', () => postJson(path('orders', 'cancel-all'), {}), after('All orders: cancel requested'), cause => {
  if (cause.status !== 409 || !cause.detail?.confirm_text) return false
  show({ kind: 'all', ...cause.detail })
  typed.all = ''
  return true
})
const cancelAll = () => act('all', () => postJson(path('orders', 'cancel-all'), { typed: typed.all }), after('All orders: cancel requested'))
const askLiquidate = () => act('liquidate', () => postJson(path('liquidate', 'prepare'), {}), result => {
  show({ kind: 'liquidate', ...result })
  typed.liquidate = ''
  emit('acted')           // it voids a prepared ticket
})
const liquidate = () => act('liquidate', () => postJson(path('liquidate', 'confirm'), { batch: plan.value.batch, typed: typed.liquidate }), result => {
  const problem = result.problem?.message ?? result.problem
  after('Liquidation')({ ...result, holdings: true, lines: [...(problem ? [problem, ...closedLocks(result.problem?.locks)] : []),
    ...result.orders.map(row => `SELL ${row.quantity} ${contractLabel(row.instrument)}: ${orderState(row.state).label}. ${row.events.at(-1)?.reason ?? ''}`)] })
})
const lost = () => emit('session-lost')
/** Whether it can buy again comes from a new read, not from the answer: a kill may have come in between. */
const rearm = () => act('rearm', async () => {
  rearmed.value = false
  await postJson(path('execution', 'rearm'), { typed: typed.rearm })
  await readLiveStatus(lost)
}, () => {
  typed.rearm = ''
  rearmed.value = true
  emit('acted')
}, cause => {
  if (cause.status === 409) emit('execution')        // the switch or the activation changed in the meantime
  return false
})
const rearmNote = computed(() => !rearmed.value || kill.value.on || !props.account.orders_available || !props.account.active ? '' : waiting.value ? liveStatus.error && 'The re-arm was accepted, but the status could not be read again.'
  : `${props.account.name} is re-armed. ${props.execution.locked ? 'Live execution itself is still locked, so nothing can be sent.' : 'It can buy again, within its limits.'}`)
watch(() => Boolean(waiting.value), again => { if (again) rearmed.value = false })
const clock = setInterval(() => { now.value = Date.now() }, 500)
onBeforeUnmount(() => { clearInterval(clock); scope.dispose() })
</script>

<template>
  <details class="live-emergency" data-testid="live-emergency">
    <summary>Emergency controls<span v-if="kill.on" class="live-chip" data-tone="bad">Kill switch on{{ mode === 'kill_new_risk' ? ': stop new risk' : ': halt all' }}</span><span v-else-if="waiting" class="live-chip" data-tone="warn">Re-arm needed</span></summary>
    <div class="live-controls">
      <p v-if="execution.locked" class="live-hint">Live execution is locked, so cancelling and selling are refused here. In an emergency, act at the broker. The kill switch works all the same.</p>
      <div class="live-control" data-testid="live-kill-new-risk"><div><strong>Stop new risk</strong>
        <small>Stops new buy orders in every account, and asks the broker to cancel the open buy orders. Stops that protect a position stay at the broker, and automation still sells and flattens what it holds by its rules.<template v-if="mode === 'halt_all'"> Halt all is on. It cannot be weakened to this without releasing the switch and re-arming.</template></small></div>
        <button type="button" class="live-danger" :disabled="liveStatus.pulling || mode === 'halt_all'" @click="pullKill(lost, 'kill_new_risk')">{{ mode === 'kill_new_risk' ? 'Stop new risk again' : 'Stop new risk' }}</button></div>
      <div class="live-control" data-testid="live-kill-halt-all"><div><strong>Kill switch: halt all <ExplainButton term="kill switch" section="LIVE orders" /></strong>
        <small>Stops new buy orders in every account, and asks the broker to cancel the open buy orders. Stops all automation too: it buys nothing and sells nothing. Your sell orders stay, also every stop that protects a position, and you can still sell.{{ kill.on && kill.reason ? ' ' + kill.reason : '' }}<template v-if="kill.on"> Release it at the top of the <a :href="routeHref('accounts')">Accounts page</a>.</template></small></div>
        <button type="button" class="live-danger" :disabled="haltPending()" @click="pullKill(lost)">{{ haltPending() ? 'Stopping…' : mode === 'kill_new_risk' || liveStatus.pulling ? 'Halt all' : kill.on ? 'Pull it again' : 'Pull the kill switch' }}</button></div>
      <div v-if="waiting" class="live-control" data-testid="live-rearm"><div><strong>Re-arm {{ account.name }}</strong>
        <small>Allows this account to buy again. Needed after an activation, a restart or a kill. Selling does not need it.{{ waiting.wait ? ' ' + waiting.wait : '' }}</small></div>
        <template v-if="!waiting.wait"><label class="term-field">Type “{{ account.rearm_text }}”<input v-model="typed.rearm" autocomplete="off" spellcheck="false" :disabled="!!busy"></label>
          <button type="button" :disabled="!!busy || !account.rearm_text || !typedMatches(typed.rearm, account.rearm_text)" @keydown.enter.prevent @click="rearm">Re-arm</button></template></div>
      <p v-if="rearmNote" class="live-hint" role="status" data-testid="live-rearmed">{{ rearmNote }}</p>
      <template v-if="account.provider === 'schwab'">
        <p v-if="blocked && !execution.locked" class="live-hint" data-testid="live-cancel-blocked">{{ blocked }}</p>
        <div class="live-control" data-testid="live-cancel-entries"><div><strong>Cancel entry orders</strong>
          <small v-if="known">{{ entries.goes.length ? 'Cancels: ' + list(entries.goes) + '.' : 'No open order would add a position.' }}{{ entries.stays.length ? ' Keeps: ' + list(entries.stays) + '.' : '' }}</small>
          <small v-else>Cancels the orders that would add a position, and keeps those that close or protect one.</small></div>
          <button type="button" :disabled="!!busy || !!blocked" @click="cancelEntries">Cancel entry orders</button></div>
        <div class="live-control"><div><strong>Cancel all orders</strong><small>Also cancels the orders that protect your positions, and ends automation’s management of its position here.</small></div>
          <button type="button" :disabled="!!busy || !!blocked" @click="askAll">Cancel all orders…</button></div>
        <p v-if="planNote" class="live-hint" role="status" data-testid="live-plan-note">{{ planNote }}</p>
        <div v-if="plan?.kind === 'all'" class="live-plan" role="group" aria-label="Confirm cancelling all orders" data-testid="live-cancel-all">
          <p><strong>{{ plan.message }}</strong></p>
          <ul v-if="plan.orders.length"><li v-for="row in plan.orders" :key="row.ref">{{ describeOrder(row) }} {{ contractLabel(row.symbol ?? '') }}<b v-if="row.protective"> · protects a position</b></li></ul>
          <p v-else>No order is open.</p>
          <label class="term-field">Type “{{ plan.confirm_text }}”<input v-model="typed.all" autocomplete="off" spellcheck="false" :disabled="!!busy || !left"></label>
          <p class="live-countdown">{{ left ? 'This list ends in ' + countdownText(left) : 'This list is too old. Start again.' }}</p>
          <div class="term-confirm-actions"><button type="button" class="live-danger" :disabled="!!busy || !left || !typedMatches(typed.all, plan.confirm_text)" @keydown.enter.prevent @click="cancelAll">Cancel {{ plan.orders.length }} orders</button><button type="button" :disabled="!!busy" @click="plan = null">Keep them</button></div></div>
        <div class="live-control"><div><strong>Liquidate</strong><small>Cancels every open order, then sells everything this account holds at market. Regular hours only.</small></div>
          <button type="button" :disabled="!!busy" @click="askLiquidate">Liquidate…</button></div>
        <div v-if="plan?.kind === 'liquidate'" class="live-plan" role="group" aria-label="Confirm liquidating" data-testid="live-liquidate">
          <template v-if="plan.batch"><p><strong>Sells at market:</strong></p>
            <ul><li v-for="row in plan.positions" :key="row.intent">{{ row.quantity }} {{ contractLabel(row.instrument) }} · {{ row.value == null ? 'value not known' : 'about ' + moneyText(row.value) }}</li></ul>
            <p v-if="plan.total === null || plan.positions.some(row => row.value == null)" class="live-warning" data-testid="live-total-unknown">The total value of this sale is not known: the broker does not state a value for every position.</p></template>
          <p v-else>Nothing in this account can be sold here.</p>
          <ul v-if="plan.skipped.length"><li v-for="row in plan.skipped" :key="row.instrument + row.reason">Not sold: {{ row.quantity ?? '—' }} {{ contractLabel(row.instrument ?? '') }}. {{ row.reason }}</li></ul>
          <p v-if="plan.cancels.length">Cancels first: {{ list(plan.cancels) }}.</p>
          <p v-for="line in plan.warnings" :key="line" class="live-warning">{{ line }}</p>
          <div v-if="plan.locks.length" class="live-answer" data-kind="locked"><strong>Live execution is locked</strong><ul><li v-for="line in closedLocks(plan.locks)" :key="line">{{ line }}</li></ul></div>
          <template v-if="plan.batch"><p>Confirming also ends automation’s management of its position here.</p>
            <label class="term-field">Type “{{ plan.confirm_text }}”<input v-model="typed.liquidate" autocomplete="off" spellcheck="false" :disabled="!!busy || !left"></label>
            <p class="live-countdown">{{ left ? 'This plan ends in ' + countdownText(left) : 'This plan has ended. Start again.' }}</p></template>
          <div class="term-confirm-actions"><button v-if="plan.batch" type="button" class="live-danger" :disabled="!!busy || !left || !typedMatches(typed.liquidate, plan.confirm_text)" @keydown.enter.prevent @click="liquidate">Sell {{ plan.positions.length === 1 ? 'this position' : plan.positions.length + ' positions' }} at market</button><button type="button" :disabled="!!busy" @click="plan = null">Close</button></div></div>
      </template>
      <LiveAnswer v-for="(item, index) in answers" :key="index" :answer="item" />
      <p v-if="view" class="live-hint">{{ view.old ? 'Old: orders' : 'Orders' }} and positions as of {{ asOfText(view.old ?? view.as_of) }}.</p>
    </div>
  </details>
</template>
