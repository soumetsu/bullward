<script setup>
// Connect a brokerage login for reading: sign in, connect, choose accounts, add them. Nothing here can place an order.
import { onBeforeUnmount, reactive, ref } from 'vue'
import { postJson } from '../api'
import { createRequestScope } from '../environment'
import {
  ACCOUNT_CLASSES, ACCOUNT_TYPES, LIVE_BROKERS_URL, PROVIDER_NAMES, asOfText, claimBody, connectBlock, connectionState,
  isConnected, loginProblem, loginSummary,
} from '../liveAccounts'
import { handOverAsked, handOverNote } from '../liveOrders'
import ExplainButton from './ExplainButton.vue'
import LiveHandOver from './LiveHandOver.vue'
import SchwabStatus from './SchwabStatus.vue'
import WebullSignIn from './WebullSignIn.vue'

const props = defineProps({ providers: { type: Array, required: true }, states: Array, disabled: Boolean })
const emit = defineEmits(['changed', 'reload', 'session-lost', 'busy'])
const scope = createRequestScope()
const found = reactive({}), picked = reactive({}), classes = reactive({}), errors = reactive({}), notes = reactive({})
const refused = reactive({})                 // the broker refused the saved sign-in at the last Connect
const busy = ref(''), asking = ref('')       // asking: "disconnect:schwab" or "release:webull"
const handOver = ref(null)                   // what a disconnect needs first: live automation's position taken over
const schwab = ref(null), webull = ref(null) // null until that sign-in was read

/** The newest answer about a login. The page's states come from its accounts, `found` from the last look at the login. */
function state(provider) {
  const seen = props.states?.find(item => item.provider === provider), looked = found[provider]
  const source = looked && !(seen && Date.parse(seen.as_of) > Date.parse(looked.as_of)) ? looked : seen
  if (!source) return null
  const shown = connectionState(source.state, { message: source.message })
  const mixed = source === seen || isConnected(source.state) ? loginSummary(seen) : null
  return { ...shown, ...mixed, message: mixed ? '' : shown.message, as_of: source.as_of, state: source.state }
}
const expired = provider => state(provider)?.state === 'auth_expired'
const block = item => connectBlock(item, item.provider === 'webull' ? webull.value : schwab.value)
function schwabRead(status) {
  // A second reading follows a sign-in, which may have made this profile the owner of the login.
  if (schwab.value) emit('reload')
  schwab.value = status
}

async function act(provider, step, work, done, words) {
  if (busy.value || props.disabled) return
  busy.value = provider + ':' + step
  errors[provider] = notes[provider] = ''
  emit('busy', true)
  await scope.run(work, result => { done(result); notes[provider] ||= handOverNote(words, result) }, cause => {
    if (cause.status === 401) return emit('session-lost')
    handOver.value = handOverAsked(cause)
    if (handOver.value) return
    const owned = props.providers.find(item => item.provider === provider)?.owned
    const problem = loginProblem(cause, { provider, step, owned })
    errors[provider] = problem.message
    notes[provider] = handOverNote(words, null, cause)
    if (notes[provider] && !problem.reload) emit('reload')
    if (!problem.reload) return
    delete found[provider]        // that list belongs to the earlier connection
    emit('reload')                // reads only: the owner presses again
  })
  busy.value = ''
  emit('busy', false)
}
function choose(provider, result) {
  found[provider] = result
  picked[provider] = {}
  classes[provider] = Object.fromEntries((result.accounts ?? []).map(item => [item.fingerprint, 'retirement']))
}
// Only the owner's press on Connect or Reconnect, or their approval on the phone, may call this, never a page load, refresh
// or retry: connecting resets the count of rejected Webull sign-ins that stops repeated failing logins against the shared key.
const connect = provider => act(provider, 'connect', () => postJson(`${LIVE_BROKERS_URL}/${provider}/connect`, {}), result => {
  refused[provider] = result.state === 'auth_expired'
  if (result.connected) choose(provider, result)
  else {
    delete found[provider]
    const { label, message } = connectionState(result.state, { message: result.message })
    errors[provider] = `Not connected · ${label}. ${message}`
  }
  emit('reload')
})
const approved = provider => { if (busy.value || props.disabled) notes[provider] = 'Signed in to Webull. Press Connect.'; else connect(provider) }
const discover = provider => act(provider, 'discover', () => postJson(`${LIVE_BROKERS_URL}/${provider}/discover`, {}), result => choose(provider, result))
const chosen = provider => claimBody(found[provider]?.accounts ?? [], picked[provider] ?? {}, classes[provider] ?? {})
function add(provider) {
  const body = chosen(provider)
  const taxable = new Set(body.accounts.filter(item => item.account_class === 'taxable').map(item => item.fingerprint))
  return act(provider, 'add', async () => {
    const added = await postJson(`${LIVE_BROKERS_URL}/${provider}/accounts`, body)
    // The accounts are saved now. A failed first read shows in their own state, so it must not look like a failed add.
    const problem = await postJson(`${LIVE_BROKERS_URL}/${provider}/refresh`, {}).then(() => '', cause => cause.status === 409 ? cause.message : '')
    return { ...added, problem }
  }, result => {
    const kept = result.accounts.filter(item => taxable.has(item.fingerprint) && item.account_class !== 'taxable').map(item => item.mask)
    errors[provider] = result.problem
    if (kept.length) notes[provider] = `${kept.join(', ')} was a retirement account here before and stays one. You can change that on the account.`
    delete found[provider]
    emit('reload')
  })
}
const disconnect = (provider, words) => act(provider, 'disconnect', () => postJson(`${LIVE_BROKERS_URL}/${provider}/disconnect`, { hand_over: words }), result => {
  asking.value = ''
  handOver.value = null
  delete found[provider]
  emit('changed', result)
}, words)
const release = provider => act(provider, 'release', () => postJson(`${LIVE_BROKERS_URL}/${provider}/release`, { confirm: true }), result => {
  asking.value = ''
  emit('changed', result)
})
const ask = what => { handOver.value = null; asking.value = asking.value === what ? '' : what }
onBeforeUnmount(() => { scope.dispose(); emit('busy', false) })
</script>

<template>
  <div class="live-connect" data-testid="live-connect">
    <p>Connecting lets Bullward read balances, positions and orders. It does not allow orders: those have locks of their own.</p>
    <article v-for="item in providers" :key="item.provider" class="live-provider" :data-provider="item.provider">
      <template v-for="{ provider, configured, connected, owned, available } in [item]" :key="provider">
        <div class="live-provider-head"><h3>{{ PROVIDER_NAMES[provider] }}</h3>
          <span v-if="!available" class="live-chip">{{ provider === 'webull' ? 'Held by another profile' : 'Connected under another profile' }}</span>
          <span v-else-if="!connected" class="live-chip">{{ configured ? 'Not connected' : 'Not configured' }}</span>
          <template v-else><span class="live-chip" :data-tone="state(provider)?.tone">{{ state(provider)?.label ?? 'No accounts added' }}</span>
            <ExplainButton term="connection state" section="LIVE accounts" /><small v-if="state(provider)">As of {{ asOfText(state(provider).as_of) }}</small></template>
        </div>
        <p v-if="!available">Only that profile can see its accounts. It has to {{ provider === 'webull' ? 'disconnect and release the login' : 'disconnect' }} before this one can connect.</p>
        <template v-else>
          <SchwabStatus v-if="provider === 'schwab' && configured" mode="compact" :sign-in-again="!owned || expired(provider)" @status="schwabRead" />
          <WebullSignIn v-if="provider === 'webull' && configured" :again="refused[provider] || (connected && expired(provider))" :disabled="!!busy || disabled" @status="webull = $event" @approved="approved(provider)" @session-lost="emit('session-lost')" />
          <p v-if="connected && state(provider)?.message && !isConnected(state(provider).state)">{{ state(provider).message }}</p>
          <p v-if="errors[provider]" role="alert">{{ errors[provider] }}</p>
          <p v-if="notes[provider]" role="status">{{ notes[provider] }}</p>
          <form v-if="connected && found[provider]?.accounts?.length" class="live-choices" data-testid="live-choices" @submit.prevent="add(provider)">
            <p>Choose the accounts to show in LIVE, and say which are taxable. Retirement accounts always stay read-only, also once live trading is unlocked. Brokers may report an IRA as cash or margin, so Bullward asks you. You can change it later.</p>
            <div v-for="choice in found[provider].accounts" :key="choice.fingerprint" class="live-choice">
              <label><input v-if="choice.linked" type="checkbox" checked disabled><input v-else v-model="picked[provider][choice.fingerprint]" type="checkbox" :disabled="!!busy || disabled">
                <span class="term-mono">{{ choice.mask }}</span> {{ ACCOUNT_TYPES[choice.account_type] ?? ACCOUNT_TYPES.unknown }}</label>
              <small v-if="choice.linked">Added</small>
              <small v-else-if="choice.account_type === 'ira'">Read-only</small>
              <select v-else-if="picked[provider][choice.fingerprint]" v-model="classes[provider][choice.fingerprint]" :aria-label="'Class of ' + choice.mask" :disabled="!!busy || disabled">
                <option v-for="(label, id) in ACCOUNT_CLASSES" :key="id" :value="id">{{ label }}</option></select>
            </div>
            <button class="primary-action" :disabled="!!busy || disabled || !chosen(provider).accounts.length">{{ busy === provider + ':add' ? 'Adding…' : 'Add selected accounts' }}</button>
          </form>
          <div class="env-gate-actions">
            <template v-if="provider !== 'webull' || !configured || webull?.signed_in">
            <button v-if="!connected || expired(provider)" type="button" class="primary-action" :disabled="!!busy || disabled || !!block(item)" @click="connect(provider)">{{ busy === provider + ':connect' ? 'Connecting…' : (connected ? 'Reconnect ' : 'Connect ') + PROVIDER_NAMES[provider] }}</button>
            <small v-if="(!connected || expired(provider)) && block(item)">{{ block(item) }}</small></template>
            <template v-if="connected">
              <button type="button" :disabled="!!busy || disabled" @click="discover(provider)">{{ busy === provider + ':discover' ? 'Looking…' : 'Choose accounts' }}</button>
              <button type="button" :disabled="!!busy || disabled" @click="ask('disconnect:' + provider)">Disconnect</button>
            </template>
            <button v-else-if="owned && provider === 'webull'" type="button" :disabled="!!busy || disabled" @click="ask('release:' + provider)">Release login</button>
          </div>
          <div v-if="connected && asking === 'disconnect:' + provider" class="live-form" role="group" :aria-label="'Confirm disconnecting ' + PROVIDER_NAMES[provider]">
            <p>Disconnect {{ PROVIDER_NAMES[provider] }}? Its accounts move to Archived and Bullward stops reading them.
              {{ provider === 'schwab' ? 'Schwab stays signed in, because Bullward’s market data uses the same sign-in.' : 'This profile keeps the login until you release it.' }}</p>
            <LiveHandOver v-if="handOver" :key="handOver.confirm_text" :asked="handOver" :busy="!!busy || disabled" action="Take it over and disconnect" @repeat="disconnect(provider, $event)" @close="ask('')" />
            <template v-else><button type="button" class="primary-action" :disabled="!!busy || disabled" @click="disconnect(provider)">Disconnect {{ PROVIDER_NAMES[provider] }}</button>
              <button type="button" @click="asking = ''">Keep connected</button></template>
          </div>
          <div v-if="!connected && owned && asking === 'release:' + provider" class="live-form" role="group" :aria-label="'Confirm releasing ' + PROVIDER_NAMES[provider]">
            <p>Release the {{ PROVIDER_NAMES[provider] }} login? Another profile on this workstation can then connect it and see its accounts. Your archived accounts stay with this profile.</p>
            <button type="button" class="primary-action" :disabled="!!busy || disabled" @click="release(provider)">Release {{ PROVIDER_NAMES[provider] }}</button>
            <button type="button" @click="asking = ''">Keep the login</button>
          </div>
        </template>
      </template>
    </article>
  </div>
</template>
