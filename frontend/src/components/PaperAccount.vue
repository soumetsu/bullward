<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'

const props = defineProps({
  book: { type: String, default: 'live' },
  symbol: { type: String, default: 'AAPL' },
  cursor: Number,
  replayPrice: [Number, String],
  finished: Boolean,
  live: Boolean,
  historyOnly: Boolean,
  ordersOnly: Boolean,
  portfolioName: String,
  showReplayHistory: Boolean,
  locked: Boolean,
})
const emit = defineEmits(['ordered', 'busy'])
const state = ref(null)
const historyBook = ref(props.book)
const quantity = ref(1)
const immediate = ref(!props.live)
const quote = computed(() => props.live ? state.value?.last_trade
  : Number(props.replayPrice) > 0 ? { id: props.cursor, price: props.replayPrice } : null)
const useQuote = computed(() => immediate.value || props.finished)
const submitting = ref(false)
const retry = ref(null)
const notice = ref('')
const error = ref('')
const selectedBook = computed(() => props.showReplayHistory ? historyBook.value : props.book)
const archived = computed(() => props.showReplayHistory && selectedBook.value !== props.book)
const money = (value) => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(Number(value))
const utc = (value) => value ? value.replace('T', ' ').replace(/(?:\.0+)?(?:Z|\+00:00)$/, ' UTC') : '—'
let polling, read

async function refresh() {
  read?.abort()
  const pending = new AbortController()
  read = pending
  try {
    const query = new URLSearchParams({ book: selectedBook.value, symbol: props.symbol })
    if (props.ordersOnly && props.live) query.set("watch_quote", "true")
    const next = await requestJson(`/api/paper?${query}`, { signal: pending.signal })
    if (!pending.signal.aborted) state.value = next
  } catch (cause) {
    if (!pending.signal.aborted && !state.value) error.value = cause.message
  }
}

async function order(action) {
  if (submitting.value || props.locked || archived.value) return
  const payload = retry.value ?? {
    request_id: crypto.randomUUID(),
    book: props.book,
    symbol: props.symbol,
    cursor: props.cursor,
    quote_id: useQuote.value ? quote.value?.id : null,
    action,
    quantity: ['buy', 'sell'].includes(action) ? quantity.value : null,
  }
  retry.value = payload
  submitting.value = true
  emit('busy', true)
  error.value = ''
  notice.value = ''
  try {
    const result = await postJson('/api/paper/orders', payload)
    retry.value = null
    if (result) {
      emit('ordered')
      const label = result.status === 'pending' ? 'pending the next eligible price' : result.status
      notice.value = `Paper order #${result.id} ${label}.`
      if (result.reason) error.value = result.reason
    } else {
      notice.value = payload.action === 'hold' ? 'Hold recorded as no action.' : 'Wait recorded as no action.'
    }
    await refresh()
  } catch (cause) {
    if (cause.status === 409 || cause.status === 422) retry.value = null
    error.value = cause.message
  } finally {
    submitting.value = false
    emit('busy', Boolean(retry.value))
  }
}

async function fillHere(id) {
  submitting.value = true
  emit('busy', true)
  error.value = notice.value = ''
  try {
    const result = await postJson(`/api/paper/orders/${id}/fill`, {
      book: props.book, symbol: props.symbol, cursor: props.cursor,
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

watch([selectedBook, () => props.symbol, () => props.cursor], ([book, symbol], [previousBook, previousSymbol]) => {
  if (book !== previousBook || symbol !== previousSymbol) {
    state.value = null
    notice.value = ''
    error.value = ''
  }
  refresh()
}, { immediate: true })
onMounted(() => {
  if (props.live) polling = setInterval(refresh, 1500)
})
onBeforeUnmount(() => {
  clearInterval(polling)
  read?.abort()
})
</script>

<template>
  <section class="panel tool-panel" aria-labelledby="paper-heading">
    <h2 id="paper-heading">{{ archived ? 'Replay trading history' : historyOnly ? 'Portfolio history' : live ? 'Paper order · ' + symbol + ' · ' + portfolioName : 'Replay paper trading' }}</h2>
    <div v-if="ordersOnly" class="order-quote">
      <small>{{ symbol }} · Last recorded trade</small>
      <strong>{{ quote ? money(quote.price) : 'Quote unavailable' }}</strong>
      <small v-if="quote">{{ utc(new Date(quote.source_time_ms).toISOString()) }} · May be stale</small>
    </div>
    <slot />
    <label v-if="showReplayHistory && state?.replays?.length" class="book-picker">Trading history
      <select v-model="historyBook" :disabled="submitting || !!retry">
        <option :value="book">Current portfolio</option>
        <option v-for="run in state.replays" :key="run.id" :value="run.id">
          Replay · {{ run.symbol }} · {{ utc(run.first_order) }} · {{ run.id.slice(0, 8) }}
        </option>
      </select>
    </label>
    <p v-if="!archived && !historyOnly" class="muted">Simulated market orders assume full liquidity at the recorded trade price, zero fees and no spread or slippage.</p>
    <template v-if="state">
      <dl class="paper-balances">
        <div><dt>Cash</dt><dd data-testid="paper-cash">{{ money(state.account.cash) }}</dd></div>
        <div><dt>{{ state.account.symbol }} shares</dt><dd data-testid="paper-shares">{{ state.account.shares }}</dd></div>
        <div><dt>Total P&amp;L</dt><dd>{{ state.pnl.length ? money(state.pnl[0].total) : state.account.shares ? 'Valuation unavailable' : money(0) }}</dd></div>
      </dl>
      <form v-if="!archived && !historyOnly" class="tool-form" @submit.prevent novalidate>
        <label>Execution
          <select :value="useQuote ? 'now' : 'next'" :disabled="submitting || locked || !!retry || finished"
                  @change="immediate = $event.target.value === 'now'">
            <option value="now">{{ live ? 'Last recorded trade' : 'Current replay price' }}{{ quote ? ' · ' + money(quote.price) : ' unavailable' }}</option>
            <option v-if="!finished" value="next">Next eligible trade</option>
          </select>
        </label>
        <label>Shares <input v-model.number="quantity" type="number" min="1" step="1"></label>
        <button v-for="action in ['buy', 'sell', 'close', 'hold', 'wait']" :key="action"
                type="button" :disabled="submitting || locked || !!retry || (useQuote && !quote && !['hold', 'wait'].includes(action))" @click="order(action)">
          {{ action === 'close' ? 'Close position' : action[0].toUpperCase() + action.slice(1) }}
        </button>
        <button v-if="retry" type="button" :disabled="submitting" @click="order(retry.action)">Retry same request</button>
      </form>
      <p v-if="live && !ordersOnly && !historyOnly && !archived && quote">Last recorded trade · {{ utc(new Date(quote.source_time_ms).toISOString()) }}. This price may be stale.</p>
      <p v-if="live && !historyOnly && !archived && !quote">No recorded Webull trade yet. Orders can wait for the next trade.</p>
      <p v-if="!live && !archived && useQuote">Manual orders fill at the displayed replay trade while paused, including the final frame.</p>
      <template v-if="!live && !archived && quote">
        <button v-for="item in state.orders.filter(row => row.manual)" :key="item.id"
                :disabled="locked || submitting || !!retry" @click="fillHere(item.id)">
          Fill order #{{ item.id }} now at {{ money(quote.price) }}
        </button>
      </template>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <a v-if="ordersOnly" href="/?source=paper">View order and P&amp;L history</a>
      <template v-else>
      <h3>Order history</h3>
      <p v-if="!state.orders.length" class="muted">No paper orders yet.</p>
      <div v-else class="table-scroll">
        <table aria-label="Paper orders">
          <thead><tr><th>ID</th><th>Submitted</th><th>Symbol</th><th>Action</th><th>Shares</th><th>Status</th><th>Fill price</th><th>Observation</th><th>Executed</th></tr></thead>
          <tbody>
            <tr v-for="item in state.orders" :key="item.id">
              <td>{{ item.id }}</td><td>{{ utc(item.submitted_at) }}</td><td>{{ item.symbol }}</td><td>{{ item.action }}</td>
              <td>{{ item.quantity ?? '—' }}</td><td>{{ item.status }}<br v-if="item.reason">{{ item.reason }}</td>
              <td>{{ item.price ? money(item.price) : '—' }}</td>
              <td>{{ item.observation_id ?? '—' }}</td><td>{{ utc(item.executed_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <h3>P&amp;L history</h3>
      <p v-if="!state.pnl.length" class="muted">No valuations yet.</p>
      <div v-else class="table-scroll">
        <table aria-label="Paper profit and loss">
          <thead><tr><th>Event time</th><th>Symbol</th><th>Price source</th><th>Price time</th><th>Price</th><th>Cash</th><th>Shares</th><th>Realized</th><th>Unrealized</th><th>Total P&amp;L</th></tr></thead>
          <tbody>
            <tr v-for="item in state.pnl" :key="item.id">
              <td>{{ utc(item.event_time) }}</td><td>{{ item.symbol }}</td><td>{{ item.event }}</td><td>{{ utc(item.price_time) }}</td>
              <td>{{ money(item.price) }}</td><td>{{ money(item.cash) }}</td><td>{{ item.shares }}</td>
              <td>{{ money(item.realized) }}</td><td>{{ money(item.unrealized) }}</td><td>{{ money(item.total) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      </template>
    </template>
    <p v-else-if="error" role="alert">{{ error }}</p>
  </section>
</template>
