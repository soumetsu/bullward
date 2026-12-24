<script setup>
// One connected brokerage account, with its LIVE orders where the broker supports them. Each section has its own state and time; missing figures stay missing.
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { putJson, requestJson } from '../api'
import { contractLabel } from '../contractLabel'
import { createRequestScope } from '../environment'
import {
  PROVIDER_NAMES, accountTypeText, asOfText, brokerAccountPath, connectionState, hasAmount, isConnected, killOn, liveAccountPath, moneyText, priceText,
  quantityText, signedMoneyText, splitOrders, tone,
} from '../liveAccounts'
import { madeIn } from '../liveAutomation'
import { handOverAsked, handOverNote, orderAnswer } from '../liveOrders'
import { readLiveStatus } from '../liveStatus'
import ExplainButton from './ExplainButton.vue'
import LiveHandOver from './LiveHandOver.vue'
import LiveHistory from './LiveHistory.vue'
import LiveTrade from './LiveTrade.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({ account: { type: Object, required: true }, state: Object, tick: { type: Number, default: 0 }, execution: Object, session: String })
const emit = defineEmits(['session-lost', 'class-changed', 'busy', 'order-busy', 'execution'])
const SECTION = 'LIVE accounts'
const RECENT = 8
const scope = createRequestScope()
const sections = reactive({ balances: null, positions: null, orders: null })
// Only Schwab orders can be placed from here, and only there does this page show the fresh order list with its controls.
const trades = computed(() => active.value && props.account.provider === 'schwab')
const status = computed(() => props.execution?.accounts.find(item => item.account === props.account.id) ?? null)
const trade = ref(null)
const sellable = row => status.value?.orders_available && row.symbol && !row.legs?.length && hasAmount(row.long_quantity)
const access = computed(() => !trades.value || (status.value && !status.value.orders_available) ? 'Read-only' : !status.value ? '' : killOn(props.execution) ? 'Kill switch on' : props.execution.locked ? 'Orders locked' : !status.value.active ? 'Not activated' : status.value.rearm_needed ? 'Re-arm needed' : 'Orders on')
const history = ref(null), historyError = ref('')
const active = computed(() => props.account.status === 'active')
const connection = computed(() => connectionState(props.state?.state, { provider: props.account.provider, message: props.state?.message }))
const main = [['equity', 'Total'], ['cash', 'Cash'], ['buying_power', 'Buying power', 'buying power'], ['settled_cash', 'Settled cash', 'settled cash']]
const more = [['option_buying_power', 'Option buying power'], ['day_trading_buying_power', 'Day-trading buying power'], ['unsettled_cash', 'Unsettled cash']]
const read = name => isConnected(sections[name]?.state)
const figure = name => moneyText(sections.balances?.balances?.[name], read('balances') ? '—' : 'Unavailable')
const note = name => {
  const section = sections[name]
  if (!section) return 'Loading…'
  const { label, message } = connectionState(section.state, { provider: props.account.provider, message: section.message })
  return read(name) ? 'As of ' + asOfText(section.as_of) : `Unavailable · ${label}. ${message} (${asOfText(section.as_of)})`
}
const positions = computed(() => sections.positions?.positions ?? null)
// What automation made is marked in the list, and stands out more once the kill switch has stopped it.
const made = computed(() => props.execution?.automation?.positions)
const madeOf = row => madeIn(made.value, props.account.id, row.symbol)
const orders = computed(() => splitOrders(sections.orders?.orders))
const recentPages = computed(() => [orders.value.recent.slice(0, RECENT), orders.value.recent.slice(RECENT)].filter(page => page.length))
const name = row => row.symbol ? contractLabel(row.symbol) : row.legs?.length ? 'Multi-leg position' : 'Unknown'
const words = value => value ? String(value).toLowerCase().replaceAll('_', ' ') : '—'
const held = row => [row.long_quantity, row.short_quantity].map((value, i) => !hasAmount(value) ? '' : quantityText(value) + (i ? ' short' : ''))
  .filter(Boolean).join(' · ') || quantityText(row.long_quantity ?? row.short_quantity)

function load() {
  scope.next()
  if (active.value) {
    for (const section of Object.keys(sections)) {
      if (section === 'orders' && trades.value) continue
      scope.run(signal => requestJson(brokerAccountPath(props.account.fingerprint, section), { signal }), result => { sections[section] = result },
        cause => {
          if (cause.status === 401) emit('session-lost')
          else sections[section] = { state: 'unavailable', message: cause.message, as_of: null }
        })
    }
  }
  historyError.value = ''
  scope.run(signal => requestJson(liveAccountPath(props.account.id, 'valuations'), { signal }), result => { history.value = result.valuations },
    cause => { if (cause.status === 401) emit('session-lost'); else historyError.value = cause.message })
}
const asking = ref(false), saving = ref(false), ordering = ref(false), classError = ref(''), handOver = ref(null), taken = ref('')          // handOver: live automation's position comes first
const taxable = computed(() => props.account.account_class === 'taxable')
async function changeClass(words) {
  if (saving.value || ordering.value) return
  saving.value = true
  classError.value = taken.value = ''
  emit('busy', true)
  await scope.run(() => putJson(liveAccountPath(props.account.id, 'class'), { account_class: taxable.value ? 'retirement' : 'taxable', hand_over: words }),
    result => { asking.value = false; handOver.value = null; taken.value = handOverNote(words, result); emit('class-changed', result) },
    cause => {
      if (cause.status === 401) return emit('session-lost')
      handOver.value = handOverAsked(cause)
      if (handOver.value) return
      classError.value = orderAnswer(cause).message
      taken.value = handOverNote(words, null, cause)
      if (taken.value) readLiveStatus(() => emit('session-lost'))
    })
  saving.value = false
  emit('busy', false)
}
onMounted(load)
watch(() => props.tick, load)
onBeforeUnmount(() => { scope.dispose(); emit('busy', false) })
</script>

<template>
  <section class="term-shell" aria-labelledby="live-broker-title" data-testid="live-broker-account">
    <header class="term-header">
      <h2 id="live-broker-title">{{ account.name }}</h2>
      <div class="term-header-meta">
        <span class="live-chip">{{ PROVIDER_NAMES[account.provider] }} {{ account.mask }}</span>
        <span class="live-chip">{{ accountTypeText(account) }}</span>
        <span v-if="active" class="live-chip" :data-tone="connection.tone">{{ connection.label }}</span><span v-else class="live-chip">Archived</span>
        <ExplainButton v-if="active" term="connection state" :section="SECTION" />
        <span v-if="access" class="live-chip" :data-tone="{ 'Kill switch on': 'bad', 'Orders on': 'warn' }[access]" data-testid="live-access">{{ access }}</span>
        <button v-if="active" type="button" class="quiet" :disabled="saving || ordering" :aria-expanded="asking" @click="asking = !asking; handOver = null">Change class</button>
      </div>
    </header>
    <div v-if="active && asking" class="live-form" role="group" aria-label="Confirm the account class">
      <p v-if="taxable">Mark “{{ account.name }}” as a retirement account? It then stays read-only, also once live trading is unlocked.</p>
      <p v-else>Mark “{{ account.name }}” as taxable? Do this only if it is not an IRA, 401(k) or other retirement account. Live trading is off for every account now, but a taxable account can be used once it is unlocked. If the broker reports an IRA, the account goes back to retirement.</p>
      <p v-if="classError" role="alert">{{ classError }}</p>
      <button type="button" class="primary-action" :disabled="saving || ordering || !!handOver" @click="changeClass()">{{ taxable ? 'Mark as retirement' : 'Mark as taxable' }}</button><button type="button" :disabled="saving" @click="asking = false; handOver = null">Keep {{ taxable ? 'taxable' : 'retirement' }}</button>
      <LiveHandOver v-if="handOver" :key="handOver.confirm_text" :asked="handOver" :busy="saving || ordering" action="Take it over and change the class" @repeat="changeClass" @close="handOver = null" />
    </div>
    <p v-if="taken" class="live-message" role="status" data-testid="live-taken-over">{{ taken }}</p>
    <p v-if="!active" class="live-empty">This account is archived. Bullward no longer reads it; its saved daily totals are below.</p>
    <template v-else>
      <p v-if="connection.message && connection.tone !== 'good'" class="live-message">{{ connection.message }}</p>
      <dl class="live-figures">
        <div v-for="[key, label, term] in main" :key="key"><dt>{{ label }} <ExplainButton v-if="term" :term="term" :section="SECTION" /></dt><dd>{{ sections.balances ? figure(key) : '…' }}</dd></div>
      </dl>
      <p class="live-as-of">{{ note('balances') }}</p>
      <ShowMore class="live-more" storage-key="live-balances" label="More balances">
        <dl class="live-figures"><div v-for="[key, label] in more" :key="key"><dt>{{ label }}</dt><dd>{{ sections.balances ? figure(key) : '…' }}</dd></div></dl>
      </ShowMore>

      <div class="live-sub"><h3>Positions</h3><small>{{ note('positions') }}</small></div>
      <p v-if="sections.positions && read('positions') && !positions" class="live-empty">Unavailable. The broker did not state any positions.</p>
      <p v-else-if="positions && !positions.length" class="live-empty">No positions.</p>
      <div v-else-if="positions" class="table-scroll"><table class="live-table" data-testid="live-positions">
        <thead><tr><th scope="col">Position</th><th scope="col">Quantity</th><th scope="col">Average price</th><th scope="col">Market value</th><th scope="col">Day P&amp;L</th><th scope="col">Open P&amp;L</th><th v-if="status?.orders_available" scope="col"><span class="sr-only">Actions</span></th></tr></thead>
        <tbody><tr v-for="(row, index) in positions" :key="index" :data-made="madeOf(row) ? '' : null"><th scope="row" :title="row.symbol || ''">{{ name(row) }}<template v-for="mine in [madeOf(row)].filter(Boolean)" :key="mine.lot">&nbsp;<span class="live-chip" :data-tone="mine.automation && killOn(execution) ? 'bad' : 'warn'" :title="mine.text" data-testid="live-made-chip">{{ mine.automation ? killOn(execution) ? 'Automation stopped' : 'Automation' : 'Bought by automation' }} · {{ mine.quantity }}</span></template><small v-for="(leg, i) in row.legs" :key="i">{{ words(leg.side) }} {{ quantityText(leg.quantity) }} {{ leg.symbol ? contractLabel(leg.symbol) : words(leg.asset_type) }}</small></th>
          <td>{{ held(row) }}</td><td>{{ priceText(row.average_price) }}</td>
          <td>{{ moneyText(row.market_value) }}<small v-if="row.market_value != null && row.market_value_estimated" title="Quantity × last price. The broker states no value."> est.</small></td>
          <td :data-trend="tone(row.day_pnl)">{{ signedMoneyText(row.day_pnl) }}</td><td :data-trend="tone(row.open_pnl)">{{ signedMoneyText(row.open_pnl) }}</td><td v-if="status?.orders_available"><button v-if="sellable(row)" type="button" class="quiet" :aria-label="'Sell or protect ' + name(row)" @click="trade?.sell(row.symbol)">Sell…</button></td></tr></tbody>
      </table></div>
      <p v-if="positions?.length && made === null" class="live-message">Which of these positions automation made could not be read.</p>
      <p v-if="positions && !sections.positions.complete" class="live-message">The broker holds more positions than were read, so this list is incomplete.</p>

      <template v-if="!trades">
      <div class="live-sub"><h3>Open orders</h3><small>{{ note('orders') }}</small></div>
      <p v-if="sections.orders?.orders && !orders.open.length" class="live-empty">No open orders.</p>
      <template v-for="(page, index) in [orders.open, ...recentPages]" :key="index">
        <div v-if="index === 1" class="live-sub"><h3>Recent orders</h3></div>
        <component :is="index > 1 ? ShowMore : 'div'" v-if="page.length" :class="{ 'live-more': index > 1 }"
                   v-bind="index > 1 ? { storageKey: 'live-orders', label: page.length + ' older orders' } : {}">
          <div class="table-scroll"><table class="live-table">
            <thead><tr><th scope="col">Order</th><th scope="col">Side</th><th scope="col">Type</th><th scope="col">Quantity</th><th scope="col">Filled</th><th scope="col">Limit</th><th scope="col">Stop</th><th scope="col">Fill price</th><th scope="col">Status</th><th scope="col">Entered</th></tr></thead>
            <tbody><tr v-for="(row, i) in page" :key="row.ref ?? i"><th scope="row" :title="row.symbol || ''">{{ row.symbol ? contractLabel(row.symbol) : row.legs?.length ? 'Multi-leg order' : 'Unknown' }}<small v-for="(leg, n) in row.symbol ? [] : row.legs" :key="n">{{ words(leg.side) }} {{ quantityText(leg.quantity) }} {{ leg.symbol ? contractLabel(leg.symbol) : words(leg.asset_type) }}</small></th>
              <td>{{ words(row.side) }}</td><td>{{ words(row.order_type) }}</td><td>{{ quantityText(row.quantity) }}</td><td>{{ quantityText(row.filled) }}</td><td>{{ priceText(row.limit_price) }}</td><td>{{ priceText(row.stop_price) }}</td><td>{{ priceText(row.average_fill_price) }}</td>
              <td>{{ words(row.raw_status) }}<span v-if="row.outcome === 'uncertain'" class="live-chip" data-tone="warn" title="The report does not say clearly what was filled">Check at broker</span></td><td>{{ row.entered_at ? asOfText(row.entered_at) : '—' }}</td></tr></tbody>
          </table></div>
        </component>
      </template>
      <p v-if="sections.orders?.orders && !orders.recent.length" class="live-empty">No other recent orders.</p>
      <p v-if="sections.orders?.orders && !sections.orders.complete" class="live-message">The broker holds more orders than were read, so this list is incomplete.</p>
      </template>
    </template>
  </section>
  <LiveTrade v-if="trades && status" ref="trade" :account="status" :execution="execution" :session="session" :tick="tick" activation @changed="load" @busy="ordering = $event; $emit('order-busy', $event)"
             @execution="$emit('execution')" @session-lost="$emit('session-lost')" />
  <p v-else-if="trades" class="live-empty">{{ execution ? 'Checking this account’s orders…' : 'Orders are unavailable until the order locks can be read.' }}</p>
  <LiveHistory :rows="history" :error="historyError" broker />
</template>
