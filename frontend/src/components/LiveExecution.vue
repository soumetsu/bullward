<script setup>
// Whether an order could leave this workstation, as the backend reports it, and the only place that releases the kill switch.
// It needs no account here, because the switch is one for all. No other lock is changed.
import { computed, ref, watch } from 'vue'
import { KILL_MODE_NAMES, asOfText, executionSummary, killMode, killOn } from '../liveAccounts'
import { accountRearm, orderAnswer, typedMatches } from '../liveOrders'
import { readLiveStatus, releaseKill } from '../liveStatus'
import LiveAutomationMade from './LiveAutomationMade.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ view: Object, loading: Boolean, error: String, at: Number })       // at: when `view` was read
const emit = defineEmits(['session-lost'])
const summary = computed(() => executionSummary(props.view))
const old = computed(() => Boolean(props.error && props.view))
const note = computed(() => !props.view ? props.error : props.view.locked === true ? 'You can prepare and review an order. Nothing can be sent.'
  : summary.value.tone === 'bad' ? killMode(props.view) === 'kill_new_risk' ? 'Stop new risk is on: no new buy order can be sent. Automated exits still run, and you can still sell.'
    : 'No new buy order can be sent, and automation has stopped. You can still sell.' : props.view.locked === false ? 'Confirmed orders use real money.' : '')
const killed = computed(() => killOn(props.view))
const mode = computed(() => killMode(props.view))
const made = computed(() => props.view?.automation?.positions)
const resumes = computed(() => made.value?.some(row => row.automation))
const typed = ref(''), busy = ref(false), released = ref(false), problem = ref('')
const lost = () => emit('session-lost')
async function release() {
  busy.value = true
  released.value = false
  problem.value = ''
  try {
    await releaseKill(typed.value, lost)
    typed.value = ''
    released.value = true
  } catch (cause) {
    if (cause.status === 401) lost()
    else {
      problem.value = orderAnswer(cause).kind === 'lost' ? `No answer arrived. If the switch still shows as on, release it again. (${cause.message})` : cause.message
      await readLiveStatus(lost)
    }
  }
  busy.value = false
}
watch(killed, on => { problem.value = ''; if (on) released.value = false })
/** What is true after a release, from the status that was read after it. */
const after = computed(() => {
  if (!released.value) return ''
  if (killed.value) return props.loading ? '' : props.error ? 'The release was accepted, but the status could not be read again.' : 'The kill switch is on again.'
  const names = props.view.accounts.filter(row => row.active && accountRearm(row, props.view.kill)).map(row => row.name)
  return 'The kill switch is released. ' + (names.length ? `Cannot buy until re-armed: ${names.join(', ')}.` : 'An account can buy once it is activated and re-armed.')
})
</script>

<template>
  <div class="live-execution" data-testid="live-execution">
    <p v-if="old" class="live-message" role="alert" data-testid="live-execution-old">{{ error }} The order locks and account status on this page are old, from {{ asOfText(at) }}.</p>
    <p><span class="live-chip" :data-tone="loading && !view ? '' : summary.tone">{{ loading && !view ? 'Checking the order locks…' : summary.label }}</span>
      <span v-if="mode" class="live-chip" data-tone="bad" data-testid="live-kill-mode">{{ KILL_MODE_NAMES[mode] }}</span> <span class="live-execution-note">{{ note }}</span></p>
    <div v-if="killed" class="term-shell live-form" role="group" aria-label="Release the kill switch" data-testid="live-release">
      <p>{{ view.kill.by_setting?.length ? view.kill.by_setting.join(' and ') + ' is set in the backend. Remove it there to release the kill switch.' : 'Releasing it is for every account. Each account also needs its own re-arm before it can buy.' }}{{ !resumes ? '' : mode === 'kill_new_risk' ? ' Automation still sells the positions it looks after by its rules, also while the switch is on. To keep one, take it over on Live Automation.' : ' Automation then sells the positions it still looks after by its rules again, at once and without a re-arm. To keep one, take it over first on Live Automation.' }}</p>
      <template v-if="!view.kill.by_setting?.length"><label>Type “{{ view.kill.rearm_text }}”<input v-model="typed" autocomplete="off" spellcheck="false" :disabled="busy"></label>
        <!-- Enter does not press it, like every other button after typed words. -->
        <button type="button" :disabled="busy || !view.kill.rearm_text || !typedMatches(typed, view.kill.rearm_text)" @keydown.enter.prevent @click="release">Release the kill switch</button></template>
      <p v-if="problem" role="alert">{{ problem }}</p>
    </div>
    <LiveAutomationMade v-if="killed" :rows="made" killed :mode="mode" />
    <p v-if="after" role="status" data-testid="live-released">{{ after }}</p>
    <ShowMore v-if="summary.rows.length" storage-key="live-locks" label="Order locks">
      <ul><li v-for="row in summary.rows" :key="row.name"><span class="live-chip" :data-tone="row.open ? 'warn' : ''">{{ row.open ? 'Open' : 'Closed' }}</span> {{ row.name }}<small v-if="row.detail"> {{ row.detail }}</small></li></ul>
      <p>An order needs every lock open, and its account activated. The first two are changed in the backend only.</p>
    </ShowMore>
  </div>
</template>
