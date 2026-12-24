<script setup>
// Webull has no sign-in page. A press here asks Webull for access, and the owner approves it in the Webull app on the phone.
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { postJson } from '../api'
import { createRequestScope } from '../environment'
import { LIVE_BROKERS_URL } from '../liveAccounts'

const ASK_MS = 5000
const props = defineProps({ again: Boolean, disabled: Boolean })      // again: signed in, but Webull refuses the login
const emit = defineEmits(['status', 'approved', 'session-lost'])
const scope = createRequestScope()
const status = ref(null), error = ref(''), asking = ref(false)
const waiting = computed(() => status.value?.state === 'waiting')
const left = computed(() => {
  const minutes = Math.ceil((status.value?.seconds_left ?? 0) / 60)
  return minutes > 1 ? `about ${minutes} minutes` : 'less than a minute'
})
let timer

function askLater() { clearTimeout(timer); timer = setTimeout(check, ASK_MS) }
function read(answer) {
  status.value = answer
  emit('status', answer)
  if (answer.state === 'waiting') askLater()
  if (answer.state === 'approved') emit('approved')
}
function failed(cause) {
  if (cause.status === 401) return emit('session-lost')
  // The workstation did not answer. What is open there goes on, so ask it again.
  if (cause.code === 'backend_unavailable' && (!status.value || waiting.value)) return askLater()
  error.value = cause.message
  if (!status.value) askLater()
  else if (waiting.value) read({ ...status.value, state: 'ended', message: '' })
}
const check = () => scope.run(() => postJson(`${LIVE_BROKERS_URL}/webull/sign-in/check`, {}), answer => { error.value = ''; read(answer) }, failed)
// Only a press may call this: each call can send a request to the owner's phone.
async function start() {
  if (asking.value || waiting.value || props.disabled) return
  asking.value = true
  error.value = ''
  scope.next()          // an older look at the state must not replace the answer to this press
  await scope.run(() => postJson(`${LIVE_BROKERS_URL}/webull/sign-in`, {}), read, failed)
  asking.value = false
}
onMounted(check)        // a sign-in that was open before a reload goes on; without one Webull is not asked
onBeforeUnmount(() => { clearTimeout(timer); scope.dispose() })
</script>

<template>
  <div class="webull-sign-in" data-testid="webull-sign-in">
    <p v-if="waiting" role="status">Approve the request in the Webull app on your phone, {{ left }} left:
      <strong>Menu → Messages → OpenAPI Notifications → Check Now → Authorize</strong>. This page goes on by itself. {{ status.message }}</p>
    <template v-else-if="status && (!status.signed_in || again)">
      <div class="env-gate-actions"><button type="button" class="primary-action" :disabled="asking || disabled" @click="start">{{ asking ? 'Asking Webull…' : 'Sign in to Webull' }}</button>
        <small>Webull sends a request to your phone. You have 5 minutes to approve it, so have the Webull app ready.</small></div>
      <p v-if="status.state === 'ended' && status.message" role="alert">{{ status.message }}</p>
    </template>
    <p v-if="error" role="alert">{{ error }}</p>
  </div>
</template>
