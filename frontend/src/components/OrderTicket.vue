<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import HoursPicker from './HoursPicker.vue'
import PricePicks from './PricePicks.vue'
import { hoursFor, hoursLabel, marketNote } from '../orderHours'
import {
  buildQuoteStrip,
  buildReviewSummary,
  estimateOrderTicket,
  formatMoney,
} from '../orderTicket'

const props = defineProps({
  symbol: { type: String, required: true },
  quote: Object,
  stockQuote: Object,
  account: Object,
  pnl: { type: Array, default: () => [] },
  live: Boolean,
  ordersOnly: Boolean,
  finished: Boolean,
  locked: Boolean,
  submitting: Boolean,
  retry: Object,
  showBalances: Boolean,
  regularSession: Boolean,
  market: String,
})

const emit = defineEmits(['submit', 'retry', 'pricing'])

const side = ref('buy')
const quantity = ref(1)
const orderType = ref('market')
const target = ref('')
const chosenHours = ref(null)
const hours = computed({ get: () => chosenHours.value ?? hoursFor(props.market), set: id => { chosenHours.value = id } })
const immediate = ref(!props.live)
const confirmingAction = ref(null)
const confirmBtn = ref(null)
const reviewBtn = ref(null)
const priceInput = ref(null)
const nowMs = ref(Date.now())
let ageTimer

onMounted(() => {
  if (props.live) {
    ageTimer = setInterval(() => { nowMs.value = Date.now() }, 1000)
  }
})

onBeforeUnmount(() => {
  clearInterval(ageTimer)
  emit('pricing', false)
})

watch(() => props.stockQuote, () => {
  nowMs.value = Date.now()
})

const conditional = computed(() => orderType.value !== 'market')
watch(conditional, on => emit('pricing', on))        // the page reads bid and ask more often meanwhile
// The hours follow the market phase in which the limit order was begun. They never change by themselves after that.
watch([orderType, () => props.market], ([type, phase]) => {
  if (type !== 'limit') chosenHours.value = null
  else if (phase) chosenHours.value ??= hoursFor(phase)
})
// Replay and market orders have no trading hours. A stop works in regular hours only, as at a broker.
const orderHours = computed(() => props.live && conditional.value ? orderType.value === 'stop' ? 'regular' : hours.value : null)
// A simulated market order fills in regular hours only: at once on a trade of this session, otherwise on the next one.
const session = computed(() => !props.live || Boolean(props.quote?.in_session))
const useQuote = computed(() => !conditional.value && (immediate.value || props.finished) && session.value)
const waits = computed(() => props.live && orderType.value !== 'limit' ? marketNote(props.market, orderType.value === 'stop') : { text: '', offer: null })
const quoteStrip = computed(() => buildQuoteStrip({
  symbol: props.symbol,
  quote: props.quote,
  stockQuote: props.stockQuote,
  nowMs: nowMs.value,
  regularSession: props.regularSession,
}))

const sideEstimate = computed(() => estimateOrderTicket({
  side: side.value,
  orderType: orderType.value,
  quantity: quantity.value,
  limitOrStopPrice: target.value,
  quotePrice: props.quote?.price ?? null,
  cash: props.account?.cash ?? null,
  currentShares: props.account?.shares ?? 0,
  locked: props.locked || props.submitting || Boolean(props.retry),
  finished: props.finished,
  useQuote: useQuote.value,
  hasQuote: Boolean(props.quote),
}))

const closeEstimate = computed(() => estimateOrderTicket({
  side: 'sell',
  action: 'close',
  orderType: orderType.value,
  quantity: quantity.value,
  limitOrStopPrice: target.value,
  quotePrice: props.quote?.price ?? null,
  cash: props.account?.cash ?? null,
  currentShares: props.account?.shares ?? 0,
  locked: props.locked || props.submitting || Boolean(props.retry),
  finished: props.finished,
  useQuote: useQuote.value,
  hasQuote: Boolean(props.quote),
}))

const activeEstimate = computed(() =>
  confirmingAction.value === 'close' ? closeEstimate.value : sideEstimate.value)

const reviewSummary = computed(() => {
  if (!confirmingAction.value) return ''
  const est = confirmingAction.value === 'close' ? closeEstimate.value : sideEstimate.value
  return buildReviewSummary({
    symbol: props.symbol,
    action: confirmingAction.value,
    orderType: orderType.value,
    quantity: quantity.value,
    triggerPrice: conditional.value ? target.value : null,
    useQuote: useQuote.value,
    quotePrice: props.quote?.price ?? null,
    estimate: est,
    hours: hoursLabel(orderHours.value),
    waits: Boolean(waits.value.text),
  })
})

const totalPnlValue = computed(() => {
  if (props.pnl.length) return Number(props.pnl[0].total)
  return props.account?.shares ? null : 0
})

watch([orderType, () => props.symbol], () => {
  target.value = ''
  confirmingAction.value = null
})

watch([side, quantity, target, immediate, hours], () => {
  confirmingAction.value = null
})

async function useLimit(id) {
  orderType.value = 'limit'
  hours.value = id
  await nextTick()
  priceInput.value?.focus()
}

function setSide(next) {
  if (props.submitting || props.locked || props.retry) return
  side.value = next
}

async function stageConfirm(action) {
  const est = action === 'close' ? closeEstimate.value : sideEstimate.value
  if (!est.canStage) return
  confirmingAction.value = action
  await nextTick()
  confirmBtn.value?.focus()
}

function stageReview() {
  stageConfirm(side.value)
}

function cancelConfirm() {
  if (!confirmingAction.value) return
  confirmingAction.value = null
  nextTick(() => reviewBtn.value?.focus())
}

function confirmSubmit() {
  if (!confirmingAction.value || props.submitting || props.locked || props.retry) return
  const action = confirmingAction.value
  confirmingAction.value = null
  emit('submit', {
    action,
    orderType: orderType.value,
    quantity: quantity.value,
    triggerPrice: conditional.value ? String(target.value) : null,
    useQuote: useQuote.value,
    hours: orderHours.value,
  })
}
</script>

<template>
  <div class="term-ticket-col" @keydown.esc="cancelConfirm">
    <div v-if="ordersOnly || quote" class="order-quote" aria-label="Live quote">
      <div class="term-quote-top">
        <div class="term-quote-head-left">
          <span class="term-quote-symbol">{{ quoteStrip.symbol }}</span>
          <span v-if="quoteStrip.sourceLabel" class="term-quote-source" data-testid="quote-source">
            {{ quoteStrip.sourceLabel }}
          </span>
          <span v-if="quoteStrip.delayed" class="term-tag term-tag-warn" data-testid="quote-delayed">
            Delayed · Not live
          </span>
        </div>
        <span class="term-quote-meta">
          <template v-if="quoteStrip.timestampUtc">{{ quoteStrip.timestampUtc }} · {{ live ? 'Last trade · May be stale' : 'Replay frame' }}</template>
          <template v-else>{{ live ? 'Last recorded trade' : 'Replay frame' }}</template>
        </span>
      </div>
      <div class="term-quote-main">
        <strong class="term-quote-last">{{ quoteStrip.lastText }}</strong>
        <span
          v-if="quoteStrip.changeText"
          class="term-quote-change"
          :class="{
            'positive-change': quoteStrip.changeTone === 'positive',
            'negative-change': quoteStrip.changeTone === 'negative',
          }"
        >
          {{ quoteStrip.changeText }}
        </span>
      </div>
      <div v-if="!quoteStrip.hasRecordedLast && quoteStrip.referenceText" class="term-quote-ref">
        <span>{{ quoteStrip.referenceLabel }}:</span>
        <strong class="term-mono">{{ quoteStrip.referenceText }}</strong>
        <span
          v-if="quoteStrip.referenceChangeText"
          class="term-mono"
          :class="{
            'positive-change': quoteStrip.referenceChangeTone === 'positive',
            'negative-change': quoteStrip.referenceChangeTone === 'negative',
          }"
        >
          {{ quoteStrip.referenceChangeText }}
        </span>
      </div>
      <div v-if="quoteStrip.hasL1Meta" class="term-quote-l1-bar">
        <span class="term-quote-meta">
          {{ quoteStrip.delayed ? 'Delayed quote (not live · fills use recorded trade)' : 'Level 1 quote (informational · fills use recorded trade)' }}
        </span>
        <span
          v-if="quoteStrip.ageText"
          class="term-quote-age term-mono"
          :class="{ 'term-age-stale': quoteStrip.ageStale }"
          data-testid="quote-age"
        >
          {{ quoteStrip.ageText }}<template v-if="quoteStrip.ageStale"> · Stale</template>
        </span>
      </div>
      <div
        class="term-quote-nbbo"
        :class="{ 'term-quote-nbbo-4': quoteStrip.hasL1Meta }"
        :title="quoteStrip.hasNbbo ? 'Level 1 NBBO quote (informational)' : quoteStrip.isCrossed ? 'Crossed quote; spread hidden' : 'Level 1 bid/ask not returned by current quote endpoint'"
      >
        <div class="term-nbbo-cell">
          <span>Bid</span>
          <strong data-testid="quote-bid">{{ quoteStrip.bidDisplay }}</strong>
        </div>
        <div class="term-nbbo-cell">
          <span>Ask</span>
          <strong data-testid="quote-ask">{{ quoteStrip.askDisplay }}</strong>
        </div>
        <div class="term-nbbo-cell">
          <span>Spread</span>
          <strong data-testid="quote-spread">{{ quoteStrip.spreadText }}</strong>
        </div>
        <div v-if="quoteStrip.hasL1Meta" class="term-nbbo-cell">
          <span>L1 last (info)</span>
          <strong data-testid="quote-l1-last">{{ quoteStrip.l1LastText || '—' }}</strong>
        </div>
      </div>
    </div>

    <dl v-if="showBalances && account" class="paper-balances" aria-label="Account summary">
      <div>
        <dt>Cash</dt>
        <dd data-testid="paper-cash">{{ formatMoney(account.cash) }}</dd>
      </div>
      <div>
        <dt>{{ account.symbol }} shares</dt>
        <dd data-testid="paper-shares">{{ account.shares }}</dd>
      </div>
      <div>
        <dt>Total P&amp;L</dt>
        <dd
          :class="{
            'positive-change': totalPnlValue != null && totalPnlValue > 0,
            'negative-change': totalPnlValue != null && totalPnlValue < 0,
          }"
        >
          {{ totalPnlValue == null ? 'Unavailable' : formatMoney(totalPnlValue) }}
        </dd>
      </div>
    </dl>

    <form class="term-ticket-form" aria-label="Order ticket" @submit.prevent="stageReview" novalidate>
      <div class="term-side-seg" role="group" aria-label="Order side">
        <button
          type="button"
          class="action-buy"
          :aria-pressed="side === 'buy'"
          :disabled="submitting || locked || Boolean(retry)"
          @click="setSide('buy')"
        >Buy</button>
        <button
          type="button"
          class="action-sell"
          :aria-pressed="side === 'sell'"
          :disabled="submitting || locked || Boolean(retry)"
          @click="setSide('sell')"
        >Sell</button>
      </div>

      <div class="term-fields-grid">
        <label class="term-field">
          Shares
          <input
            v-model.number="quantity"
            type="number"
            min="1"
            step="1"
            autocomplete="off"
            :aria-invalid="Boolean(sideEstimate.qtyHint)"
            :disabled="submitting || locked || Boolean(retry)"
          >
        </label>

        <label class="term-field">
          Order type
          <select v-model="orderType" :disabled="submitting || locked || Boolean(retry)">
            <option value="market">Market</option>
            <option value="limit">Limit</option>
            <option value="stop">Stop</option>
          </select>
        </label>

        <label v-if="conditional" class="term-field term-field-full">
          {{ orderType === 'limit' ? 'Limit' : 'Stop' }} price (USD)
          <input
            ref="priceInput"
            v-model="target"
            type="number"
            min="0.000001"
            max="999999999"
            step="0.01"
            placeholder="Enter price"
            autocomplete="off"
            :disabled="submitting || locked || Boolean(retry)"
            required
          >
        </label>
        <PricePicks
          v-if="conditional && live"
          :bid="quoteStrip.bid"
          :ask="quoteStrip.ask"
          :side="side"
          :value="target"
          :note="orderType === 'stop' ? 'A stop at these prices can trigger at once.' : ''"
          :disabled="submitting || locked || Boolean(retry)"
          @pick="target = $event"
        />
        <HoursPicker v-if="live && orderType === 'limit'" v-model="hours" :market="market" :disabled="submitting || locked || Boolean(retry)" />

        <label v-if="!conditional" class="term-field term-field-full">
          Execution
          <select
            :value="useQuote ? 'now' : 'next'"
            :disabled="submitting || locked || Boolean(retry) || finished"
            @change="immediate = $event.target.value === 'now'"
          >
            <option value="now" :disabled="!session">
              {{ live ? 'Last recorded trade' : 'Current replay price' }}{{ quote && session ? ' · ' + formatMoney(quote.price) : ' unavailable' }}
            </option>
            <option v-if="!finished" value="next">{{ waits.text ? 'First trade after the next regular open' : 'Next eligible trade' }}</option>
          </select>
        </label>
        <div v-if="waits.text" class="term-hours">
          <p data-testid="market-note">{{ waits.text }}
            <button v-if="waits.offer" type="button" :disabled="submitting || locked || Boolean(retry)" @click="useLimit(waits.offer.id)">Use a limit order in {{ waits.offer.label.toLowerCase() }}</button></p>
        </div>
      </div>

      <p v-if="sideEstimate.qtyHint" class="term-warn-text" data-testid="order-qty-hint">
        {{ sideEstimate.qtyHint }}
      </p>

      <dl class="term-estimate-grid" aria-label="Order preview">
        <div>
          <dt>{{ activeEstimate.estimatedLabel }}</dt>
          <dd>{{ activeEstimate.estimatedText }}</dd>
        </div>
        <div>
          <dt>Buying power</dt>
          <dd>{{ activeEstimate.cashText }}</dd>
        </div>
        <div>
          <dt>Est. cash after</dt>
          <dd :class="{ 'negative-change': activeEstimate.cashAfterFill != null && activeEstimate.cashAfterFill < 0 }">
            {{ activeEstimate.cashAfterText }}
          </dd>
        </div>
        <div>
          <dt>Pos after fill</dt>
          <dd>{{ activeEstimate.positionDeltaText }}</dd>
        </div>
      </dl>

      <p v-if="activeEstimate.insufficientCash" class="term-warn-text">
        Estimated cost exceeds cash balance. Cash is verified by the backend at fill.
      </p>
      <p v-else-if="activeEstimate.exceedsOwned" class="term-warn-text">
        Quantity exceeds owned shares ({{ activeEstimate.currentShares }}). Backend checks holdings at fill.
      </p>

      <div
        v-if="confirmingAction"
        class="term-confirm-box"
        :class="confirmingAction"
        role="region"
        aria-label="Order confirmation"
        data-testid="order-confirm-box"
      >
        <div class="term-confirm-head">
          Confirm {{ confirmingAction === 'close' ? 'close position' : confirmingAction + ' order' }}
        </div>
        <p class="term-confirm-summary">{{ reviewSummary }}</p>
        <p class="term-confirm-meta">
          Cash after: {{ activeEstimate.cashAfterText }} · Position: {{ activeEstimate.positionDeltaText }}
        </p>
        <div class="term-confirm-actions">
          <button
            ref="confirmBtn"
            type="button"
            class="term-submit-btn"
            :class="confirmingAction === 'buy' ? 'buy' : 'sell'"
            data-testid="order-confirm-submit"
            :disabled="submitting || locked || Boolean(retry)"
            @click="confirmSubmit"
          >
            Submit {{ confirmingAction === 'close' ? 'Close' : confirmingAction === 'buy' ? 'Buy' : 'Sell' }}
          </button>
          <button
            type="button"
            class="term-confirm-cancel"
            data-testid="order-confirm-cancel"
            :disabled="submitting"
            @click="cancelConfirm"
          >
            Cancel
          </button>
        </div>
      </div>

      <div v-else class="term-ticket-actions">
        <button
          ref="reviewBtn"
          type="submit"
          class="term-submit-btn"
          :class="side"
          data-testid="order-review-btn"
          :disabled="!sideEstimate.canStage"
        >
          Review {{ side === 'buy' ? 'Buy' : 'Sell' }}
        </button>
        <button
          type="button"
          class="action-close"
          data-testid="order-close-btn"
          :disabled="!closeEstimate.canStage"
          @click="stageConfirm('close')"
        >
          Close position
        </button>
      </div>

      <button
        v-if="retry"
        type="button"
        class="term-confirm-cancel"
        :disabled="submitting"
        @click="emit('retry')"
      >
        Retry same request
      </button>
    </form>

    <p v-if="conditional && finished" class="term-ticket-foot">
      Replay has ended. Limit and stop orders need a later trade.
    </p>
    <p v-else-if="conditional && orderType === 'limit'" class="term-ticket-foot">
      Limit: buys fill at or below price; sells/closes at or above. Checked on subsequent trades.
    </p>
    <p v-else-if="conditional" class="term-ticket-foot">
      Stop: buys trigger at or above price; sells/closes at or below. Price gaps can fill past stop.<template v-if="live && !waits.text"> Stops work in regular hours only.</template>
    </p>
    <p v-if="live && !quote" class="term-ticket-foot">
      No recorded trade yet. Market orders can wait for the next eligible trade.
    </p>
    <p v-if="!live && useQuote" class="term-ticket-foot">
      Paused replay fills use the displayed trade, including the final frame.
    </p>
    <p class="term-ticket-foot">
      Simulated orders use recorded trades, full fills and zero fees.
    </p>
  </div>
</template>
