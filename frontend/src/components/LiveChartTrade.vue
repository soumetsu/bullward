<script setup>
// The LIVE ticket under the chart. The chart gives the ticker; the owner chooses the connected account.
import { computed, onMounted, ref } from 'vue'
import { liveAccountKey } from '../environment'
import { asOfText } from '../liveAccounts'
import { liveStatus, readLiveStatus } from '../liveStatus'
import { routeHref } from '../routes'
import LiveTrade from './LiveTrade.vue'

const props = defineProps({ profile: { type: String, required: true }, symbol: { type: String, required: true }, session: String })
const emit = defineEmits(['busy', 'session-lost'])
const chosen = ref(''), sending = ref(false)
const view = computed(() => liveStatus.view)
try { chosen.value = localStorage.getItem(liveAccountKey(props.profile)) ?? '' } catch { /* storage blocked */ }
const accounts = computed(() => (view.value?.accounts ?? []).filter(item => item.orders_available))
const account = computed(() => accounts.value.find(item => item.account === chosen.value) ?? accounts.value[0] ?? null)

const load = () => readLiveStatus(() => emit('session-lost'))
function busy(value) {
  sending.value = value
  emit('busy', value)
}
onMounted(load)
</script>

<template>
  <section class="live-chart-trade" aria-label="LIVE order for the chart's ticker" data-testid="live-chart-trade">
    <!-- Above the ticket, never instead of it: a sent order's answer and the emergency controls stay in reach. -->
    <p v-if="liveStatus.error" class="live-message" role="alert" data-testid="live-chart-error">{{ liveStatus.error }}{{ view ? ' The order locks and account status here are old, from ' + asOfText(liveStatus.at) + '.' : '' }} <button type="button" @click="load">Retry</button></p>
    <p v-if="view && !account" class="live-empty" data-testid="live-chart-no-account">No LIVE ticket: no connected account can place orders.
      <a :href="routeHref('accounts')">{{ view.accounts.length ? 'See why in Accounts' : 'Connect one in Accounts' }}</a></p>
    <template v-else-if="account">
      <label v-if="accounts.length > 1" class="live-chart-account">Account<select v-model="chosen" :disabled="sending"><option v-if="chosen !== account.account" :value="chosen" hidden>{{ account.name }}</option><option v-for="item in accounts" :key="item.account" :value="item.account">{{ item.name }}</option></select></label>
      <LiveTrade :key="account.account" :execution="view" :account="account" :symbol="symbol" :session="session" @busy="busy" @execution="load" @changed="load" @session-lost="$emit('session-lost')" />
    </template>
  </section>
</template>

<style>
.live-chart-trade { margin-top:16px; }
.live-chart-account { display:flex; align-items:center; gap:10px; font-size:13px; }
.live-chart-trade > .live-empty { border:1px solid var(--term-border); border-radius:var(--term-radius); padding:10px 12px; }
</style>
