<script setup>
import AutomationBadge from './AutomationBadge.vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { dayChange } from '../portfolioFormatting'
import { dropRetry, keepRetry, orderRefused, savedRetry } from '../orderRetry'
import { DEFAULT_SYMBOL } from '../routes'
import { marketNote } from '../orderHours'
import { easternDateKey, formatMoney, formatPrice, formatQty, formatUtcTimestamp, localOrderPath, sharesHeld, webullOrderPath } from '../orderTicket'
import OptionChain from './OptionChain.vue'
import OrderTicket from './OrderTicket.vue'
import TradingBlotter from './TradingBlotter.vue'

const props = defineProps({
  book: { type: String, default: 'live' },
  symbol: { type: String, default: DEFAULT_SYMBOL },
  cursor: Number,
  replayPrice: [Number, String],
  finished: Boolean,
  live: Boolean,
  historyOnly: Boolean,
  ordersOnly: Boolean,
  portfolioName: String,
  portfolioSummary: Object,
  portfolios: { type: Array, default: () => [] },
  venue: Object,
  showReplayHistory: Boolean,
  locked: Boolean,
  regularSession: Boolean,
  market: String,
})

const emit = defineEmits(['ordered', 'busy', 'select-symbol'])

const options = ref(false)
const summary = computed(() => props.portfolioSummary || props.venue || null)
const remote = computed(() => Boolean(summary.value?.webull))

// Open P&L as a percent of cost basis (position value minus the open gain), computed locally
// when the venue supplies no rate. Local ledgers keep using total contributed.
function openPnlPercent(p) {
  const gain = Number(p.gain_loss)
  if (!Number.isFinite(gain)) return null
  const contributed = Number(p.total_contributed)
  if (contributed > 0) return (100 * gain) / contributed
  const basis = Number(p.value) - Number(p.cash) - gain
  return Number.isFinite(basis) && basis > 0 ? (100 * gain) / basis : null
}

const returns = computed(() => {
  const p = props.portfolioSummary
  if (!p) return []
  return [
    { label: p.since_import ? 'Since import' : 'Daily P&L', amount: p.day_change, percent: p.day_change_percent },
    {
      label: p.webull ? 'Open P&L' : 'Total P&L',
      amount: p.gain_loss,
      percent: openPnlPercent(p),
    },
  ]
})

const state = ref(null)
const historyBook = ref(props.book)
const selectedBook = computed(() => props.showReplayHistory ? historyBook.value : props.book)
const archived = computed(() => props.showReplayHistory && selectedBook.value !== props.book)

const quote = computed(() => props.live
  ? state.value?.last_trade
  : Number(props.replayPrice) > 0 ? { id: props.cursor, price: props.replayPrice } : null)

const stockQuote = ref(null)
const pricing = ref(false)      // a limit or stop price is being chosen
const manual = computed(() => props.ordersOnly && props.live)
const held = computed(() => sharesHeld(props.portfolios, props.book, props.symbol, remote.value ? null : state.value?.account))
const sharesText = count => `${formatQty(count)} ${count === 1 ? 'share' : 'shares'}`
const submitting = ref(false)
const retry = ref(null)
const notice = ref('')
const error = ref('')
const today = ref(easternDateKey(new Date()))
const trackedOrder = ref(null)
const blotter = ref(null)

const closedPeriod = ref('daily')
const closedPositions = ref(null)
const closedError = ref('')
const aiLiquidateState = ref({ busy: false, preview: null, error: '', notice: '' })

const showTicket = computed(() => !archived.value && !props.historyOnly && !(props.ordersOnly && (options.value || remote.value)))
const showBlotter = computed(() => !(props.ordersOnly && (options.value || remote.value)))
const defaultBlotterTab = computed(() => {
  if (props.historyOnly) return 'history'
  if (props.ordersOnly && props.live) return 'positions'
  return 'history'
})

const headingText = computed(() => {
  if (archived.value) return 'Replay trading history'
  if (props.historyOnly) return 'Portfolio blotter'
  if (props.live) return `Paper order · ${props.symbol} · ${props.portfolioName}`
  return 'Replay paper trading'
})

let polling, read, detailsRead, detailsTimer, closedRead

async function refreshDetails() {
  clearTimeout(detailsTimer)
  detailsRead?.abort()
  if (!props.ordersOnly || !props.live) {
    stockQuote.value = null
    return
  }
  const pending = new AbortController()
  detailsRead = pending
  try {
    const query = new URLSearchParams({ symbol: props.symbol, paper: 'false' })
    const result = await requestJson(`/api/stocks/details?${query}`, { signal: pending.signal })
    if (!pending.signal.aborted) stockQuote.value = result?.quote ?? null
  } catch {
    if (!pending.signal.aborted) stockQuote.value = null
  } finally {
    if (!pending.signal.aborted) detailsTimer = setTimeout(refreshDetails, !document.hidden && (pricing.value || (remote.value && !options.value)) ? 3000 : 30000)
  }
}

// A tab that comes back must not offer prices from before it was hidden.
function shown() { if (!document.hidden && manual.value) refreshDetails() }

async function refreshClosed() {
  closedRead?.abort()
  if (!props.live || archived.value) {
    closedPositions.value = null
    closedError.value = ''
    return
  }
  const pending = new AbortController()
  closedRead = pending
  try {
    const query = new URLSearchParams({ book: selectedBook.value, period: closedPeriod.value })
    const data = await requestJson(`/api/paper/closed?${query}`, { signal: pending.signal })
    if (!pending.signal.aborted) {
      closedPositions.value = data
      closedError.value = ''
    }
  } catch (cause) {
    if (!pending.signal.aborted) closedError.value = cause.message
  }
}

async function refresh() {
  today.value = easternDateKey(new Date())
  read?.abort()
  const pending = new AbortController()
  read = pending
  try {
    const query = new URLSearchParams({ book: selectedBook.value, symbol: props.symbol })
    if (props.ordersOnly && props.live) query.set('watch_quote', 'true')
    const next = await requestJson(`/api/paper?${query}`, { signal: pending.signal })
    if (!pending.signal.aborted) state.value = next
  } catch (cause) {
    if (!pending.signal.aborted && !state.value) error.value = cause.message
  }
}

watch([pricing, options, remote], () => { if (manual.value) refreshDetails() })

watch(state, current => {
  const item = current?.orders.find(row => row.id === trackedOrder.value)
  if (!item || item.status === 'pending') return
  const detail = item.price ? ' at ' + formatPrice(item.price) : ''
  notice.value = `Paper order #${item.id} ${item.status}${detail}.`
  if (item.status === 'rejected') error.value = item.reason
  trackedOrder.value = null
  emit('ordered')
  refreshClosed()
})

async function submitOrder(spec) {
  if (submitting.value || props.locked || archived.value) return
  const repeated = Boolean(retry.value)
  const payload = retry.value ?? {
    request_id: crypto.randomUUID(),
    book: props.book,
    symbol: props.symbol,
    cursor: props.cursor,
    quote_id: spec.useQuote ? quote.value?.id : null,
    order_type: spec.orderType,
    trigger_price: spec.triggerPrice,
    action: spec.action,
    quantity: ['buy', 'sell'].includes(spec.action) ? spec.quantity : null,
    ...(spec.hours ? { hours: spec.hours } : {}),
  }
  retry.value = payload
  if (props.live) keepRetry(sessionStorage, payload)
  submitting.value = true
  emit('busy', true)
  error.value = ''
  notice.value = ''
  try {
    const result = await postJson('/api/paper/orders', payload)
    trackedOrder.value = result?.status === 'pending' ? result.id : null
    clearRetry()
    if (result) {
      emit('ordered')
      const label = result.status === 'pending'
        ? (result.trigger_price ? 'waiting for its ' + result.order_type + ' price'
          : props.live && marketNote(props.market).text ? 'waiting for the next regular open' : 'pending the next eligible price')
        : result.status
      notice.value = `Paper order #${result.id} ${label}.`
      if (result.status === 'rejected') error.value = result.reason
      if (result.status === 'pending') blotter.value?.setTab('open')
    } else {
      notice.value = payload.action === 'hold' ? 'Hold recorded as no action.' : 'Wait recorded as no action.'
    }
    await refresh()
    refreshClosed()
  } catch (cause) {
    if (orderRefused(cause.status, repeated)) clearRetry()
    error.value = cause.message
  } finally {
    submitting.value = false
    emit('busy', Boolean(retry.value))
  }
}

function clearRetry() {
  if (props.live && retry.value) dropRetry(sessionStorage, retry.value.book, retry.value.symbol)
  retry.value = null
}

function retryOrder() {
  if (!retry.value) return
  submitOrder({
    action: retry.value.action,
    orderType: retry.value.order_type,
    quantity: retry.value.quantity,
    triggerPrice: retry.value.trigger_price,
    useQuote: Boolean(retry.value.quote_id),
  })
}

async function cancel(id) {
  if (submitting.value || retry.value || props.locked || archived.value) return
  submitting.value = true
  emit('busy', true)
  error.value = ''
  notice.value = ''
  try {
    await postJson(`/api/paper/orders/${id}/cancel`, { book: selectedBook.value })
    notice.value = `Paper order #${id} cancelled.`
  } catch (cause) {
    error.value = cause.message
  } finally {
    await refresh()
    submitting.value = false
    emit('busy', false)
  }
}

/** One change to an open order. The list is read again after it, whatever came of it. */
async function changeOrder(send, told, done = () => {}) {
  if (submitting.value || retry.value || props.locked || archived.value) return done(false)
  submitting.value = true
  emit('busy', true)
  error.value = ''
  notice.value = ''
  let accepted = false
  try {
    notice.value = told(await send())
    accepted = true
    emit('ordered')
  } catch (cause) {
    error.value = cause.message
  } finally {
    await refresh()
    submitting.value = false
    emit('busy', false)
    done(accepted, error.value)
  }
}
const modify = ({ id, body, done }) => changeOrder(() => postJson(localOrderPath(id), body), () => `Paper order #${id} changed.`, done)
const cancelRemote = ({ ref, automated }) => changeOrder(
  () => postJson(webullOrderPath(ref, 'cancel'), { book: selectedBook.value, ...(automated ? { allow_automated: true } : {}) }),
  result => result?.message || `Webull paper cancel: ${result?.status ?? 'requested'}.`)
const modifyRemote = ({ ref, body, done }) => changeOrder(() => postJson(webullOrderPath(ref, 'modify'), body),
  result => result?.message || `Webull paper change: ${result?.status ?? 'requested'}.`, done)

async function fillHere(id) {
  submitting.value = true
  emit('busy', true)
  error.value = ''
  notice.value = ''
  try {
    const result = await postJson(`/api/paper/orders/${id}/fill`, {
      book: props.book,
      symbol: props.symbol,
      cursor: props.cursor,
    })
    notice.value = `Paper order #${id} ${result.status}.`
    error.value = result.reason || ''
    emit('ordered')
  } catch (cause) {
    error.value = cause.message
  } finally {
    await refresh()
    submitting.value = false
    emit('busy', false)
  }
}

async function requestAiLiquidate() {
  if (aiLiquidateState.value.busy || remote.value || archived.value) return
  aiLiquidateState.value = { busy: true, preview: null, error: '', notice: '' }
  try {
    const orders = await requestJson(`/api/paper/${selectedBook.value}/ai-close`)
    if (!orders.length) {
      aiLiquidateState.value = { busy: false, preview: null, error: '', notice: 'No remaining local OpenAI purchases.' }
      return
    }
    aiLiquidateState.value = { busy: false, preview: orders, error: '', notice: '' }
  } catch (cause) {
    aiLiquidateState.value = { busy: false, preview: null, error: cause.message, notice: '' }
  }
}

async function confirmAiLiquidate() {
  const preview = aiLiquidateState.value.preview
  if (!preview?.length || aiLiquidateState.value.busy) return
  aiLiquidateState.value = { ...aiLiquidateState.value, busy: true, error: '', notice: '' }
  try {
    const messages = await postJson(`/api/paper/${selectedBook.value}/ai-close`, { confirm: true, orders: preview })
    aiLiquidateState.value = { busy: false, preview: null, error: '', notice: messages.join(' · ') }
    emit('ordered')
    await refresh()
    refreshClosed()
  } catch (cause) {
    aiLiquidateState.value = { busy: false, preview, error: cause.message, notice: '' }
  }
}

function cancelAiLiquidate() {
  if (!aiLiquidateState.value.preview) return
  aiLiquidateState.value = { ...aiLiquidateState.value, preview: null }
}

watch([selectedBook, () => props.symbol, () => props.cursor], ([book, symbol], [previousBook, previousSymbol]) => {
  if (book !== previousBook || symbol !== previousSymbol) {
    trackedOrder.value = null
    state.value = null
    notice.value = ''
    error.value = ''
    aiLiquidateState.value = { busy: false, preview: null, error: '', notice: '' }
    blotter.value?.resetFilters()
  }
  if (symbol !== previousSymbol) {
    stockQuote.value = null
    refreshDetails()
  }
  refresh()
}, { immediate: true })

watch([selectedBook, closedPeriod, () => summary.value?.cash, () => summary.value?.gain_loss], refreshClosed, { immediate: true })

onMounted(() => {
  document.addEventListener('visibilitychange', shown)
  if (props.live) polling = setInterval(refresh, 1500)
  if (props.live && showTicket.value) retry.value = savedRetry(sessionStorage, props.book, props.symbol)
  if (retry.value) {
    error.value = 'The last order got no reply before the page reloaded. Retry sends the same request, so it cannot fill twice.'
    emit('busy', true)
  }
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', shown)
  clearInterval(polling)
  clearTimeout(detailsTimer)
  read?.abort()
  detailsRead?.abort()
  closedRead?.abort()
})
</script>

<template>
  <section class="panel tool-panel term-shell" aria-labelledby="paper-heading">
    <header class="term-header">
      <h2 id="paper-heading">
        <img v-if="remote" class="webull-logo" src="/webull.png" alt="Webull">
        {{ headingText }} <AutomationBadge v-if="live" :automation="portfolioSummary?.automation" dot-only />
      </h2>
      <div class="term-header-meta">
        <p
          v-if="!manual && !remote && !archived && !historyOnly && state?.account?.symbol === symbol && state.account.shares > 0"
          class="term-owned-chip"
          aria-live="polite"
        >
          You own <strong>{{ Number(state.account.shares).toLocaleString('en-US') }} {{ Number(state.account.shares) === 1 ? 'share' : 'shares' }}</strong> of {{ symbol }}
        </p>
        <label v-if="showReplayHistory && state?.replays?.length" class="term-label" style="display: inline-flex; align-items: center; gap: 6px;">
          History
          <select v-model="historyBook" :disabled="submitting || Boolean(retry)" style="width: auto; height: 26px; padding: 2px 6px; font-size: 12px;">
            <option :value="book">Current portfolio</option>
            <option v-for="run in state.replays" :key="run.id" :value="run.id">
              Replay · {{ run.symbol }} · {{ formatUtcTimestamp(run.first_order) }} · {{ run.id.slice(0, 8) }}
            </option>
          </select>
        </label>
        <slot name="actions" />
      </div>
    </header>

    <slot />

    <div v-if="ordersOnly && live" class="order-mode-bar" role="group" aria-label="Order instrument">
      <div class="term-mode-tabs">
        <button type="button" class="mode-tab" :aria-pressed="!options" @click="options = false">Shares</button>
        <button type="button" class="options-chain-btn" :aria-pressed="options" @click="options = true">Options chain</button>
      </div>
      <span v-if="venue && remote" class="term-quote-meta">
        Webull paper cash {{ formatMoney(venue.cash) }} · Sync {{ new Date(venue.synced).toLocaleString() }}
      </span>
      <a v-else-if="ordersOnly && (options || remote)" class="term-label" href="/?source=paper" style="text-decoration: underline;">
        View portfolio and orders
      </a>
    </div>

    <p v-if="manual" class="term-held" data-testid="held-shares">
      <span>You own <strong>{{ sharesText(held.here) }}</strong> of {{ symbol }} in this account</span>
      <span v-if="held.accounts > 1"><strong>{{ sharesText(held.total) }}</strong> in all {{ held.accounts }} paper accounts</span>
    </p>

    <div v-if="notice || error" class="term-feedback-strip">
      <p v-if="notice" class="term-status-bar" role="status">{{ notice }}</p>
      <p v-if="error" class="term-alert-bar" role="alert">{{ error }}</p>
    </div>

    <div v-if="ordersOnly && live && (options || remote)" style="padding: 12px;">
      <OptionChain
        :book="book"
        :symbol="symbol"
        :option="options"
        :positions="venue?.position_details"
        :stock-quote="stockQuote"
        :remote="remote"
        :locked="locked"
        :market="market"
        @ordered="emit('ordered')"
      />
    </div>

    <template v-if="state && !(ordersOnly && (options || remote))">
      <dl v-if="portfolioSummary" class="paper-balances" aria-label="Portfolio balances">
        <div>
          <dt>Cash</dt>
          <dd data-testid="paper-cash">{{ formatMoney(portfolioSummary.cash) }}</dd>
        </div>
        <div>
          <dt style="text-transform: none;">{{ portfolioSummary.webull || portfolioSummary.tickets?.length ? 'Position value' : 'Value in shares' }}</dt>
          <dd>{{ formatMoney(Number(portfolioSummary.value) - Number(portfolioSummary.cash)) }}</dd>
        </div>
        <div v-for="item in returns" :key="item.label">
          <dt style="text-transform: none;">{{ item.label }}</dt>
          <dd :class="{ 'positive-change': Number(item.amount) > 0, 'negative-change': Number(item.amount) < 0 }">
            {{ item.amount == null ? 'Unavailable' : formatMoney(item.amount, { signed: true }) }}
            <span class="return-rate">{{ item.percent == null ? 'Percentage unavailable' : dayChange(item.percent) }}</span>
          </dd>
        </div>
      </dl>

      <div class="term-workspace" :class="{ 'term-workspace-single': !showTicket || !showBlotter }">
        <OrderTicket
          v-if="showTicket"
          :symbol="symbol"
          :quote="quote"
          :stock-quote="stockQuote"
          :account="state.account"
          :pnl="state.pnl"
          :live="live"
          :orders-only="ordersOnly"
          :finished="finished"
          :locked="locked"
          :submitting="submitting"
          :retry="retry"
          :show-balances="!portfolioSummary"
          :regular-session="regularSession"
          :market="market"
          @submit="submitOrder"
          @retry="retryOrder"
          @pricing="pricing = $event"
        />

        <TradingBlotter
          v-if="showBlotter"
          ref="blotter"
          :orders="state.orders"
          :tickets="summary?.tickets ?? []"
          :positions="summary?.position_details ?? []"
          :pnl="state.pnl"
          :closed-positions="closedPositions"
          :closed-period="closedPeriod"
          :closed-error="closedError"
          :today-key="today"
          :symbol="symbol"
          :portfolio-name="portfolioName"
          :automation="portfolioSummary?.automation"
          :live="live"
          :archived="archived"
          :remote="remote"
          :orders-only="ordersOnly"
          :history-only="historyOnly"
          :locked="locked"
          :submitting="submitting"
          :retry="retry"
          :book="selectedBook"
          :quote="quote"
          :estimated="Boolean(summary?.estimated)"
          :default-tab="defaultBlotterTab"
          :can-liquidate-ai="Boolean(ordersOnly && live && !remote)"
          :ai-liquidate-state="aiLiquidateState"
          :can-select-symbol="Boolean(ordersOnly && live)"
          @cancel-order="cancel"
          @modify-order="modify"
          @cancel-remote-order="cancelRemote"
          @modify-remote-order="modifyRemote"
          @fill-here="fillHere"
          @update:closed-period="closedPeriod = $event"
          @request-ai-liquidate="requestAiLiquidate"
          @confirm-ai-liquidate="confirmAiLiquidate"
          @cancel-ai-liquidate="cancelAiLiquidate"
          @select-symbol="emit('select-symbol', $event)"
        />
      </div>
    </template>
  </section>
</template>
