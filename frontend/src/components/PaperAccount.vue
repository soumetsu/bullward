<script setup>
import { contractLabel } from '../contractLabel'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import OptionChain from './OptionChain.vue'
import { dayChange } from '../portfolioFormatting'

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
  portfolioSummary: Object, venue:Object,
  showReplayHistory: Boolean,
  locked: Boolean,
})
const emit = defineEmits(['ordered', 'busy'])
const options=ref(false)
const remote=computed(()=>!!(props.venue||props.portfolioSummary)?.webull)
const returns = computed(() => {
  const p = props.portfolioSummary
  if (!p) return []
  return [
    { label: p.since_import ? 'Since import' : 'Daily P&L', amount: p.day_change, percent: p.day_change_percent },
    { label: p.webull?'Open P&L':'Total P&L', amount: p.gain_loss, percent: Number(p.total_contributed) > 0
      ? 100 * Number(p.gain_loss) / Number(p.total_contributed) : null },
  ]
})
const signedUSD = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' })
const state = ref(null)
const historyBook = ref(props.book)
const quantity = ref(1)
const orderType = ref('market')
const target = ref('')
watch(orderType, () => { target.value = '' })
const conditional = computed(() => orderType.value !== 'market')
const validTarget = computed(() => Number(target.value) > 0 && Number(target.value) <= 999999999)
const pendingOrders = computed(() => (state.value?.orders ?? []).filter(item =>
  item.manual && item.status === 'pending' && (!props.ordersOnly || item.symbol === props.symbol)))
const priceLabel = value => Number(value).toLocaleString('en-US', {
  style: 'currency', currency: 'USD', maximumFractionDigits: 6,
})
const immediate = ref(!props.live)
const quote = computed(() => props.live ? state.value?.last_trade
  : Number(props.replayPrice) > 0 ? { id: props.cursor, price: props.replayPrice } : null)
const useQuote = computed(() => !conditional.value && (immediate.value || props.finished))
const submitting = ref(false)
const retry = ref(null)
const notice = ref('')
const trackedOrder = ref(null)
const search = ref('')
const statusFilter = ref('')
const period = ref('today')
const eastern = { timeZone: 'America/New_York' }
const dateKey = new Intl.DateTimeFormat('en-CA', eastern)
const submitted = new Intl.DateTimeFormat('en-US', { ...eastern, month:'short', day:'numeric', year:'numeric',
  hour:'numeric', minute:'2-digit', second:'2-digit', timeZoneName:'short' })
const today = ref(dateKey.format(new Date()))
const visibleOrders = computed(() => (state.value?.orders ?? []).filter(o =>
  (!props.live || archived.value || period.value === 'all' || dateKey.format(new Date(o.submitted_at)) === today.value) &&
  o.symbol.includes(search.value.trim().toUpperCase()) && (!statusFilter.value || o.status === statusFilter.value)))
watch(state, current => {
  const item = current?.orders.find(row => row.id === trackedOrder.value)
  if (!item || item.status === 'pending') return
  const detail = item.price ? ' at ' + priceLabel(item.price) : ''
  notice.value = `Paper order #${item.id} ${item.status}${detail}.`
  if (item.status === 'rejected') error.value = item.reason
  trackedOrder.value = null
})
const error = ref('')
const selectedBook = computed(() => props.showReplayHistory ? historyBook.value : props.book)
const archived = computed(() => props.showReplayHistory && selectedBook.value !== props.book)
const money = (value) => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(Number(value))
const utc = (value) => value ? value.replace('T', ' ').replace(/(?:\.0+)?(?:Z|\+00:00)$/, ' UTC') : '—'
let polling, read

async function refresh() {
  today.value = dateKey.format(new Date())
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
    order_type: orderType.value,
    trigger_price: conditional.value ? String(target.value) : null,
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
    trackedOrder.value = result?.status === 'pending' ? result.id : null
    retry.value = null
    if (result) {
      emit('ordered')
      const label = result.status === 'pending'
        ? (result.trigger_price ? 'waiting for its ' + result.order_type + ' price' : 'pending the next eligible price')
        : result.status
      notice.value = `Paper order #${result.id} ${label}.`
      if (result.status === 'rejected') error.value = result.reason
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

async function cancel(id) {
  if (submitting.value || retry.value || props.locked || archived.value) return
  submitting.value = true
  emit('busy', true)
  error.value = notice.value = ''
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
    target.value = ''
    trackedOrder.value = null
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
    <h2 id="paper-heading"><img v-if="remote" class="webull-logo" src="/webull.png" alt="Webull">{{ archived ? 'Replay trading history' : historyOnly ? 'Portfolio history' : live ? 'Paper order · ' + symbol + ' · ' + portfolioName : 'Replay paper trading' }}</h2>
    <p v-if="!remote && !archived && !historyOnly && state?.account?.symbol === symbol && state.account.shares > 0" aria-live="polite">
      You own <strong>{{ Number(state.account.shares).toLocaleString('en-US') }} {{ Number(state.account.shares) === 1 ? 'share' : 'shares' }}</strong> of {{ symbol }} in this portfolio.
    </p>
    <div v-if="ordersOnly" class="order-quote">
      <small>{{ symbol }} · Last recorded trade</small>
      <strong>{{ quote ? money(quote.price) : 'Quote unavailable' }}</strong>
      <small v-if="quote">{{ utc(new Date(quote.source_time_ms).toISOString()) }} · May be stale</small>
    </div>
    <slot />
    <div v-if="ordersOnly&&live" class="tool-form" style="margin:14px 0">
      <button :class="{'primary-action':!options}" :aria-pressed="!options" @click="options=false">Shares</button>
      <button :class="{'primary-action':options}" :aria-pressed="options" @click="options=true">Options chain</button>
    </div>
    <OptionChain v-if="ordersOnly&&live&&(options||remote)" :book="book" :symbol="symbol" :option="options" :positions="venue?.position_details" :remote="remote" :locked="locked" @ordered="emit('ordered')"/>
    <p v-if="venue&&remote">Webull paper cash {{money(venue.cash)}} · Last sync {{new Date(venue.synced).toLocaleString()}}</p>
    <a v-if="ordersOnly&&(options||remote)" href="/?source=paper">View portfolio and orders</a>
    <label v-if="showReplayHistory && state?.replays?.length" class="book-picker">Trading history
      <select v-model="historyBook" :disabled="submitting || !!retry">
        <option :value="book">Current portfolio</option>
        <option v-for="run in state.replays" :key="run.id" :value="run.id">
          Replay · {{ run.symbol }} · {{ utc(run.first_order) }} · {{ run.id.slice(0, 8) }}
        </option>
      </select>
    </label>
    <p v-if="!archived && !historyOnly && !options && !remote" class="muted">Simulated orders use recorded trades, full fills and zero fees.</p>
    <template v-if="state && !(ordersOnly&&(options||remote))">
      <dl v-if="portfolioSummary" class="paper-balances">
        <div><dt>Cash</dt><dd data-testid="paper-cash">{{ money(portfolioSummary.cash) }}</dd></div>
        <div><dt style="text-transform:none">{{portfolioSummary.webull||portfolioSummary.tickets?.length?"Position value":"Value in shares"}}</dt><dd>{{ money(Number(portfolioSummary.value) - Number(portfolioSummary.cash)) }}</dd></div>
        <div v-for="item in returns" :key="item.label">
          <dt style="text-transform:none">{{ item.label }}</dt>
          <dd :class="{ 'positive-change': Number(item.amount)>0, 'negative-change': Number(item.amount)<0 }">
            {{ item.amount == null ? 'Unavailable' : signedUSD.format(item.amount) }}
            <span class="return-rate">{{ item.percent == null ? 'Percentage unavailable' : dayChange(item.percent) }}</span>
          </dd>
        </div>
      </dl>
      <dl v-else class="paper-balances">
        <div><dt>Cash</dt><dd data-testid="paper-cash">{{ money(state.account.cash) }}</dd></div>
        <div><dt>{{ state.account.symbol }} shares</dt><dd data-testid="paper-shares">{{ state.account.shares }}</dd></div>
        <div><dt>Total P&amp;L</dt><dd>{{ state.pnl.length ? money(state.pnl[0].total) : state.account.shares ? 'Valuation unavailable' : money(0) }}</dd></div>
      </dl>
      <form v-if="!archived && !historyOnly" class="tool-form" @submit.prevent novalidate>
        <label>Order type
          <select v-model="orderType" :disabled="submitting || locked || !!retry">
            <option value="market">Market</option>
            <option value="limit">Limit</option>
            <option value="stop">Stop</option>
          </select>
        </label>
        <label v-if="conditional">{{ orderType === 'limit' ? 'Limit' : 'Stop' }} price (USD)
          <input v-model="target" type="number" min="0.000001" max="999999999" step="0.01"
                 placeholder="Enter price" :disabled="submitting || locked || !!retry" required>
        </label>
        <label v-else>Execution
          <select :value="useQuote ? 'now' : 'next'" :disabled="submitting || locked || !!retry || finished"
                  @change="immediate = $event.target.value === 'now'">
            <option value="now">{{ live ? 'Last recorded trade' : 'Current replay price' }}{{ quote ? ' · ' + money(quote.price) : ' unavailable' }}</option>
            <option v-if="!finished" value="next">Next eligible trade</option>
          </select>
        </label>
        <label>Shares <input v-model.number="quantity" type="number" min="1" step="1"></label>
        <button v-for="action in conditional ? ['buy', 'sell', 'close'] : ['buy', 'sell', 'close', 'hold', 'wait']" :key="action"
                type="button" :disabled="submitting || locked || !!retry || (conditional && (!validTarget || finished)) || (useQuote && !quote && !['hold', 'wait'].includes(action))" @click="order(action)">
          {{ action === 'close' ? 'Close position' : action[0].toUpperCase() + action.slice(1) }}
        </button>
        <button v-if="retry" type="button" :disabled="submitting" @click="order(retry.action)">Retry same request</button>
      </form>
      <template v-if="conditional && !historyOnly && !archived">
        <p v-if="finished">Replay has ended. Limit and stop orders need a later trade.</p>
        <p v-else-if="orderType === 'limit'">Buy at or below the limit. Sell or close at or above it.</p>
        <p v-else>Buy at or above the stop. Sell or close at or below it. A price gap can move the fill past your stop.</p>
        <small>Only later trades count. Orders stay pending until matched or cancelled. Cash and shares are checked at the fill.</small>
      </template>
      <section v-if="!archived && pendingOrders.length" aria-label="Pending manual orders">
        <h3>Pending manual orders</h3>
        <div v-for="item in pendingOrders" :key="item.id" class="pending-order">
          <span>#{{ item.id }} · {{ item.symbol }} · {{ item.action }} {{ item.quantity }} · {{ item.order_type }}
            <strong v-if="item.trigger_price">{{ priceLabel(item.trigger_price) }}</strong>
          </span>
          <button type="button" :disabled="locked || submitting || !!retry" @click="cancel(item.id)">Cancel order #{{ item.id }}</button>
        </div>
      </section>
      <p v-if="live && !ordersOnly && !historyOnly && !archived && quote">Last recorded trade · {{ utc(new Date(quote.source_time_ms).toISOString()) }}. This price may be stale.</p>
      <p v-if="live && !historyOnly && !archived && !quote">No recorded Webull trade yet. Orders can wait for the next trade.</p>
      <p v-if="!live && !archived && useQuote">Manual orders fill at the displayed replay trade while paused, including the final frame.</p>
      <template v-if="!live && !archived && quote">
        <button v-for="item in pendingOrders.filter(row => row.order_type === 'market')" :key="item.id"
                :disabled="locked || submitting || !!retry" @click="fillHere(item.id)">
          Fill order #{{ item.id }} now at {{ money(quote.price) }}
        </button>
      </template>
      <p v-if="notice" role="status">{{ notice }}</p>
      <p v-if="error" role="alert">{{ error }}</p>
      <a v-if="ordersOnly" href="/?source=paper">View order and P&amp;L history</a>
      <template v-else>
      <h3>Order history · {{ portfolioName || 'Current account' }}</h3>
      <section v-if="portfolioSummary?.tickets?.length"><h4>{{remote?'Recent Webull paper orders':'Option orders'}}</h4>
        <article v-for="(o,i) in portfolioSummary.tickets" :key="i" class="order-line">
          <div><b :title="o.code">{{o.side}} {{o.qty}} {{contractLabel(o.code)}}</b> <strong v-if="o.automated">⚙ Auto</strong><br>{{new Date(o.submitted).toLocaleString()}}</div>
          <div>{{o.status}} {{o.price?'· $'+o.price:''}}</div>
        </article>
      </section>
      <div v-if="state.orders.length" class="tool-form">
        <label v-if="live && !archived">Submitted (ET)<select v-model="period"><option value="today">Today</option><option value="all">All</option></select></label>
        <label>Find ticker<input v-model="search" placeholder="All symbols"></label>
        <label>Status<select v-model="statusFilter"><option value="">All orders</option>
          <option v-for="s in ['pending','filled','cancelled','rejected']" :key="s">{{ s }}</option></select></label>
      </div>
      <p v-if="state.orders.length && !visibleOrders.length">{{ live && !archived && period==='today' ? 'No matching orders today. Choose All for earlier dates.' : 'No matching orders.' }}</p>
      <article v-for="o in visibleOrders" :key="o.id" class="order-line">
        <div><strong>{{ o.side.toUpperCase() }} {{ o.quantity ?? '—' }} {{ o.symbol }}</strong> · {{ o.order_type }} {{ o.trigger_price ? priceLabel(o.trigger_price) : '' }}
          <time :datetime="o.submitted_at">{{ submitted.format(new Date(o.submitted_at)) }}</time>
          <small>#{{ o.id }} · <strong v-if="o.origin && o.origin!=='Manual'">⚙ Auto · </strong>{{ o.origin }}</small></div>
        <div><strong>{{ o.status }}</strong> {{ o.price ? 'at '+priceLabel(o.price) : '' }}
          <small>{{ o.price ? money(Number(o.price)*o.quantity)+' total' : o.reason }}</small></div>
      </article>
      <details><summary>Detailed order records</summary>
      <p v-if="!state.orders.length" class="muted">No paper orders yet.</p>
      <div v-else class="table-scroll">
        <table aria-label="Paper orders">
          <thead><tr><th>ID</th><th>Submitted</th><th>Symbol</th><th>Action</th><th>Shares</th><th>Status</th><th>Fill price</th><th>Observation</th><th>Executed</th></tr></thead>
          <tbody>
            <tr v-for="item in visibleOrders" :key="item.id">
              <td>{{ item.id }} <strong v-if="item.origin && item.origin!=='Manual'">⚙ Auto</strong></td><td>{{ utc(item.submitted_at) }}</td><td>{{ item.symbol }}</td>
              <td>{{ item.action }} · {{ item.order_type }} <strong v-if="item.trigger_price">{{ priceLabel(item.trigger_price) }}</strong></td>
              <td>{{ item.quantity ?? '—' }}</td><td>{{ item.status }}<br v-if="item.reason">{{ item.reason }}</td>
              <td>{{ item.price ? money(item.price) : '—' }}</td>
              <td>{{ item.observation_id ?? '—' }}</td><td>{{ utc(item.executed_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      </details>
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

<style scoped>
.order-line { display:flex; justify-content:space-between; gap:12px; padding:14px 0; border-bottom:1px solid #84958a55; }
.order-line div:last-child { text-align:right; }
.order-line time, .return-rate { display:block; margin-top:5px; font-size:16px; font-weight:650; font-variant-numeric:tabular-nums; color:inherit; }
.order-line small { display:block; margin-top:5px; }
details { margin:14px 0; }
.pending-order { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px; padding:8px 0; }
</style>
