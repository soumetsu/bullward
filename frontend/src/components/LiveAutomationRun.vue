<script setup>
// One live run: its state, what the owner has to know, the controls, and what it does. Every figure is the backend's.
import { computed, reactive, ref, watch } from 'vue'
import { postJson } from '../api'
import { asOfText, tone } from '../liveAccounts'
import {
  NOT_KNOWN, armBlocks, canStillFill, handOverText, levelText, lockText, lotPath, lotShares, lotState, modeChip, ofLimit, outcomeOf, pageAlerts, protection, resultText, riskText, runPath, runSentence, sharesText, soldOut, standing, takenOverNote,
} from '../liveAutomation'
import { easternTime, orderState, typedMatches } from '../liveOrders'
import { routeHref } from '../routes'
import ExplainButton from './ExplainButton.vue'
import LiveAutomationJobs from './LiveAutomationJobs.vue'
import LiveAutomationSetup from './LiveAutomationSetup.vue'
import ShowMore from './ShowMore.vue'

const SECTION = 'Live Automation'
const props = defineProps({
  run: { type: Object, required: true }, account: { type: Object, required: true }, page: { type: Object, required: true }, engine: Object,
  now: Number, old: Boolean, act: { type: Function, required: true }, busy: { type: Object, required: true },
})
defineEmits(['session-lost'])
const open = ref(''), typed = ref(''), told = ref(false), notice = ref(''), taking = ref(''), owner = ref('keep'), words = reactive({})          // words: typed at the alert of a position that was left behind, by its id; open: arm, stop or settings
const lot = computed(() => props.run.lot)
const alerts = computed(() => pageAlerts(props.run, props.engine))
const chip = computed(() => modeChip(props.run)), stands = computed(() => standing([props.run]))
const session = computed(() => props.page.session)
const blocks = computed(() => armBlocks({ run: props.run, session: session.value, now: props.now, old: props.old, typed: typed.value }))
const closed = computed(() => props.run.locks.filter(lock => lock.id !== 'arming' && lock.open !== true).length)
const exact = computed(() => props.run.locks.map(lockText).filter(lock => lock.exact))
const guard = computed(() => lot.value && protection(lot.value, props.old))
/** Then only the take-over is left to do, so it is not folded away. */
const last = computed(() => lot.value?.state === 'lost_track' || props.run.state === 'stopped')
const stale = row => props.old || row.last_known
const limitText = name => props.run.settings[name] == null ? NOT_KNOWN : props.run.settings[name] + '% of equity'
const show = name => { open.value = open.value === name ? '' : name; typed.value = ''; told.value = false; notice.value = ''; owner.value = 'keep' }

const send = (action, body = {}, options) => props.act(action, () => postJson(runPath(props.run.id, action), body), options)
async function arm() {
  told.value = true
  if (blocks.value.length || props.busy.arm) return
  if (await send('arm', { settings_hash: props.run.settings_hash, typed: typed.value })) show('')
}
function stop() {
  const mine = lot.value          // as it was when the owner decided
  return send('stop', { lot: mine ? owner.value : 'keep' }, { note: result => result.handed_over ? 'The run is stopped. ' + takenOverNote(mine ?? { symbol: result.handed_over.symbol }, result) : 'stopDone' })
}
function settle() {
  const mine = lot.value
  return props.act('settle', () => postJson(lotPath(mine.id, 'settle'), { typed: taking.value }), { note: result => takenOverNote(mine, result) })
}
const settleLeft = row => props.act('settle', () => postJson(lotPath(row.lot, 'settle'), { typed: words[row.lot] }), { note: `You look after ${row.symbol} now. The alert has ended, and nothing was sent.` })
async function save(request) { if (await props.act('save', request)) show('') }

// Words that were typed for other settings or another state, and a choice about another position, do not count.
watch([() => props.run.settings_hash, () => props.run.armed, () => props.run.state, () => props.run.can_arm], ([hash], [before]) => {
  if (typed.value) notice.value = `${hash === before ? 'The run' : 'The settings'} changed. Look at ${hash === before ? 'it' : 'them'} again before you arm the run.`
  typed.value = ''
  told.value = false
})
watch(() => lot.value?.id, () => { owner.value = 'keep'; taking.value = '' })
</script>

<template>
  <section class="term-shell auto-head" :aria-label="'Live run of ' + run.name" data-testid="live-run" :data-state="run.state">
    <div class="auto-top">
      <div><p class="auto-sentence" role="status" data-testid="live-run-sentence">{{ old ? 'Last known: ' : '' }}{{ runSentence(run) }}</p>
        <span class="live-chip" :data-tone="chip.tone" data-testid="live-run-mode">{{ chip.label }}</span><ExplainButton term="observing" :section="SECTION" /></div>
      <div v-if="run.state !== 'stopped'" class="auto-buttons">
        <button v-if="run.state === 'paused'" type="button" :disabled="busy.resume" @click="send('resume')">{{ busy.resume ? 'Resuming…' : 'Resume' }}</button>
        <button v-else type="button" :disabled="busy.pause" :title="stands.buys" @click="send('pause')">{{ busy.pause ? 'Pausing…' : 'Pause' }}</button>
        <button type="button" :aria-expanded="open === 'stop'" @click="show('stop')">Stop…</button>
        <button v-if="run.armed" type="button" :disabled="busy.disarm" :title="stands.buys" @click="send('disarm')">{{ busy.disarm ? 'Ending…' : 'End the arming' }}</button>
        <button v-else type="button" :aria-expanded="open === 'arm'" @click="show('arm')">Arm…</button>
        <button type="button" :aria-expanded="open === 'settings'" @click="show('settings')">Settings…</button>
      </div>
    </div>
    <ul v-if="alerts.length" class="auto-alerts" data-testid="live-run-alerts"><li v-for="(alert, index) in alerts" :key="alert.left?.lot ?? index" :data-level="alert.level" :role="alert.level === 'info' ? null : 'alert'">{{ alert.text }}<small v-if="alert.action">{{ alert.action }}</small>
      <div v-if="alert.left" class="auto-settle" role="group" :aria-label="'End the alert for ' + alert.left.symbol" data-testid="live-left-behind"><label class="term-field">Type “{{ alert.left.hand_over_text }}” when you look after it<input v-model="words[alert.left.lot]" autocomplete="off" spellcheck="false" :disabled="busy.settle" @keydown.enter.prevent></label>
        <button type="button" :disabled="busy.settle || !alert.left.hand_over_text || !typedMatches(words[alert.left.lot] ?? '', alert.left.hand_over_text)" @keydown.enter.prevent @click="settleLeft(alert.left)">{{ busy.settle ? 'Waiting for the answer…' : 'End this alert' }}</button></div></li></ul>

    <div v-if="open === 'stop'" class="auto-panel" role="group" aria-label="Stop the run" data-testid="live-run-stop">
      <h3>Stop this run?</h3>
      <p v-if="lot?.state === 'lost_track'">It buys nothing more and sells nothing. Automation already lost track of the position in {{ lot.symbol }}: take it over below.</p>
      <template v-else-if="lot">
        <p>It buys nothing more. <template v-if="soldOut(lot)">It holds no {{ lot.symbol }} now. {{ lot.can_still_fill ? canStillFill(lot) + ' ' : '' }}What should happen with this position?</template><template v-else>What should happen with the {{ sharesText(lotShares(lot)) }} {{ lot.symbol }}?</template> Neither choice sells anything now.</p>
        <fieldset><label><input v-model="owner" type="radio" value="keep"><span><strong>Automation keeps managing it</strong><br>{{ run.can_sell === true ? 'It sells by its rules, at the latest before the close.' : 'It cannot sell now: the messages above say why. Only a stop that rests at Schwab still works.' }}</span></label>
          <label><input v-model="owner" type="radio" value="hand_over"><span><strong>I take it over</strong><br>Automation sends nothing more for it, and you decide when to sell. {{ handOverText(lot, old) }}</span></label></fieldset>
      </template>
      <p v-else>It decides nothing more. It holds no position, and nothing is sold.</p>
      <div class="auto-buttons"><button type="button" class="live-danger" :disabled="busy.stop" @click="stop">{{ busy.stop ? 'Stopping…' : 'Stop the run' }}</button><button type="button" :disabled="busy.stop" @click="show('')">Keep it</button></div>
    </div>

    <div v-if="open === 'arm' && !run.armed" class="auto-panel" role="group" aria-label="Arm the run" data-testid="live-run-arm">
      <h3>Arm for one session <ExplainButton term="arming" :section="SECTION" /></h3>
      <p>An armed run sends orders with real money. It lasts until {{ asOfText(session.close) }}, and ends earlier with a restart, a pause, a change of the settings or the kill switch.
        It buys from {{ easternTime(session.buys_from) }} to {{ easternTime(session.buys_until) }}, and sells what it holds at {{ easternTime(session.flatten_at) }}.</p>
      <ul class="auto-locks" aria-label="Locks" data-testid="live-run-locks"><li v-for="lock in run.locks" :key="lock.id" :data-lock="lock.id" :data-open="lock.open === true"><span class="live-chip" :data-tone="lock.open === true ? 'good' : ''">{{ lock.open === true ? 'Open' : 'Closed' }}</span>
        <div>{{ lockText(lock).name }}<small v-if="lock.open !== true">{{ lockText(lock).why }}</small></div></li></ul>
      <ShowMore v-if="exact.length" storage-key="live-automation-locks" label="Exact settings" advanced><ul class="auto-locks"><li v-for="lock in exact" :key="lock.name" class="auto-exact">{{ lock.name }}: {{ lock.exact }}</li></ul></ShowMore>
      <p><small>The limits, the activation, the re-arm and the kill switch are on the <a :href="routeHref('accounts')">Accounts page</a>.</small></p>
      <label v-if="run.arm_text" class="term-field">Type “{{ run.arm_text }}”<input v-model="typed" autocomplete="off" spellcheck="false" :disabled="busy.arm" @keydown.enter.prevent></label>
      <p v-if="notice" class="live-message" role="status">{{ notice }}</p>
      <!-- It can always be pressed, and says what is missing. Enter does not press it. -->
      <div class="auto-buttons"><button type="button" class="auto-arm" :aria-disabled="blocks.length ? 'true' : null" :disabled="busy.arm" data-testid="live-run-arm-now" @keydown.enter.prevent @click="arm">{{ busy.arm ? 'Arming…' : 'Arm with real money' }}</button><button type="button" :disabled="busy.arm" @click="show('')">Close</button></div>
      <p v-if="told && blocks.length" class="live-message" role="status" data-testid="live-run-arm-why"><strong>Not armed. Nothing was sent.</strong> {{ closed > 1 && !old ? `${closed} locks are closed. The first is ` : '' }}{{ blocks[0] }}</p>
    </div>
    <LiveAutomationSetup v-if="open === 'settings'" class="auto-panel" :account="account" :page="page" :run="run" :old="old" :busy="!!busy.save" @save="save" @close="show('')" @session-lost="$emit('session-lost')" />
  </section>

  <section v-if="lot" class="term-shell" aria-label="Open position" data-testid="live-lot">
    <div class="live-sub"><h3>Position: {{ lot.symbol }}</h3><span class="live-chip" :data-tone="lot.state === 'lost_track' ? 'bad' : ''">{{ lotState(lot.state) }}</span></div>
    <div class="auto-lot">
      <p class="auto-protection" :data-tone="guard.tone" data-testid="live-lot-protection">{{ guard.text }} <ExplainButton term="software stop" :section="SECTION" /></p>
      <dl class="live-figures"><div><dt>{{ lotShares(lot) === lot.remaining ? 'Shares' : 'Shares ordered' }}</dt><dd>{{ sharesText(lotShares(lot)) }}</dd><small v-if="lot.can_still_fill && lotShares(lot) === lot.remaining" data-testid="live-lot-can-fill">of {{ sharesText(lot.ordered) }} ordered. {{ canStillFill(lot) }}</small></div><div><dt>Average price</dt><dd>{{ levelText(lot.average_price) }}</dd></div>
        <div><dt>Software stop</dt><dd>{{ levelText(lot.software_stop) }}</dd></div><div><dt>Target</dt><dd>{{ lot.target == null ? 'None' : levelText(lot.target) }}</dd></div></dl>
      <p v-if="lot.opened_at"><small>Bought {{ asOfText(lot.opened_at) }}.</small></p>
    </div>
    <div class="table-scroll auto-stack"><table class="live-table" data-testid="live-lot-orders"><thead><tr><th scope="col">Order</th><th scope="col">Quantity</th><th scope="col">Filled</th><th scope="col">Price</th><th scope="col">State</th></tr></thead>
      <tbody><tr v-for="row in lot.orders" :key="row.intent"><th scope="row">{{ row.purpose }}<small :title="row.sent_at ? asOfText(row.sent_at) : null">{{ row.sent_at ? easternTime(row.sent_at) : 'Not sent' }}</small></th><td data-label="Quantity">{{ sharesText(row.quantity) }}</td><td data-label="Filled">{{ sharesText(row.filled) }}<template v-if="row.average_price"> at {{ levelText(row.average_price) }}</template></td>
        <td data-label="Price">{{ row.order_type === 'market' ? 'Market' : levelText(row.price) }}</td><td class="auto-main"><small v-if="stale(row)">Last known </small><span class="live-chip" :data-tone="stale(row) ? '' : orderState(row.state).tone" :title="row.last || null">{{ orderState(row.state).label }}</span></td></tr></tbody></table></div>
    <component :is="last ? 'div' : ShowMore" class="live-more" v-bind="last ? {} : { storageKey: 'live-automation-take-over', label: 'Take this position over' }">
      <div class="auto-panel" role="group" aria-label="Take this position over" data-testid="live-lot-settle">
        <h3 v-if="last">Take this position over</h3>
        <p>Automation then sends nothing more for it. Nothing is sold. {{ handOverText(lot, old) }} <ExplainButton term="hand-over" :section="SECTION" /></p>
        <label class="term-field">Type “{{ lot.hand_over_text }}”<input v-model="taking" autocomplete="off" spellcheck="false" :disabled="busy.settle" @keydown.enter.prevent></label>
        <div class="auto-buttons"><button type="button" class="live-danger" :disabled="busy.settle || !lot.hand_over_text || !typedMatches(taking, lot.hand_over_text)" @keydown.enter.prevent @click="settle">{{ busy.settle ? 'Waiting for the answer…' : 'Take over ' + lot.symbol }}</button></div>
      </div>
    </component>
  </section>

  <section v-if="run.state !== 'stopped'" class="term-shell" aria-label="Tickers" data-testid="live-run-tickers">
    <div class="live-sub"><h3>Tickers <ExplainButton term="evidence bar" :section="SECTION" /></h3></div>
    <ul class="auto-rows"><li v-for="row in run.tickers" :key="row.symbol" :data-symbol="row.symbol"><b>{{ row.symbol }} <small>{{ row.interval }}</small></b>
      <div><p><span class="live-chip" :data-tone="row.qualifies ? 'good' : ''">{{ row.qualifies ? 'Qualifies' : 'Does not qualify' }}</span> {{ row.qualifies ? row.strategy : row.reason }}</p>
        <p v-if="row.last"><small>{{ asOfText(row.last.ended_at) }} · {{ outcomeOf(row.last).label }}<template v-if="row.last.outcome !== 'ordered' && row.last.reason && row.last.reason !== row.reason">. {{ row.last.reason }}</template></small></p><p v-else><small>No decision yet.</small></p></div></li></ul>
  </section>

  <section v-if="run.state !== 'stopped' || lot" class="term-shell" aria-label="Today" data-testid="live-run-today">
    <div class="live-sub"><h3>Today</h3><small>{{ easternTime(session.buys_from) }} to {{ easternTime(session.buys_until) }} for buys</small></div>
    <dl class="live-figures">
      <div><dt>Buys</dt><dd>{{ ofLimit(run.today.entries, run.today.max_entries) }}</dd><small v-if="!run.armed && run.today.would_order.length">and {{ run.today.would_order.length }} it would have made</small></div>
      <div><dt>Closed result</dt><dd :data-trend="tone(run.today.realized)">{{ resultText(run.today.realized) }}</dd><small>{{ run.today.realized == null ? 'the result of a position is not known, ' : '' }}loss limit {{ limitText('loss_pct') }}</small></div>
      <div><dt>Losing trades in a row</dt><dd>{{ ofLimit(run.today.losing, run.today.max_losing) }}</dd></div>
      <div><dt>Risk per trade</dt><dd>{{ run.settings.risk_pct == null ? NOT_KNOWN : run.settings.risk_pct + '%' }}</dd><small>position at most {{ limitText('position_pct') }}</small></div>
    </dl>
    <div class="live-sub"><h3>Would have bought today</h3><small>Nothing was sent for these.</small></div>
    <p v-if="!run.today.would_order.length" class="live-empty">Nothing so far.</p>
    <div v-else class="table-scroll"><table class="live-table" data-testid="live-would"><thead><tr><th scope="col">Ticker</th><th scope="col">Quantity</th><th scope="col">Limit</th><th scope="col">Stop</th><th scope="col">Planned risk</th></tr></thead>
      <tbody><tr v-for="job in run.today.would_order" :key="job.id"><th scope="row">{{ job.symbol }}<small>{{ easternTime(job.ended_at) }}</small></th><td>{{ sharesText(job.order?.quantity) }}</td><td>{{ levelText(job.order?.limit) }}</td><td>{{ levelText(job.order?.stop) }}</td><td>{{ riskText(job.planned_risk) }}</td></tr></tbody></table></div>
    <template v-if="run.lots.length"><div class="live-sub"><h3>Last finished positions</h3></div>
      <div class="table-scroll auto-stack"><table class="live-table" data-testid="live-lots"><thead><tr><th scope="col">Position</th><th scope="col">Bought</th><th scope="col">Average price</th><th scope="col">Result</th><th scope="col">Ended by</th></tr></thead>
        <tbody><tr v-for="row in run.lots" :key="row.id"><th scope="row">{{ row.symbol }}<small>{{ asOfText(row.closed_at) }}</small></th><td data-label="Bought">{{ sharesText(row.bought) }}</td><td data-label="at">{{ levelText(row.average_price) }}</td><td class="auto-main" :data-trend="tone(row.realized)">{{ resultText(row.realized) }}</td><td data-label="Ended by:">{{ row.ended_by ?? row.exit_reason ?? (row.state === 'handed_over' ? 'you took it over' : NOT_KNOWN) }}</td></tr></tbody></table></div></template>
    <ShowMore class="live-more" storage-key="live-automation-jobs" label="All decisions"><template #default="{ open: shown }"><LiveAutomationJobs v-if="shown" :run="run.id" @session-lost="$emit('session-lost')" /></template></ShowMore>
    <ShowMore v-if="run.events.length" class="live-more" storage-key="live-automation-events" label="What changed">
      <ul class="auto-rows"><li v-for="(row, index) in run.events" :key="index"><small>{{ asOfText(row.at) }}</small><span>{{ row.cause }}</span></li></ul></ShowMore>
  </section>
</template>
