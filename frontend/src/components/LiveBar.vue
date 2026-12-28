<script setup>
// The bar on every LIVE page: these are real accounts, what the backend says about orders, and the kill switch for all accounts.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { KILL_MODE_NAMES, asOfText, automationNeeds, barStatus, killMode } from '../liveAccounts'
import { killFailure } from '../liveOrders'
import { alertsPermission, enableAlerts, haltPending, liveStatus, pullKill, readLiveStatus, resetLiveStatus } from '../liveStatus'
import { routeHref } from '../routes'
import LiveAnswer from './LiveAnswer.vue'
import LiveAutomationMade from './LiveAutomationMade.vue'

const READ_MS = 30_000
const props = defineProps({ ready: Boolean, profile: String })         // ready: the signed-in profile's own LIVE page
const emit = defineEmits(['session-lost'])
const status = computed(() => barStatus(liveStatus.view))
const needs = computed(() => automationNeeds(liveStatus.view))
const answers = computed(() => !liveStatus.kill ? [] : liveStatus.kill.items ?? [killFailure(liveStatus.kill.cause, status.value.kill)])
const lost = () => emit('session-lost')
const mode = computed(() => killMode(liveStatus.view))
const permission = ref(alertsPermission())
const askAlerts = async () => { permission.value = await enableAlerts() }

// Another tab can pull the switch as well, so a page that stays open keeps reading.
function due() {
  if (!props.ready || document.hidden || Date.now() - liveStatus.asked < READ_MS) return
  if (liveStatus.loading) liveStatus.error = 'The workstation did not answer.'
  readLiveStatus(lost)
}
watch([() => props.ready, () => props.profile], () => {
  resetLiveStatus(props.profile)
  if (props.ready) readLiveStatus(lost)
}, { immediate: true })
const timer = setInterval(due, 5000)
onMounted(() => document.addEventListener('visibilitychange', due))
onBeforeUnmount(() => { clearInterval(timer); document.removeEventListener('visibilitychange', due) })
</script>

<template>
  <div class="env-bar" data-testid="live-bar"><strong>LIVE · real accounts</strong>
    <b v-if="status.kill" class="env-kill" role="alert" data-testid="live-kill-on"><a :href="routeHref('accounts')" title="Release it on the Accounts page"><em class="env-wide">Kill switch on · </em><em class="env-narrow">Kill: </em>{{ KILL_MODE_NAMES[mode] }}</a></b>
    <span v-if="status.text" role="status">{{ status.text }}{{ liveStatus.error ? ' · old, from ' + asOfText(liveStatus.at) : '' }}</span>
    <button v-if="ready" type="button" :disabled="haltPending()" title="Halt all: stops every new buy and all automation, its sales too, and cancels the open buy orders" data-testid="live-kill" @click="pullKill(lost)">{{ haltPending() ? 'Stopping…' : mode === 'kill_new_risk' || liveStatus.pulling ? 'Halt all' : status.kill ? 'Pull it again' : 'Pull the kill switch' }}</button>
    <button v-if="ready && permission === 'default'" type="button" class="env-alerts" title="Show a browser notification when a LIVE danger alert appears" data-testid="live-enable-alerts" @click="askAlerts">Enable alerts</button>
  </div>
  <p v-if="needs" class="env-needs" role="alert" data-testid="live-bar-automation"><a :href="routeHref('live-automation')" :title="needs">{{ needs }}</a></p>
  <!-- What came of a kill from any button. It stays beside the sign-in page. -->
  <section v-if="answers.length" class="env-answers" aria-label="Kill switch" data-testid="live-kill-answer">
    <template v-for="(item, index) in answers" :key="index"><LiveAnswer :answer="item" />
      <LiveAutomationMade v-if="!index && status.kill" :rows="liveStatus.view.automation?.positions" killed :mode="mode" /></template>
    <button type="button" @click="liveStatus.kill = null">Close</button>
  </section>
</template>

<style>
#app .env-bar .env-kill { flex:none; padding:0 7px; border-radius:var(--term-radius); background:var(--term-surface); color:var(--term-neg); font:700 12px/20px var(--term-mono); }
#app .env-bar .env-kill a { color:inherit; }
#app .env-bar .env-kill em { font-style:normal; }
#app .env-bar .env-narrow { display:none; }
#app .env-bar button.env-alerts, [data-theme=dark] #app .env-bar button.env-alerts { background:transparent; color:var(--env-live-text); font-weight:600; }
#app .env-bar button, [data-theme=dark] #app .env-bar button { flex:none; min-height:22px; padding:0 9px; border:1px solid var(--env-live-text); border-radius:var(--term-radius); background:var(--term-sell); color:#fff; font-size:12px; font-weight:700; }
#app .env-bar button:hover:enabled { background:var(--term-sell); color:#fff; filter:brightness(1.12); }
#app .env-bar button:focus-visible { outline:2px solid var(--env-live-text); outline-offset:1px; }
#app .env-bar button:disabled { opacity:.7; }
#app .env-needs { position:sticky; top:30px; z-index:94; margin:0; border-bottom:1px solid var(--term-sell); background:var(--term-sell-soft); font-size:13px; line-height:28px; }
#app .env-needs a { display:block; overflow:hidden; padding:0 16px; color:var(--term-text); font-weight:700; text-align:center; text-overflow:ellipsis; white-space:nowrap; }
.env-answers { position:fixed; top:36px; left:50%; z-index:97; display:grid; gap:8px; width:min(560px, calc(100vw - 24px)); max-height:calc(100vh - 60px); overflow:auto; transform:translateX(-50%); padding:12px; border:1px solid var(--term-sell); border-radius:var(--term-radius); background:var(--term-surface); color:var(--term-text); box-shadow:0 6px 24px #0006; }
#app .env-answers > button { justify-self:start; padding:4px 12px; font-size:12.5px; }
@media (max-width:560px) {
  #app .env-needs a { padding:5px 12px; line-height:18px; text-align:left; white-space:normal; }
  #app .env-bar { gap:6px; padding:0 8px; }
  #app .env-bar strong { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  #app .env-bar .env-wide { display:none; }
  #app .env-bar .env-narrow { display:inline; }
  #app .env-bar .env-kill { padding:0 5px; font-size:11px; }
  #app .env-bar button, [data-theme=dark] #app .env-bar button { min-width:0; overflow:hidden; padding:0 6px; font-size:11px; white-space:nowrap; text-overflow:ellipsis; }
}
</style>
