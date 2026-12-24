<script setup>
// The limits of one account and its own lock. Activating it opens that lock only: the other locks stay as they are.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson, putJson } from '../api'
import { createRequestScope } from '../environment'
import { asOfText, liveAccountPath } from '../liveAccounts'
import { closedLocks, emptyLimits, handOverAsked, handOverNote, limitsBody, orderAnswer, typedMatches } from '../liveOrders'
import { readLiveStatus } from '../liveStatus'
import LiveHandOver from './LiveHandOver.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ account: { type: Object, required: true }, execution: { type: Object, required: true } })
const emit = defineEmits(['changed', 'session-lost'])
const scope = createRequestScope()
const start = () => emptyLimits(props.account, props.execution.suggested_limits)
const form = reactive(start().values)
const typed = ref(''), busy = ref(''), problem = ref(''), note = ref(''), taken = ref(''), asked = ref(null)          // asked: live automation's position comes first
const saved = computed(() => Boolean(props.account.limits))
const check = computed(() => limitsBody(form))
const changed = computed(() => !saved.value || JSON.stringify(check.value.body) !== JSON.stringify(limitsBody(props.account.limits).body))
const locks = computed(() => closedLocks(props.execution.locks))
watch(() => JSON.stringify(props.account.limits), () => Object.assign(form, start().values))
const FIELDS = [['max_order_notional', 'Largest order (USD)'], ['max_market_notional', 'Largest market order (USD)'], ['max_position_pct', 'Largest position (% of equity)'],
  ['max_open_orders', 'Open orders at once'], ['daily_loss_pct', 'Daily loss limit (%)']]

async function act(name, send, done, words) {
  if (busy.value) return
  busy.value = name
  problem.value = note.value = taken.value = ''
  await scope.run(() => send(words), result => { typed.value = ''; asked.value = null; note.value = done; taken.value = handOverNote(words, result); emit('changed', result) }, cause => {
    if (cause.status === 401) emit('session-lost')
    else if (handOverAsked(cause)) asked.value = { ...cause.detail, again: words => act(name, send, done, words) }
    else {
      asked.value = null
      problem.value = orderAnswer(cause).message
      taken.value = handOverNote(words, null, cause)
      if (taken.value) readLiveStatus(() => emit('session-lost'))
    }
  })
  busy.value = ''
}
const path = (...parts) => liveAccountPath(props.account.account, ...parts)
const save = () => act('save', hand_over => putJson(path('execution', 'limits'), { ...check.value.body, hand_over }), 'Limits saved.')
const activate = () => act('activate', () => postJson(path('execution', 'activate'), { typed: typed.value }), 'Account activated.')
const deactivate = () => act('deactivate', hand_over => postJson(path('execution', 'deactivate'), { hand_over }), 'Account switched off.')
watch(form, () => { asked.value = null })
onBeforeUnmount(scope.dispose)
</script>

<template>
  <ShowMore class="live-more live-activation" storage-key="live-activation" label="Limits and activation" data-testid="live-activation">
    <p v-if="!account.orders_available" class="live-message" data-testid="live-not-available"><strong>This account cannot be activated.</strong> {{ account.reason }}</p>
    <template v-else>
      <h4>Limits <span class="live-chip" :data-tone="saved ? '' : 'warn'" data-testid="live-limits-state">{{ saved ? (changed ? 'Not saved yet' : 'Saved') : 'Suggestions · not saved' }}</span></h4>
      <p>{{ saved ? 'A change switches the account off until you activate it again.' : 'These figures are only suggestions. No limit applies, and no buy order passes, until you save them.' }}</p>
      <div class="live-form" role="group" aria-label="Limits">
        <label v-for="[name, label] in FIELDS" :key="name">{{ label }}<input v-model="form[name]" inputmode="decimal" autocomplete="off" :disabled="!!busy"></label>
        <label class="live-check"><input v-model="form.options_allowed" type="checkbox" :disabled="!!busy"> Allow buying calls and puts</label>
        <button type="button" class="primary-action" :disabled="!!busy || !!check.error || !changed" @click="save">{{ busy === 'save' ? 'Saving…' : 'Save limits' }}</button>
        <p v-if="check.error">{{ check.error }}</p>
      </div>
      <h4>Activation <span class="live-chip" :data-tone="account.active ? 'warn' : ''">{{ account.active ? 'Activated' : 'Not activated' }}</span></h4>
      <div v-if="locks.length" class="live-answer" data-kind="locked" data-testid="live-activation-locked"><strong>Activating changes nothing yet</strong><p>No order can be sent while these locks are closed, activated or not:</p><ul><li v-for="line in locks" :key="line">{{ line }}</li></ul></div>
      <template v-if="account.active"><p>Activated {{ asOfText(account.activated_at) }}.{{ account.rearm_needed ? ' It cannot buy until you re-arm it under Emergency controls.' : '' }}</p>
        <button type="button" :disabled="!!busy" @click="deactivate">Switch this account off</button></template>
      <template v-else><p>{{ account.problem }} {{ changed ? 'Save the limits first.' : 'Bullward reads the balances, positions and orders first. They must all be readable.' }}</p>
        <div class="live-form" role="group" aria-label="Activate the account"><label>Type “{{ account.activation_text }}”<input v-model="typed" autocomplete="off" spellcheck="false" :disabled="!!busy || changed"></label>
          <button type="button" class="live-danger" :disabled="!!busy || changed || !typedMatches(typed, account.activation_text)" @keydown.enter.prevent @click="activate">{{ busy === 'activate' ? 'Checking the account…' : 'Activate for real orders' }}</button></div></template>
      <LiveHandOver v-if="asked" :asked="asked" :busy="!!busy" @repeat="asked.again" @close="asked = null" />
      <p v-if="taken" role="status" data-testid="live-taken-over">{{ taken }}</p>
      <p v-if="problem" class="live-message" role="alert">{{ problem }}</p>
      <p v-if="note" role="status">{{ note }}</p>
    </template>
  </ShowMore>
</template>
