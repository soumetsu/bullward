<script setup>
// Orders whose outcome is unknown. The owner settles each one against a fresh read of the broker. Nothing is sent again.
import { onBeforeUnmount, reactive, ref } from 'vue'
import { postJson, requestJson } from '../api'
import { contractLabel, contractParts } from '../contractLabel'
import { createRequestScope } from '../environment'
import { amountError, asOfText, liveAccountPath, priceText, quantityText } from '../liveAccounts'
import { describeOrder, matchable, orderPath, typedMatches } from '../liveOrders'

const props = defineProps({ account: { type: Object, required: true } })
const emit = defineEmits(['changed', 'session-lost'])
const scope = createRequestScope()
const view = ref(null), error = ref(''), busy = ref(''), forms = reactive({})
const CHOICES = {
  matched: 'It is this order at the broker', not_placed: 'It was never placed',
  settled: 'It has ended, and I know how much was filled',
}
function failed(cause) {
  if (cause.status === 401) emit('session-lost')
  else error.value = cause.message
}
async function load() {
  scope.next()
  busy.value = 'load'
  error.value = ''
  if (await scope.run(signal => requestJson(liveAccountPath(props.account.account, 'reconcile'), { signal }), result => {
    view.value = result
    for (const row of result.unknown) forms[row.id] = { resolution: '', ref: '', filled: '', typed: '' }
  }, failed)) busy.value = ''
}
const ready = row => {
  const form = forms[row.id]
  if (!form?.resolution || !typedMatches(form.typed, row.confirm_text)) return false
  if (form.resolution === 'matched') return Boolean(form.ref)
  return form.resolution !== 'settled' || (!amountError(form.filled, { decimals: contractParts(row.instrument) ? 0 : 4 }) && Number(form.filled) <= row.quantity)
}
async function resolve(row) {
  if (busy.value || !ready(row)) return
  const { resolution, ref: order, filled, typed } = forms[row.id]
  busy.value = row.id
  error.value = ''
  let saved = false
  const applied = await scope.run(() => postJson(orderPath(row.id, 'resolve'), { resolution, typed, ...(resolution === 'matched' && { ref: order }),
    ...(resolution === 'settled' && { filled_quantity: filled.trim() }) }), () => { saved = true }, failed)
  if (!applied) return
  busy.value = ''
  if (saved) { emit('changed'); load() }
}
load()
onBeforeUnmount(scope.dispose)
</script>

<template>
  <section class="live-reconcile" aria-label="Resolve unknown orders" data-testid="live-reconcile">
    <p v-if="error" class="live-message" role="alert">{{ error }}</p>
    <p v-if="busy === 'load'" role="status">Reading the broker’s orders and positions…</p>
    <template v-if="view">
      <p v-if="!view.read || !view.complete" class="live-message">The broker’s complete order list is needed to resolve an order. {{ view.message }}</p>
      <article v-for="row in view.unknown" :key="row.id" class="live-form" role="group" :aria-label="row.confirm_text">
        <p><strong>{{ row.side.toUpperCase() }} {{ row.quantity }} {{ contractLabel(row.instrument) }}</strong> · {{ row.order_type.replace('_', ' ') }}{{ row.limit_price ? ' ' + priceText(row.limit_price) : '' }}{{ row.stop_price ? ' stop ' + priceText(row.stop_price) : '' }} · sent {{ asOfText(row.dispatched_at) }}. {{ row.events.at(-1)?.reason }}</p>
        <label>What happened?<select v-model="forms[row.id].resolution" :disabled="!!busy"><option value="">Choose…</option><option v-for="id in row.resolutions" :key="id" :value="id">{{ CHOICES[id] ?? id }}</option></select></label>
        <label v-if="forms[row.id].resolution === 'matched'">Order at the broker<select v-model="forms[row.id].ref" :disabled="!!busy"><option value="">{{ matchable(row, view).length ? 'Choose…' : 'No order fits' }}</option>
          <option v-for="order in matchable(row, view)" :key="order.ref" :value="order.ref">{{ describeOrder(order) }} · {{ (order.raw_status ?? '').toLowerCase() }} · {{ order.entered_at ? asOfText(order.entered_at) : 'time unknown' }}</option></select></label>
        <label v-if="forms[row.id].resolution === 'settled'">Filled quantity<input v-model="forms[row.id].filled" inputmode="decimal" autocomplete="off" :disabled="!!busy"></label>
        <label v-if="forms[row.id].resolution">Type “{{ row.confirm_text }}”<input v-model="forms[row.id].typed" autocomplete="off" spellcheck="false" :disabled="!!busy"></label>
        <button type="button" class="primary-action" :disabled="!!busy || !ready(row)" @click="resolve(row)">Resolve this order</button>
        <p v-if="forms[row.id].resolution === 'not_placed'">Check at the broker first. This is possible two minutes after sending, because an order can appear late.</p>
      </article>
      <p v-if="!view.unknown.length">No order is unknown any more.</p>
      <p>At the broker as of {{ asOfText(view.as_of) }}:</p>
      <ul>
        <li v-for="order in [...view.open, ...view.recent.slice(0, 10)]" :key="order.ref">{{ describeOrder(order) }} {{ contractLabel(order.symbol ?? '') }} · {{ (order.raw_status ?? 'status unknown').toLowerCase() }} · {{ order.entered_at ? asOfText(order.entered_at) : 'time unknown' }}{{ order.intent ? ' · already matched' : '' }}</li>
        <li v-for="(item, index) in view.holdings ?? []" :key="index">Holds {{ quantityText(item.long_quantity ?? item.short_quantity, 'an unstated quantity of') }} {{ contractLabel(item.symbol ?? '') }}</li>
      </ul>
      <p v-if="!view.holdings">The positions could not be read.</p>
      <button type="button" class="quiet" :disabled="!!busy" @click="load">Read again</button>
    </template>
  </section>
</template>
