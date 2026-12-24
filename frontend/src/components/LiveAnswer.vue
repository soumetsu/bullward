<script setup>
// What came back from an order or control request. "Locked" is the normal answer while live execution is locked.
import { cancelOutcome, cancelRows, describeOrder, orderState } from '../liveOrders'
import { contractLabel } from '../contractLabel'
import { asOfText, quantityText } from '../liveAccounts'

defineProps({ answer: { type: Object, required: true } })       // locked, refused, lost, order or done (see liveOrders.js)
const last = order => order.events?.at(-1)?.reason ?? ''
</script>

<template>
  <div class="live-answer" :data-kind="answer.kind" role="status" data-testid="live-answer">
    <template v-if="answer.kind === 'locked'">
      <strong>{{ answer.message }}</strong>
      <ul><li v-for="line in answer.locks" :key="line">{{ line }}</li></ul>
      <p v-if="answer.normal">This is the normal state for now, not a fault.</p>
    </template>
    <template v-else-if="answer.kind === 'refused'">
      <strong v-if="answer.unsent">No order was sent.</strong>
      <component :is="answer.unsent ? 'p' : 'strong'">{{ answer.message }}</component>
      <ul v-if="answer.reasons.length"><li v-for="line in answer.reasons" :key="line">{{ line }}</li></ul>
      <p v-if="answer.unsent">Review the order again before you confirm it.</p>
    </template>
    <template v-else-if="answer.kind === 'lost'">
      <strong>{{ answer.title ?? 'No answer arrived. The request may have reached the broker.' }}</strong>
      <p>{{ answer.advice ?? 'Do not repeat it. Refresh the orders, and check at the broker.' }}{{ answer.message ? ` (${answer.message})` : '' }}</p>
    </template>
    <template v-else-if="answer.kind === 'order'">
      <strong>{{ answer.order.side.toUpperCase() }} {{ answer.order.quantity }} {{ contractLabel(answer.order.instrument) }} · {{ orderState(answer.order.state).label }}</strong>
      <p>{{ orderState(answer.order.state).note || last(answer.order) }}</p>
    </template>
    <template v-else>
      <strong v-if="answer.title">{{ answer.title }}</strong>
      <ul v-if="answer.lines?.length"><li v-for="line in answer.lines" :key="line">{{ line }}</li></ul>
      <ul v-if="answer.cancelled?.length">
        <li v-for="(row, index) in cancelRows(answer.cancelled)" :key="row.intent ?? row.ref ?? index" :data-ended="row.ended">{{ describeOrder(row) }} {{ contractLabel(row.symbol ?? '') }}: <b>{{ cancelOutcome(row) }}</b>{{ row.filled == null ? ', filled quantity not known' : ', ' + quantityText(row.filled) + ' filled' }}. {{ row.message }}</li>
      </ul>
      <template v-if="answer.open">
        <p v-if="!answer.read">The orders could not be read again, so what is still open is not known. {{ answer.message }}</p>
        <p v-else-if="!answer.open.length">The broker lists no open orders{{ answer.as_of ? ' as of ' + asOfText(answer.as_of) : '' }}.{{ answer.cancelled?.some(row => !row.ended) ? ' The orders above that did not end may still appear: check at the broker.' : '' }}</p>
        <template v-else><p>Still open at the broker{{ answer.as_of ? ' as of ' + asOfText(answer.as_of) : '' }}:</p>
          <ul><li v-for="row in answer.open" :key="row.ref">{{ describeOrder(row) }} {{ contractLabel(row.symbol ?? '') }}{{ row.protective ? ' · protects a position' : '' }}</li></ul></template>
        <p v-if="answer.read && !answer.complete">The broker holds more orders than were read.</p>
      </template>
      <template v-if="answer.holdings">
        <p v-if="!answer.positions_read">The positions could not be read, so what this account still holds is not known.</p>
        <p v-else>{{ answer.positions.length ? `Still held as of ${asOfText(answer.as_of)}: ${answer.positions.map(row => quantityText(row.quantity, 'an unstated quantity of') + ' ' + contractLabel(row.instrument)).join(', ')}. A sale can take a moment to show.` : `No long position is left as of ${asOfText(answer.as_of)}.` }}</p>
      </template>
    </template>
  </div>
</template>
