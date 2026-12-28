<script setup>
// The orders of one LIVE account: what the broker lists after a fresh read, and what Bullward sent and recorded.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson } from '../api'
import { contractLabel } from '../contractLabel'
import { PAGE_ENVIRONMENT, createRequestScope } from '../environment'
import { asOfText, liveAccountPath, moneyText, priceText, quantityText } from '../liveAccounts'
import {
  MARKET_BUY_NOTE, canModify, cancelBlock, closedLocks, consentLeft, countdownText, describeOrder, handOverAsked, handOverNote, keepsAnswer, modifyBody, modifyDraft, modifyGtc, modifyTypes,
  orderAnswer, orderPath, orderState, roleText, typedMatches,
} from '../liveOrders'
import { keptAnswers, queueAccountPrepare, untilAnswered } from '../liveStatus'
import ExplainButton from './ExplainButton.vue'
import LiveAnswer from './LiveAnswer.vue'
import LiveHandOver from './LiveHandOver.vue'
import LiveReconcile from './LiveReconcile.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ account: { type: Object, required: true }, execution: { type: Object, required: true }, view: Object, loading: Boolean, error: String })
const emit = defineEmits(['refresh', 'changed', 'busy', 'session-lost'])
const scope = createRequestScope()
const asking = ref(''), busy = ref(''), answer = ref(null), resolving = ref(false)
const blocked = computed(() => cancelBlock(props.account, props.execution))
const words = value => value ? String(value).toLowerCase().replaceAll('_', ' ') : '—'
const what = row => row.symbol ? contractLabel(row.symbol) : row.legs?.length ? 'Multi-leg order' : 'Unknown'
// An order that is not settled and not in the broker's open list would otherwise be nowhere in sight.
const unsettled = computed(() => (props.view?.ledger ?? []).filter(row => ['dispatching', 'accepted', 'unknown'].includes(row.state)))
const sent = computed(() => props.view?.ledger ?? [])
const prices = row => [row.limit_price && 'limit ' + priceText(row.limit_price), row.stop_price && 'stop ' + priceText(row.stop_price)].filter(Boolean).join(' · ') || '—'
watch(() => props.view?.unresolved, count => { if (!count) resolving.value = false })

// ---- changing an open order: the change is reviewed like an order, and only a press on Confirm change sends it
const modifying = ref(''), draft = reactive({}), review = ref(null), typedWords = ref(''), handOver = ref(null), problem = ref(''), taken = ref('')
const sending = ref('')          // 'review' or 'confirm'
let asked = 0          // the number of the review that this page still wants; its own, so a cancel is never touched
// Confirmed changes of this account, by order. They outlive this component, so an answer that nobody saw is still here.
const keptPrefix = computed(() => `replace:${PAGE_ENVIRONMENT}:${props.account.account}:`)
const changed = computed(() => [...keptAnswers].filter(([key]) => key.startsWith(keptPrefix.value)).map(([key, value]) => ({ key, ...value })))
const inFlight = computed(() => sending.value === 'confirm' || changed.value.some(row => !row.answer))
const changing = ref => changed.value.some(row => row.key === keptPrefix.value + ref && !row.answer)
watch(inFlight, value => emit('busy', value), { immediate: true })
const receivedAt = ref(0), now = ref(Date.now())
const left = computed(() => review.value ? consentLeft(receivedAt.value, props.execution.consent_seconds, now.value) : 0)
const confirmable = computed(() => review.value?.can_confirm === true && !sending.value && left.value > 0 && typedMatches(typedWords.value, review.value.confirm_text))
const clock = setInterval(() => { if (review.value) now.value = Date.now() }, 250)

/** Any change to the fields ends the review, here at once and at the server as soon as it hears of it. */
function voidChange() {
  if (sending.value === 'confirm') return
  const open = review.value?.intent
  asked += 1
  review.value = handOver.value = null
  typedWords.value = problem.value = sending.value = ''
  if (open) postJson(orderPath(open, 'discard'), {}).catch(() => {})
}
watch(draft, voidChange, { deep: true, flush: 'sync' })
function closeChange() {
  if (sending.value === 'confirm') return
  voidChange()
  modifying.value = taken.value = ''
}
function openChange(row) {
  if (sending.value === 'confirm') return
  const again = modifying.value === row.ref
  closeChange()
  if (again) return
  asking.value = ''
  answer.value = null
  Object.assign(draft, modifyDraft(row))
  modifying.value = row.ref
}
async function reviewChange(row, handWords) {
  if (sending.value) return
  voidChange()
  taken.value = ''
  answer.value = null
  const { error, body } = modifyBody(row, draft)
  if (error) { problem.value = error; return }
  sending.value = 'review'
  const mine = asked, account = props.account.account
  const outcome = await queueAccountPrepare(account, { path: liveAccountPath(account, 'orders', row.ref, 'modify', 'prepare'), body: { ...body, hand_over: handWords }, stale: () => mine !== asked })
  if (!outcome) return
  const { result, cause } = outcome
  sending.value = ''
  if (result) {
    review.value = { ...result, side: String(row.side ?? '').toUpperCase(), asked: body.order_type }
    receivedAt.value = now.value = Date.now()
    taken.value = handOverNote(handWords, result)
    return
  }
  if (cause.status === 401) return emit('session-lost')
  handOver.value = handOverAsked(cause)
  if (handOver.value) return
  const failure = orderAnswer(cause)
  if (failure.kind === 'locked') answer.value = failure
  else problem.value = failure.kind === 'lost' ? `The review did not arrive, so nothing was changed. ${cause.message}` : failure.message
  taken.value = handOverNote(handWords, null, cause)
}
async function confirmChange() {
  if (!confirmable.value || inFlight.value) return
  const { intent, consent, confirm_text: wanted, order, side } = review.value, sent = wanted ? typedWords.value : null
  const account = props.account.account, key = keptPrefix.value + modifying.value
  const label = `${side} ${order.quantity} ${contractLabel(order.instrument ?? '')}`
  sending.value = 'confirm'
  keptAnswers.set(key, { label })          // it is being sent
  let outcome
  await untilAnswered(async () => {
    try {
      outcome = { kind: 'order', order: await postJson(orderPath(intent, 'confirm'), { consent, typed: sent }) }
    } catch (cause) {
      const failure = orderAnswer(cause)
      if (cause.status === 401) emit('session-lost')
      // No answer. Discarding ends the change if it was not sent, and otherwise returns what became of it.
      else if (failure.kind === 'lost') await postJson(orderPath(intent, 'discard'), {}).then(order => { outcome = { kind: 'order', order } }, () => { outcome = failure })
      else outcome = failure.kind === 'refused' ? { ...failure, unsent: true } : failure
    }
  })
  const kept = keepsAnswer(outcome)
  if (kept) keptAnswers.set(key, { label, answer: outcome })
  else keptAnswers.delete(key)
  if (account !== props.account.account) return
  review.value = null          // it was confirmed, so nothing of it is left to discard
  sending.value = ''
  closeChange()
  answer.value = kept ? null : outcome
  emit('changed')
}
watch(() => props.account.account, () => {
  if (sending.value === 'confirm') { review.value = null; sending.value = '' }          // its answer is kept under its own account
  closeChange()
  answer.value = null
})

/** "limit $180.00", "market" or "stop limit · stop $180.00 · limit $179.00". */
const typed = row => /^(limit|stop)$/i.test(row.order_type ?? '') && prices(row) !== '—' ? prices(row) : [words(row.order_type), prices(row)].filter(item => item !== '—').join(' · ')
const fills = (filled, quantity, price) => `${quantityText(filled)} of ${quantityText(quantity)}${price ? ' at ' + priceText(price) : ''}`
async function cancel(row) {
  if (busy.value) return
  busy.value = row.ref
  answer.value = null
  await scope.run(() => postJson(liveAccountPath(props.account.account, 'orders', row.ref, 'cancel'), {}), result => {
    answer.value = { kind: 'done', title: 'Cancel requested', ...result }
    emit('changed')
  }, cause => {
    if (cause.status === 401) return emit('session-lost')
    answer.value = orderAnswer(cause)
    if (answer.value.kind === 'lost') emit('changed')
  })
  busy.value = asking.value = ''
}
onBeforeUnmount(() => { clearInterval(clock); voidChange(); scope.dispose() })
</script>

<template>
  <div class="live-orders" data-testid="live-orders">
    <div class="live-sub"><h3>Open orders <ExplainButton term="protective order" section="LIVE orders" /></h3>
      <span><small>{{ loading ? 'Reading the broker…' : view ? (view.old ? 'Old · as of ' + asOfText(view.old) : (view.read ? 'As of ' : 'Could not be read · ') + asOfText(view.as_of)) : '' }}</small>
        <button type="button" class="quiet" :disabled="loading" @click="answer = null; $emit('refresh')">Refresh orders</button></span></div>
    <p v-if="error" class="live-message" role="alert">{{ error }}</p>
    <p v-if="view && !view.read" class="live-message">The broker’s orders could not be read, so {{ view.old ? 'the list below is old, from ' + asOfText(view.old) + '. Orders may have changed since' : 'open orders are not known' }}. {{ view.message }}</p>
    <div v-if="view?.unresolved" class="live-message" data-testid="live-unresolved"><strong>{{ view.unresolved === 1 ? 'One order has' : view.unresolved + ' orders have' }} an unknown outcome.</strong>
      New buy orders are blocked until you resolve {{ view.unresolved === 1 ? 'it' : 'them' }}. Do not send {{ view.unresolved === 1 ? 'it' : 'them' }} again.
      <button type="button" class="quiet" :aria-expanded="resolving" @click="resolving = !resolving">{{ resolving ? 'Close' : 'Resolve' }}</button></div>
    <LiveReconcile v-if="resolving" :account="account" @changed="$emit('changed')" @session-lost="$emit('session-lost')" />
    <p v-if="view?.read && !view.open.length" class="live-empty">No open orders at the broker.</p>
    <p v-if="blocked && view?.open.length" class="live-hint live-blocked" data-testid="live-cancel-note">{{ blocked }}</p>
    <div v-if="view?.open.length" class="table-scroll"><table class="live-table live-open" data-testid="live-open-orders">
      <thead><tr><th scope="col">Order</th><th scope="col">Purpose</th><th scope="col">Type</th><th scope="col">Filled</th><th scope="col">State</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead>
      <tbody><template v-for="(row, index) in view.open" :key="row.ref ?? index">
        <tr :data-role="row.role"><th scope="row" :title="row.symbol || ''">{{ describeOrder(row) }} {{ what(row) }}<small>{{ row.intent ? 'Sent from Bullward' : 'Entered at the broker' }}</small><small v-if="row.entered_at">{{ asOfText(row.entered_at) }}</small></th>
          <td><span class="live-chip" :data-tone="row.protective ? 'good' : row.role === 'unclear' ? 'warn' : ''">{{ roleText(row) }}</span></td><td>{{ typed(row) }}</td>
          <td>{{ fills(row.filled, row.quantity, row.average_fill_price) }}</td>
          <td>{{ words(row.raw_status) }}<span v-if="row.outcome === 'uncertain'" class="live-chip" data-tone="warn">Check at broker</span></td>
          <td><button v-if="row.ref && account.provider === 'schwab'" type="button" class="quiet" :disabled="!!busy || !!blocked" :title="blocked || null" :aria-expanded="asking === row.ref" @click="closeChange(); asking = asking === row.ref ? '' : row.ref">Cancel…</button>
            <button v-if="canModify(row, account)" type="button" class="quiet" :disabled="!!busy || inFlight" :aria-expanded="modifying === row.ref" data-testid="live-modify" @click="openChange(row)">Modify…</button></td></tr>
        <tr v-if="modifying && modifying === row.ref && canModify(row, account)"><td colspan="6" class="live-row-form"><div class="live-form" role="group" aria-label="Change the order" data-testid="live-modify-form">
          <p><strong>Change this order · real money.</strong> The broker replaces it with a new order, and part of the old one may fill first. The quantity is what has not filled.</p>
          <label>Quantity<input v-model="draft.quantity" inputmode="numeric" autocomplete="off" :disabled="!!sending"></label>
          <label>Order type<select v-model="draft.type" :disabled="!!sending"><option v-for="item in modifyTypes(row)" :key="item.id" :value="item.id">{{ item.label }}</option></select></label>
          <label v-if="draft.type === 'limit' || draft.type === 'stop_limit'">Limit price<input v-model="draft.limit" inputmode="decimal" autocomplete="off" :disabled="!!sending"></label>
          <label v-if="draft.type?.startsWith('stop')">Stop price<input v-model="draft.stop" inputmode="decimal" autocomplete="off" :disabled="!!sending"></label>
          <label v-if="modifyGtc(row, draft.type)">Time in force<select v-model="draft.tif" :disabled="!!sending"><option value="day">Day</option><option value="gtc">GTC</option></select></label>
          <button type="button" :disabled="!!sending" data-testid="live-modify-review" @click="reviewChange(row)">{{ sending === 'review' ? 'Checking…' : 'Review change' }}</button>
          <button type="button" :disabled="sending === 'confirm'" @click="closeChange">Keep the order</button>
          <p v-if="problem" class="live-message" role="alert">{{ problem }}</p>
          <LiveHandOver v-if="handOver" :asked="handOver" :busy="!!sending" action="Take it over and review" @repeat="said => reviewChange(row, said)" @close="handOver = null" />
          <p v-if="taken" class="live-hint" role="status">{{ taken }}</p>
          <div v-if="review" class="live-change" data-testid="live-modify-panel">
            <p><strong>{{ review.side }} {{ quantityText(String(review.order.quantity)) }} {{ what(row) }} · {{ typed(review.order) }} · {{ review.order.time_in_force === 'gtc' ? 'good till cancelled' : 'today only' }}</strong></p>
            <p v-if="review.description">{{ review.description }}</p>
            <p v-if="review.estimate">Estimated {{ review.side.startsWith('BUY') ? 'cost' : 'proceeds' }} {{ moneyText(review.estimate.total) }} · fees {{ moneyText(review.estimate.fees) }} · price used {{ priceText(review.estimate.price) }}</p>
            <p v-if="review.estimate?.note" class="live-hint">{{ review.estimate.note }}</p>
            <p v-for="line in review.warnings" :key="line" class="live-warning">{{ line }}</p>
            <p v-if="review.notice" class="live-hint">{{ review.notice }}</p>
            <p v-if="review.side.startsWith('BUY') && review.asked === 'market'" class="live-hint">{{ MARKET_BUY_NOTE }}</p>
            <ul class="live-gates" aria-label="Checks"><li v-for="gate in review.gates" :key="gate.code" :data-ok="gate.ok"><b>{{ gate.ok ? 'Pass' : 'Fail' }}</b> {{ gate.message }}</li></ul>
            <p v-if="!review.can_confirm" class="live-message">A check failed, so this change cannot be confirmed.</p>
            <template v-else>
              <div v-if="closedLocks(review.locks).length" class="live-answer" data-kind="locked"><strong>Live execution is locked</strong><ul><li v-for="line in closedLocks(review.locks)" :key="line">{{ line }}</li></ul></div>
              <label v-if="review.confirm_text">Type “{{ review.confirm_text }}” to confirm<input v-model="typedWords" autocomplete="off" spellcheck="false" :disabled="!!sending || !left" @keydown.enter.prevent></label>
              <p class="live-countdown" role="timer">{{ sending === 'confirm' ? 'This change is being sent.' : left ? 'This review ends in ' + countdownText(left) : 'This review has ended. Review the change again.' }}</p>
              <!-- Enter does not press it. -->
              <button type="button" class="live-danger" :disabled="!confirmable" data-testid="live-modify-confirm" @keydown.enter.prevent @click="confirmChange">{{ sending === 'confirm' ? 'Waiting for the answer…' : 'Confirm change' }}</button>
            </template>
          </div></div></td></tr>
        <tr v-if="asking && asking === row.ref"><td colspan="6" class="live-row-form"><div class="live-form" role="group" aria-label="Confirm cancelling the order">
          <p>{{ row.protective ? 'This order protects a position. Without it nothing sells the position when the price falls.' : 'Ask the broker to cancel this order? Part of it may fill first.' }}</p>
          <button type="button" class="primary-action" :disabled="!!busy" @click="cancel(row)">{{ busy ? 'Waiting for the broker…' : 'Cancel this order' }}</button><button type="button" :disabled="!!busy" @click="asking = ''">Keep it</button></div></td></tr>
      </template></tbody></table></div>
    <LiveAnswer v-if="answer" :answer="answer" />
    <div v-for="item in changed" :key="item.key" data-testid="live-modify-answer">
      <p v-if="!item.answer" class="live-message" role="status">The change of {{ item.label }} is being sent. Do not send it again.</p>
      <template v-else><p class="live-hint">Change of {{ item.label }}</p><LiveAnswer :answer="item.answer" />
        <button type="button" class="quiet" @click="keptAnswers.delete(item.key)">Close</button></template>
    </div>
    <p v-if="view?.read && !view.complete" class="live-message">The broker holds more orders than were read, so this list is incomplete.</p>

    <div v-if="unsettled.length" class="live-unsettled" data-testid="live-unsettled"><p v-for="row in unsettled" :key="row.id"><span class="live-chip" data-tone="warn">{{ orderState(row.state).label }}</span> {{ row.side.toUpperCase() }} {{ row.quantity }} {{ contractLabel(row.instrument) }} · {{ prices(row) }} · {{ asOfText(row.updated_at) }}{{ ' ' }}<small v-if="orderState(row.state).note">{{ orderState(row.state).note }}</small></p></div>
    <ShowMore v-if="view" class="live-more" storage-key="live-sent-orders" :label="'Sent from Bullward (' + sent.length + ')'">
      <p v-if="!sent.length">Bullward has sent no order for this account.</p>
      <div v-else class="table-scroll"><table class="live-table" data-testid="live-ledger">
        <thead><tr><th scope="col">Order</th><th scope="col">Type</th><th scope="col">Filled</th><th scope="col">State</th></tr></thead>
        <tbody><tr v-for="row in sent" :key="row.id"><th scope="row" :title="row.instrument">{{ describeOrder(row) }} {{ contractLabel(row.instrument) }}<small>{{ row.events.at(-1)?.reason }}</small><small>{{ asOfText(row.updated_at) }}</small></th>
          <td>{{ typed(row) }}</td><td>{{ fills(row.filled_quantity, row.quantity, row.average_price) }}</td>
          <td><span class="live-chip" :data-tone="orderState(row.state).tone">{{ orderState(row.state).label }}</span></td></tr></tbody></table></div>
    </ShowMore>
    <ShowMore v-if="view?.recent.length" class="live-more" storage-key="live-recent-orders" :label="'Recent orders at the broker (' + view.recent.length + ')'">
      <div class="table-scroll"><table class="live-table">
        <thead><tr><th scope="col">Order</th><th scope="col">Type</th><th scope="col">Filled</th><th scope="col">State</th></tr></thead>
        <tbody><tr v-for="(row, index) in view.recent" :key="row.ref ?? index"><th scope="row" :title="row.symbol || ''">{{ describeOrder(row) }} {{ what(row) }}<small v-if="row.entered_at">{{ asOfText(row.entered_at) }}</small></th><td>{{ typed(row) }}</td>
          <td>{{ fills(row.filled, row.quantity, row.average_fill_price) }}</td><td>{{ words(row.raw_status) }}<span v-if="row.outcome === 'uncertain'" class="live-chip" data-tone="warn">Check at broker</span></td></tr></tbody></table></div>
    </ShowMore>
  </div>
</template>

<style scoped>
.live-change { display:grid; gap:6px; flex:1 1 100%; padding:8px 0 0; border-top:1px solid var(--term-border); font-variant-numeric:tabular-nums; }
.live-change p, .live-change ul { margin:0; }
.live-change label { max-width:260px; }
.live-change > button { justify-self:start; min-height:32px; padding:4px 12px; }
.live-orders .live-form { white-space:normal; }
</style>
