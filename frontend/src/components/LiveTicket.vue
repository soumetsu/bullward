<script setup>
// The ticket of one LIVE account and one ticker. The page keys it by environment, account and ticker, so another choice
// starts an empty one. Nothing is sent before the review, and only a press on Confirm confirms: no Enter key, no shortcut.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { contractLabel, contractParts } from '../contractLabel'
import { PAGE_ENVIRONMENT, createRequestScope } from '../environment'
import { asOfText, liveAccountPath, moneyText, priceText, quantityText } from '../liveAccounts'
import {
  MARKET_BUY_NOTE, TIF_NAMES, closedLocks, consentLeft, countdownText, exitAdvice, gtcAllowed, handOverAsked, handOverNote, heldQuotePath, holdingText, holdingsFor, keepsAnswer, newTicket, orderAnswer, orderPath, orderTypes, saleNote, sessionReason, ticketBody, ticketKey, typedMatches, typedRule,
} from '../liveOrders'
import { keptAnswers, queueAccountPrepare, readLiveStatus, untilAnswered } from '../liveStatus'
import LiveAnswer from './LiveAnswer.vue'
import LiveContracts from './LiveContracts.vue'
import LiveHandOver from './LiveHandOver.vue'
import ShowMore from './ShowMore.vue'

const props = defineProps({
  account: { type: Object, required: true }, execution: { type: Object, required: true }, symbol: { type: String, required: true },
  positions: Array, positionsOld: String, session: String, preset: Object, epoch: { type: Number, default: 0 },
})
const emit = defineEmits(['busy', 'answered', 'session-lost'])
const quotes = createRequestScope()
let asked = 0          // the number of the review that this ticket still wants
const draft = reactive({ ...newTicket(props.symbol), ...props.preset })
const key = ticketKey(PAGE_ENVIRONMENT, props.account.account, props.symbol), kept = keptAnswers.get(key)
const review = ref(kept?.review ?? null), answer = ref(kept?.answer ?? null), typed = ref(''), busy = ref(kept && !kept.answer ? 'confirm' : ''), notice = ref(''), taken = ref(''), handOver = ref(null)          // handOver: live automation's position in this account comes first
const quote = ref(null), quoteError = ref('')
const receivedAt = ref(0), now = ref(Date.now())
const owned = computed(() => holdingsFor(props.positions, props.symbol))
const holding = computed({
  get: () => draft.kind === 'option' ? draft.contract : draft.symbol,
  set: value => Object.assign(draft, value === draft.symbol ? { kind: 'stock', contract: '' } : { kind: 'option', contract: value }),
})
const instrument = computed(() => draft.kind === 'option' ? draft.contract : draft.symbol)
const unit = computed(() => draft.kind === 'option' ? 'Contracts' : 'Shares')
const types = computed(() => orderTypes(draft.side, props.session))
const check = computed(() => ticketBody(draft, { session: props.session, positions: props.positions }))
const note = computed(() => saleNote(draft, props.positions))
const today = computed(() => draft.kind === 'option' && contractParts(draft.contract)?.days === 0)
const left = computed(() => review.value ? consentLeft(receivedAt.value, props.execution.consent_seconds, now.value) : 0)
const locks = computed(() => closedLocks(review.value?.locks))
const failedGates = computed(() => review.value?.gates.filter(gate => !gate.ok) ?? [])
const passedGates = computed(() => review.value?.gates.filter(gate => gate.ok) ?? [])
/** The order was sent, or may have been. The answer then stays, and nothing can be reviewed, until the owner presses New order. */
const held = computed(() => keepsAnswer(answer.value))
const advice = computed(() => exitAdvice(review.value?.side, answer.value ? answer.value.gates : review.value?.gates))
const ready = computed(() => review.value?.can_confirm === true && !answer.value && !busy.value && left.value > 0 && typedMatches(typed.value, review.value.confirm_text))
const buying = computed(() => draft.side === 'buy')
const lasting = computed(() => gtcAllowed(draft.side, draft.type))
const tif = computed(() => review.value?.order.time_in_force ?? review.value?.tif ?? 'day')
watch(busy, value => emit('busy', value === 'confirm'), { immediate: true })

/** Any change to the ticket ends its review, here at once and at the server as soon as it hears of it. */
function voidReview(reason = '') {
  if (busy.value === 'confirm' || held.value) return
  const open = review.value?.intent && !answer.value ? review.value.intent : null
  if (review.value) notice.value = reason
  asked += 1
  review.value = answer.value = handOver.value = null
  typed.value = ''
  busy.value = ''
  if (open) postJson(orderPath(open, 'discard'), {}).catch(() => {})        // it lapses by itself as well
}
watch(draft, () => voidReview('The ticket changed. Review it again.'), { deep: true, flush: 'sync' })
watch(() => props.epoch, () => voidReview('The account changed. Review the order again.'))

function newOrder() {
  keptAnswers.delete(key)
  review.value = answer.value = null
  typed.value = ''
  Object.assign(draft, { quantity: '', limit: '', stop: '', tif: 'day' })
}
function setSide(side) {
  if (busy.value || draft.side === side) return
  const first = owned.value[0]?.instrument ?? draft.symbol
  Object.assign(draft, { side, type: 'limit', quantity: '', limit: '', stop: '', tif: 'day', ...(side === 'sell' && first !== draft.symbol
    ? { kind: 'option', contract: first } : { kind: 'stock', contract: '' }) })
}
async function prepare(words) {
  if (busy.value || held.value || check.value.error) return
  voidReview()
  notice.value = taken.value = ''
  busy.value = 'review'
  const sent = check.value.body          // what this review was asked for
  const mine = asked, account = props.account.account
  const outcome = await queueAccountPrepare(account, { path: liveAccountPath(account, 'orders', 'prepare'), body: { ...sent, hand_over: words }, stale: () => mine !== asked })
  if (!outcome) return
  busy.value = ''
  const { result, cause } = outcome
  if (result) {
    review.value = { ...result, side: sent.side, asked: sent.order_type, tif: sent.time_in_force }
    receivedAt.value = now.value = Date.now()
    taken.value = handOverNote(words, result)
    return
  }
  if (cause.status === 401) return emit('session-lost')
  handOver.value = handOverAsked(cause)
  if (handOver.value) return
  const failure = orderAnswer(cause)
  notice.value = failure.kind === 'lost' ? `The review did not arrive. ${cause.message}` : failure.message        // nothing can have been sent
  taken.value = handOverNote(words, null, cause)
  if (taken.value) readLiveStatus(() => emit('session-lost'))
}
async function confirm() {
  if (!ready.value) return
  const asked = review.value, { intent, consent, confirm_text: wanted } = asked, words = wanted ? typed.value : null
  const tell = result => { keptAnswers.set(key, { review: asked, answer: result }); if (result && !keepsAnswer(result)) keptAnswers.delete(key) }
  tell(null)          // it is being sent
  await untilAnswered(async () => {
    try {
      tell({ kind: 'order', order: await postJson(orderPath(intent, 'confirm'), { consent, typed: words }) })
    } catch (cause) {
      const failure = orderAnswer(cause)
      if (cause.status === 401) { keptAnswers.delete(key); emit('session-lost') }
      // No answer. Discarding ends the order if it was not sent, and otherwise returns what became of it.
      else if (failure.kind === 'lost') await postJson(orderPath(intent, 'discard'), {}).then(order => tell({ kind: 'order', order }), () => tell(failure))
      else tell(failure.kind === 'refused' ? { ...failure, unsent: true } : failure)
    }
  })
}
/** What becomes of a sent order reaches the ticket that is on screen, also one that was opened again in the meantime. */
watch(() => keptAnswers.get(key), (sent, before) => {
  if (!sent) { if (!before.answer) busy.value = ''; return }
  review.value = sent.review
  answer.value = sent.answer
  busy.value = sent.answer ? '' : 'confirm'
  // A refusal comes from a newer read than the one on screen, so what is held, free and open is read again too.
  if (['order', 'lost', 'refused'].includes(sent.answer?.kind)) emit('answered')
}, { flush: 'sync' })

/** The quote beside the ticket is for choosing a price. The review reads its own. */
async function readQuote() {
  const option = draft.kind === 'option', contract = draft.contract
  if (document.hidden || held.value || (option && (buying.value || !contract))) return        // the contract list brings its own quotes
  quoteError.value = ''
  const show = row => { quote.value = row ?? null; if (!row) quoteError.value = 'No quote is available.' }
  await quotes.run(signal => requestJson(option ? heldQuotePath(contract) : '/api/stocks/details?symbol=' + encodeURIComponent(props.symbol), { signal }),
    result => show(option ? result.contracts.find(row => row.symbol === contract) : result.quote), () => show(null))
}
watch(() => draft.kind === 'option' && buying.value ? 'listed' : instrument.value, () => { quotes.next(); quote.value = null; quoteError.value = ''; readQuote() })
watch(held, () => { quote.value = null; readQuote() })
readQuote()
let turn = 0
const quoteTimer = setInterval(() => { turn += 1; if (draft.kind !== 'option' || turn % 2 === 0) readQuote() }, 15_000)       // a chain read is larger: every 30 s
const clock = setInterval(() => { now.value = Date.now() }, 250)
onBeforeUnmount(() => {
  clearInterval(clock)
  clearInterval(quoteTimer)
  quotes.dispose()
  if (busy.value !== 'confirm') voidReview()
  emit('busy', false)
})
const reviewed = computed(() => {
  const { order_type: type, stop_price: stop, limit_price: limit } = review.value?.order ?? {}
  return type === 'market' ? 'Market' : [stop && 'Stop ' + priceText(stop), limit && 'Limit ' + priceText(limit)].filter(Boolean).join(' · ')
})
</script>

<template>
  <div class="live-ticket" role="group" aria-label="LIVE order ticket" data-testid="live-ticket">
    <p class="live-money" data-testid="live-ticket-head"><strong>Real money</strong><span>{{ account.name }}{{ account.name.includes(account.mask) ? '' : ' · ' + account.mask }}</span></p>
    <div v-if="!held" class="term-ticket-form">
      <div class="term-side-seg" role="group" aria-label="Order side">
        <button type="button" class="action-buy" :aria-pressed="buying" :disabled="!!busy" @click="setSide('buy')">Buy</button>
        <button type="button" class="action-sell" :aria-pressed="!buying" :disabled="!!busy" @click="setSide('sell')">Sell</button>
      </div>
      <p v-if="!buying && !owned.length" class="live-hint" data-testid="live-nothing-held">{{ positions ? `This account holds no ${symbol} to sell. Short selling and writing options are not available.` : 'The positions of this account are not known. That does not mean that it holds nothing: refresh the orders, or look at the broker.' }}</p>
      <div v-else class="term-fields-grid">
        <label v-if="buying" class="term-field term-field-full">Buy<select v-model="draft.kind" :disabled="!!busy" @change="draft.contract = ''"><option value="stock">{{ symbol }} shares</option><option value="option">{{ symbol }} call or put</option></select></label>
        <label v-else class="term-field term-field-full">Holding<select v-model="holding" :disabled="!!busy"><option v-for="row in owned" :key="row.instrument" :value="row.instrument">{{ contractLabel(row.instrument) }} · {{ holdingText(row) }}</option></select></label>
        <LiveContracts v-if="buying && draft.kind === 'option'" v-model="draft.contract" :symbol="symbol" :disabled="!!busy" @quote="quote = $event" />
        <p v-if="quote" class="live-hint term-field-full live-quote" data-testid="live-ticket-quote">Bid <b>{{ priceText(quote.bid) }}</b> · Ask <b>{{ priceText(quote.ask) }}</b><template v-if="quote.delayed || quote.delay"> · Delayed</template><template v-if="quote.quote_time_ms"> · {{ asOfText(quote.quote_time_ms) }}</template></p>
        <p v-else-if="quoteError" class="live-hint term-field-full">{{ quoteError }}</p>
        <label class="term-field">{{ unit }}<input v-model="draft.quantity" inputmode="numeric" autocomplete="off" :disabled="!!busy"></label>
        <label class="term-field">Order type<select v-model="draft.type" :disabled="!!busy"><option v-for="item in types" :key="item.id" :value="item.id" :disabled="item.disabled">{{ item.label }}{{ item.disabled ? ' (closed)' : '' }}</option></select></label>
        <label v-if="draft.type.startsWith('stop')" class="term-field">Stop price<input v-model="draft.stop" inputmode="decimal" autocomplete="off" :disabled="!!busy"></label>
        <label v-if="draft.type === 'limit' || draft.type === 'stop_limit'" class="term-field">Limit price<input v-model="draft.limit" inputmode="decimal" autocomplete="off" :disabled="!!busy"></label>
        <label v-if="lasting" class="term-field">Time in force<select v-model="draft.tif" :disabled="!!busy" data-testid="live-tif"><option value="day">Day</option><option value="gtc">GTC</option></select></label>
      </div>
      <p v-if="!buying && positionsOld" class="live-warning" data-testid="live-holdings-old">What this account holds could not be read again. It is shown as of {{ asOfText(positionsOld) }}; the review asks the broker.</p>
      <p v-if="sessionReason(session)" class="live-hint">{{ sessionReason(session) }}<template v-if="buying"> Buy orders pass the checks in regular hours only.</template></p>
      <p v-if="today" class="live-warning" data-testid="live-0dte">This contract expires today. {{ buying ? 'Bullward does not sell it for you: you must close it yourself. The review names the time.' : '' }} Left open past today’s close it expires: it can lose all its value, or be exercised or assigned.</p>
      <p v-if="note" class="live-warning" data-testid="live-sale-note">{{ note }}</p>
      <p class="live-hint">{{ lasting && draft.tif === 'gtc' ? 'Good till cancelled: it stays at the broker until it fills or you cancel it.' : 'Good for today only.' }} {{ typedRule(execution) }}</p>
      <button type="button" class="term-submit-btn" :class="draft.side" :disabled="!!busy || !!check.error" data-testid="live-review" @click="prepare()">{{ busy === 'review' ? 'Checking…' : 'Review ' + draft.side }}</button>
      <p v-if="check.error && (draft.quantity || draft.limit || draft.stop || draft.contract)" class="live-hint" data-testid="live-ticket-problem">{{ check.error }}</p>
      <LiveHandOver v-if="handOver" :asked="handOver" :busy="!!busy" action="Take it over and review" @repeat="prepare" @close="handOver = null" />
      <p v-if="taken" role="status" class="live-hint" data-testid="live-taken-over">{{ taken }}</p>
      <p v-if="notice" class="live-message" role="status" data-testid="live-ticket-notice">{{ notice }}</p>
    </div>

    <section v-if="review" class="live-review" aria-label="Order review" data-testid="live-review-panel">
      <h4>{{ held ? 'Your last order' : 'Review' }} · real money</h4>
      <p class="live-order-line">{{ review.side.toUpperCase() }} {{ quantityText(String(review.order.quantity)) }} {{ contractLabel(review.order.instrument) }}<br>
        <span>{{ reviewed }} · {{ tif === 'gtc' ? 'good till cancelled' : 'today only' }}</span></p>
      <p v-if="review.side === 'buy' && review.asked === 'market'" class="live-hint" data-testid="live-market-cap">{{ MARKET_BUY_NOTE }}</p>
      <dl class="term-estimate-grid">
        <div><dt>{{ review.side === 'buy' ? 'Estimated cost' : 'Estimated proceeds' }}</dt><dd>{{ moneyText(review.estimate.total) }}</dd></div>
        <div><dt>Fees</dt><dd>{{ moneyText(review.estimate.fees) }}</dd></div>
        <div><dt>Price used</dt><dd>{{ priceText(review.estimate.price) }}</dd></div>
        <div><dt>Value</dt><dd>{{ moneyText(review.estimate.value) }}</dd></div>
      </dl>
      <p class="live-hint">{{ review.estimate.note }}</p>
      <p v-for="line in review.warnings" :key="line" class="live-warning">{{ line }}</p>
      <p v-if="review.notice" class="live-hint" data-testid="live-review-notice">{{ review.notice }}</p>
      <ul v-if="failedGates.length" class="live-gates" aria-label="Failed checks" data-testid="live-gates">
        <li v-for="gate in failedGates" :key="gate.code" data-ok="false"><b>Fail</b> {{ gate.message }}</li>
      </ul>
      <ShowMore v-if="passedGates.length" storage-key="live-passed-checks" :label="passedGates.length + (passedGates.length === 1 ? ' check' : ' checks') + ' passed'">
        <ul class="live-gates" aria-label="Passed checks" data-testid="live-gates-passed">
          <li v-for="gate in passedGates" :key="gate.code" data-ok="true"><b>Pass</b> {{ gate.message }}</li>
        </ul>
      </ShowMore>
      <LiveAnswer v-if="answer" :answer="answer" />
      <p v-else-if="!review.can_confirm" class="live-message">{{ failedGates.length === 1 ? 'One check failed' : failedGates.length + ' checks failed' }}, so this order cannot be confirmed.</p>
      <template v-else>
        <div v-if="locks.length" class="live-answer" data-kind="locked"><strong>Live execution is locked</strong><ul><li v-for="line in locks" :key="line">{{ line }}</li></ul><p>You can still press Confirm. The backend refuses it and sends nothing.</p></div>
        <label v-if="review.confirm_text" class="term-field">Type “{{ review.confirm_text }}” to confirm<input v-model="typed" autocomplete="off" spellcheck="false" :disabled="!!busy || !left" data-testid="live-typed"></label>
        <p class="live-countdown" :data-late="left <= 10 && busy !== 'confirm'" role="timer" data-testid="live-countdown">{{ busy === 'confirm' ? 'This order is being sent.' : left ? 'This review ends in ' + countdownText(left) : 'This review has ended. Review the order again.' }}</p>
        <!-- Enter does not press it, so a key held down after typing can never send an order. Space and a click do. -->
        <button type="button" class="live-confirm" :disabled="!ready" data-testid="live-confirm" @keydown.enter.prevent @click="confirm">{{ busy === 'confirm' ? 'Waiting for the answer…' : `Confirm ${draft.side} with real money` }}</button>
      </template>
      <p v-if="advice" class="live-hint" data-testid="live-exit-advice">{{ advice }}</p>
      <template v-if="held"><button type="button" class="live-new" data-testid="live-new-order" @click="newOrder">New order</button>
        <p class="live-hint">Starts an empty ticket. It does not cancel or change the order above.</p></template>
    </section>
  </div>
</template>
