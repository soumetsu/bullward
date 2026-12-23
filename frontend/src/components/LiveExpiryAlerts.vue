<script setup>
// Reminds of LIVE contracts that expire today, from the backend's own times. It never sells anything. Works only while a
// LIVE page is open.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { contractLabel } from '../contractLabel'
import { createRequestScope } from '../environment'
import { LIVE_EXECUTION_URL, liveAccountPath, quantityText } from '../liveAccounts'
import { EXPIRY_READ_MS, expiryAlerts, statedPositions } from '../liveOrders'

const props = defineProps({ session: String })
const emit = defineEmits(['session-lost'])
const scope = createRequestScope()
const expiring = ref({}), missed = ref({}), allMissed = ref(false), dismissed = ref([]), now = ref(Date.now())       // both by account id
const alerts = computed(() => expiryAlerts(Object.values(expiring.value).flat(), now.value, dismissed.value))
// Without a known session nothing is read for the accounts, and that is no reason to be silent.
const unread = computed(() => props.session && props.session !== 'RTH' ? [] : allMissed.value ? ['your accounts'] : Object.values(missed.value))
const ANSWER_MS = 30_000
const waiting = new Map()          // reads without an answer yet, with what to do when they take too long
let lastRead = 0

/** A failed read keeps the last list: a position that may still be open stays on the reminder. */
function read() {
  if (document.hidden) return
  lastRead = Date.now()
  scope.next()
  waiting.clear()
  waiting.set('', () => { allMissed.value = true })
  scope.run(signal => requestJson(LIVE_EXECUTION_URL, { signal }), execution => {
    waiting.delete('')
    allMissed.value = !props.session && execution.accounts.length > 0
    missed.value = Object.fromEntries(Object.entries(missed.value).filter(([id]) => execution.accounts.some(item => item.account === id)))
    if (props.session !== 'RTH') return
    for (const { account, name } of execution.accounts) {
      const failed = cause => {
        waiting.delete(account)
        if (cause.status === 401) emit('session-lost')
        if (cause.status !== 409) missed.value = { ...missed.value, [account]: name }         // 409: an account without orders here
      }
      waiting.set(account, () => failed({}))
      scope.run(signal => requestJson(liveAccountPath(account, 'orders'), { signal }), view => {
        if (!statedPositions(view)) return failed({})
        waiting.delete(account)
        const { [account]: _, ...rest } = missed.value
        missed.value = rest
        expiring.value = { ...expiring.value, [account]: view.expiring_today.map(row => ({ ...row, account, name })) }
      }, failed)
    }
  }, cause => { waiting.delete(''); allMissed.value = true; if (cause.status === 401) emit('session-lost') })
}
const due = () => {
  now.value = Date.now()
  if (now.value - lastRead >= ANSWER_MS) for (const miss of [...waiting.values()]) miss()          // an answer that still comes takes it back
  if (now.value - lastRead >= EXPIRY_READ_MS) read()
}
const timer = setInterval(due, 5000)
onMounted(() => { read(); document.addEventListener('visibilitychange', due) })
watch(() => props.session === 'RTH', open => { if (open) read() })
onBeforeUnmount(() => { clearInterval(timer); document.removeEventListener('visibilitychange', due); scope.dispose() })
</script>

<template>
  <aside class="live-expiry" aria-live="assertive" data-testid="live-expiry-alerts">
    <div v-for="item in alerts" :key="item.key" class="live-expiry-alert" role="alert">
      <strong>{{ item.late ? 'Past the time to close' : 'Close before ' + item.time }} · {{ contractLabel(item.instrument) }}</strong>
      <span>{{ quantityText(item.quantity) }} in {{ item.name }}, real money. {{ item.late ? `It should have been closed before ${item.time}. Close it now, or at the broker.` : 'It expires today and Bullward does not sell it for you.' }}</span>
      <button type="button" class="quiet" @click="dismissed.push(item.key)">Dismiss</button>
    </div>
    <p v-if="unread.length" class="live-expiry-alert" role="status">Could not check {{ unread.join(', ') }} for contracts that expire today. Check at the broker.</p>
  </aside>
</template>

<style>
.live-expiry { position:fixed; right:18px; bottom:calc(76px + max(22px, env(safe-area-inset-bottom))); z-index:98; display:grid; gap:8px; width:min(380px, calc(100vw - 36px)); }
#app .live-expiry-alert { display:grid; gap:6px; margin:0; padding:12px 14px; border:1px solid var(--term-border-strong); border-left:4px solid var(--env-live); border-radius:var(--term-radius); background:var(--term-surface); color:var(--term-text); font-size:13px; line-height:1.45; box-shadow:0 6px 24px #0006; }
#app .live-expiry-alert button { justify-self:start; padding:3px 10px; font-size:12px; }
</style>
