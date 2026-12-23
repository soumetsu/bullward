<script setup>
// The orders of one LIVE account: what the broker lists after a fresh read, and what Bullward sent and recorded.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { postJson } from '../api'
import { contractLabel } from '../contractLabel'
import { createRequestScope } from '../environment'
import { asOfText, liveAccountPath, priceText, quantityText } from '../liveAccounts'
import { cancelBlock, describeOrder, orderAnswer, orderState, roleText } from '../liveOrders'
import ExplainButton from './ExplainButton.vue'
import LiveAnswer from './LiveAnswer.vue'
import LiveReconcile from './LiveReconcile.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ account: { type: Object, required: true }, execution: { type: Object, required: true }, view: Object, loading: Boolean, error: String })
const emit = defineEmits(['refresh', 'changed', 'session-lost'])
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
onBeforeUnmount(scope.dispose)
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
          <td><button v-if="row.ref && account.provider === 'schwab'" type="button" class="quiet" :disabled="!!busy || !!blocked" :title="blocked || null" :aria-expanded="asking === row.ref" @click="asking = asking === row.ref ? '' : row.ref">Cancel…</button></td></tr>
        <tr v-if="asking && asking === row.ref"><td colspan="6" class="live-row-form"><div class="live-form" role="group" aria-label="Confirm cancelling the order">
          <p>{{ row.protective ? 'This order protects a position. Without it nothing sells the position when the price falls.' : 'Ask the broker to cancel this order? Part of it may fill first.' }}</p>
          <button type="button" class="primary-action" :disabled="!!busy" @click="cancel(row)">{{ busy ? 'Waiting for the broker…' : 'Cancel this order' }}</button><button type="button" :disabled="!!busy" @click="asking = ''">Keep it</button></div></td></tr>
      </template></tbody></table></div>
    <LiveAnswer v-if="answer" :answer="answer" />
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
