<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import CandleChart from './CandleChart.vue'

const props = defineProps({ token: { type: String, default: '' } })
const emit = defineEmits(['connected', 'exit'])
const state = ref(null)
const activeToken = ref(props.token)
const pending = ref(false)
const closing = ref(false)
const expired = ref(false)
const error = ref('')
const hovered = ref(null)
const pinned = ref(null)
const showAverages = ref(true)
const chosen = ref(['SPY'])
const shares = ref(1)
const exitButton = ref(null)
let poll
let request
let disposed = false

const bars = computed(() => state.value?.bars ?? [])
const currentBar = computed(() =>
  bars.value.find(bar => bar.timestamp === (pinned.value || hovered.value)) ?? bars.value.at(-1))
const indicators = computed(() => ({
  crossovers: [],
  series: showAverages.value ? [5, 20].map((window, index) => ({
    id: index === 0 ? 'short' : 'long',
    type: 'sma',
    points: bars.value.slice(window - 1).map(({ timestamp }, point) => ({
      timestamp,
      value: bars.value.slice(point, point + window).reduce((sum, bar) => sum + bar.close, 0) / window,
    })),
  })) : [],
}))
const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
const price = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 })
const number = new Intl.NumberFormat('en-US')

async function demoRequest(path, { method = 'GET', body, signal } = {}) {
  const response = await fetch('/api/demo/' + path, {
    method, body: body && JSON.stringify(body), credentials: 'omit', cache: 'no-store', signal,
    headers: {
      ...(activeToken.value ? { 'X-Demo-Session': activeToken.value } : {}),
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
  })
  if (response.status === 204) return null
  const result = await response.json()
  if (!response.ok) {
    if (response.status === 404 && activeToken.value) expired.value = true
    throw new Error(typeof result.detail === 'string' ? result.detail : 'Demo request could not be completed.')
  }
  return result
}

function adopt(next) {
  if (next.token) {
    activeToken.value = next.token
    emit('connected', next.token)
  }
  if (state.value?.symbol !== next.symbol || next.date < state.value?.date) {
    hovered.value = pinned.value = null
  }
  state.value = next
}

function planPoll() {
  if (!disposed && !closing.value && !expired.value && state.value?.playing) {
    poll = setTimeout(() => load('session?symbol=' + state.value.symbol, {}, true), 550)
  }
}

async function load(path, options, background = false) {
  clearTimeout(poll)
  request?.abort()
  const controller = new AbortController()
  request = controller
  if (!background) pending.value = true
  try {
    const next = await demoRequest(path, { ...options, signal: controller.signal })
    if (request === controller) {
      error.value = ''
      adopt(next)
    }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause.message
  } finally {
    if (request === controller) {
      request = null
      pending.value = false
      planPoll()
    }
  }
}

async function start() {
  if (expired.value) {
    activeToken.value = ''
    expired.value = false
    state.value = null
  }
  await load('session', { method: activeToken.value ? 'GET' : 'POST' })
  if (state.value?.automation_symbols.length) chosen.value = [...state.value.automation_symbols]
}

function command(action, fields = {}) {
  return load('command', { method: 'POST', body: { action, symbol: state.value.symbol, ...fields } })
}

async function leave() {
  closing.value = true
  clearTimeout(poll)
  request?.abort()
  try {
    if (activeToken.value) await demoRequest('session', { method: 'DELETE', signal: AbortSignal.timeout(2000) })
  } catch {
    // Connection loss cannot trap the visitor in Demo. The server expires abandoned sessions.
  } finally {
    emit('exit')
  }
}

onMounted(async () => {
  document.documentElement.dataset.theme = localStorage.getItem('bullward-theme') === 'dark' ? 'dark' : 'light'
  await nextTick()
  exitButton.value?.focus({ preventScroll: true })
  start()
})
onBeforeUnmount(() => {
  disposed = true
  clearTimeout(poll)
  request?.abort()
})
</script>

<template>
  <header class="app-header demo-header">
    <div class="header-start">
      <span class="brand-mark" aria-hidden="true">I↗</span>
      <strong>Bullward</strong>
      <span class="demo-badge">Demo mode</span>
    </div>
    <button ref="exitButton" type="button" :disabled="closing" @click="leave">Exit demo</button>
  </header>
  <main class="demo-desk">
    <div class="page-heading">
      <div>
        <h1>Historical replay</h1>
        <p class="intro">Practice with historical market data and a simulated portfolio.</p>
      </div>
      <div v-if="state && !expired" class="demo-clock">
        <small>Replay date</small>
        <strong>{{ state.date }}</strong>
        <span>{{ state.finished ? 'Complete' : state.playing ? 'Playing' : 'Paused' }}</span>
      </div>
    </div>
    <p v-if="error" class="notice" role="alert">{{ error }}</p>
    <template v-if="state && !expired">
      <div class="demo-grid">
        <section class="panel demo-chart" aria-labelledby="demo-chart-title">
          <div class="panel-heading demo-toolbar">
            <div class="demo-controls">
              <label>Chart ticker
                <select :value="state.symbol" :disabled="pending || closing" @change="load('session?symbol=' + $event.target.value)">
                  <option v-for="ticker in state.symbols" :key="ticker">{{ ticker }}</option>
                </select>
              </label>
              <span class="interval">Daily</span>
              <label class="demo-check"><input v-model="showAverages" type="checkbox"> SMA 5 / 20</label>
            </div>
            <div class="demo-controls">
              <button type="button" class="demo-action" :disabled="pending || closing || state.finished" @click="command(state.playing ? 'pause' : 'play')">{{ state.playing ? 'Pause' : 'Play replay' }}</button>
              <button type="button" :disabled="pending || closing || state.playing || state.finished" @click="command('step')">Next day</button>
              <button type="button" :disabled="pending || closing" @click="command('reset')">Reset demo</button>
            </div>
          </div>
          <div class="demo-tape">
            <h2 id="demo-chart-title">{{ state.symbol }} · {{ currentBar.timestamp.slice(0, 10) }}</h2>
            <span>O {{ price.format(currentBar.open) }}</span>
            <span>H {{ price.format(currentBar.high) }}</span>
            <span>L {{ price.format(currentBar.low) }}</span>
            <span>C {{ price.format(currentBar.close) }}</span>
            <span>Vol {{ number.format(currentBar.volume) }}</span>
          </div>
          <CandleChart :key="state.symbol" :rows="bars" :indicators="indicators" :selected="pinned || ''"
            :lookback="50" @hover="hovered = $event" @select="pinned = $event" />
          <footer class="chart-footer">
            <span>{{ state.first_date }} to {{ state.last_date }} · {{ state.provenance.adjustment }}</span>
            <a :href="state.provenance.url" target="_blank" rel="noreferrer">{{ state.provenance.name }}</a>
          </footer>
        </section>

        <aside class="demo-sidebar">
          <section class="panel demo-panel" aria-labelledby="demo-account">
            <h2 id="demo-account">Demo portfolio</h2>
            <dl>
              <div><dt>Equity</dt><dd>{{ money.format(state.equity) }}</dd></div>
              <div><dt>Buying power</dt><dd>{{ money.format(state.cash) }}</dd></div>
              <div><dt>Total P&amp;L</dt><dd>{{ money.format(state.equity - state.starting_cash) }}</dd></div>
            </dl>
          </section>
          <section class="panel demo-panel" aria-labelledby="demo-order">
            <h2 id="demo-order">Simulated order · {{ state.symbol }}</h2>
            <p>{{ state.playing ? 'Pause replay to place an order.' : 'Market fills use the replay close with a 5 bps price adjustment.' }}</p>
            <label>Shares <input v-model.number="shares" type="number" min="1" max="10000" step="1"></label>
            <div class="demo-controls">
              <button type="button" class="demo-action" :disabled="pending || closing || state.playing || !Number.isInteger(shares) || shares < 1 || shares > 10000" @click="command('buy', { shares })">Simulate buy</button>
              <button type="button" :disabled="pending || closing || state.playing || !Number.isInteger(shares) || shares < 1 || shares > 10000" @click="command('sell', { shares })">Simulate sell</button>
            </div>
          </section>
          <section class="panel demo-panel" aria-labelledby="demo-automation">
            <h2 id="demo-automation">Replay automation</h2>
            <p>Daily SMA 5 / 20 signals. Entries fill at the next open. Positions use ATR sizing, stops and targets.</p>
            <p role="status">{{ state.finished ? 'Replay complete' : state.automation_symbols.length ? 'Enabled · ' + state.automation_symbols.join(', ') : state.positions.some(item => item.source === 'Automation') ? 'Entries off · Protective exits active' : 'Automation off' }}</p>
            <fieldset :disabled="pending || closing || !!state.automation_symbols.length || state.finished" class="demo-symbols">
              <legend>Automation tickers</legend>
              <label v-for="ticker in state.symbols" :key="ticker" class="demo-check"><input v-model="chosen" type="checkbox" :value="ticker"> {{ ticker }}</label>
            </fieldset>
            <button v-if="state.automation_symbols.length && !state.finished" type="button" :disabled="pending || closing" @click="command('stop_automation')">Stop automation</button>
            <button v-else type="button" class="demo-action" :disabled="pending || closing || !chosen.length || state.finished" @click="command('start_automation', { symbols: chosen })">Start demo automation</button>
          </section>
        </aside>
      </div>

      <div class="demo-ledger">
        <section class="panel demo-panel" aria-labelledby="demo-positions">
          <h2 id="demo-positions">Open positions</h2>
          <p v-if="!state.positions.length">No open demo positions.</p>
          <div v-else class="demo-table">
            <table>
              <thead><tr><th scope="col">Ticker</th><th scope="col">Source</th><th scope="col">Shares</th><th scope="col">Value</th></tr></thead>
              <tbody><tr v-for="item in state.positions" :key="item.symbol + item.source"><td>{{ item.symbol }}</td><td>{{ item.source }}</td><td>{{ item.shares }}</td><td>{{ money.format(item.market_value) }}</td></tr></tbody>
            </table>
          </div>
        </section>
        <section class="panel demo-panel" aria-labelledby="demo-fills">
          <h2 id="demo-fills">Recent simulated fills</h2>
          <p v-if="!state.fills.length">No simulated fills yet.</p>
          <div v-else class="demo-table">
            <table>
              <thead><tr><th scope="col">Date</th><th scope="col">Ticker</th><th scope="col">Side</th><th scope="col">Shares</th><th scope="col">Price</th><th scope="col">Reason</th></tr></thead>
              <tbody><tr v-for="fill in state.fills" :key="fill.id"><td>{{ fill.date }}</td><td>{{ fill.symbol }}</td><td>{{ fill.side }}</td><td>{{ fill.shares }}</td><td>${{ price.format(fill.price) }}</td><td>{{ fill.reason }}</td></tr></tbody>
            </table>
          </div>
        </section>
      </div>
    </template>
    <p v-else-if="pending" role="status">Loading historical replay…</p>
    <button v-else-if="!closing" type="button" class="demo-action" @click="start">{{ expired ? 'Start a new demo' : 'Retry loading demo' }}</button>
  </main>
</template>

<style scoped>
.demo-header { gap: 10px; }
.demo-header .header-start { flex-wrap: wrap; gap: 6px; }
.demo-header button { flex: none; }
.demo-desk { padding-top: 25px; }
.demo-badge, .demo-desk .demo-action { background: #ffdfa4; color: #513600; border: 1px solid #e1b967; }
.demo-badge { border-radius: 5px; padding: 4px 7px; font-size: 12px; font-weight: 750; white-space: nowrap; }
.demo-desk .demo-action:hover:enabled { background: #ffe9be; color: #513600; }
.demo-desk button:disabled { opacity: .55; cursor: default; }
.demo-clock { display: grid; grid-template-columns: auto auto; gap: 4px 10px; align-items: center; font-variant-numeric: tabular-nums; }
.demo-clock small { grid-column: span 2; }
.demo-clock span { font-size: 12px; }
.demo-grid, .demo-ledger { display: grid; gap: 15px; }
.demo-grid { grid-template-columns: minmax(0, 1fr) minmax(280px, 325px); align-items: start; }
.demo-ledger { grid-template-columns: 1fr 1fr; margin-top: 15px; }
.demo-sidebar { display: grid; gap: 12px; }
.demo-panel { padding: 14px; display: grid; gap: 10px; }
.demo-panel p { margin: 0; font-size: 13px; }
.demo-panel dl { display: flex; flex-wrap: wrap; gap: 8px 14px; margin: 0; }
.demo-panel dl dd { font-size: 16px; }
.demo-panel dl dt { margin-bottom: 3px; }
.demo-panel label, .demo-toolbar label { font-size: 12px; }
.demo-panel input[type="number"] { width: 7em; padding: 6px; margin-left: 5px; }
.demo-toolbar, .demo-controls, .demo-tape, .chart-footer { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.demo-toolbar { padding: 12px; justify-content: space-between; }
.demo-toolbar select { width: auto; margin-left: 4px; }
.demo-tape { padding: 0 12px 10px; font-size: 12px; font-variant-numeric: tabular-nums; }
.demo-tape h2 { margin-right: 5px; }
.demo-check { display: inline-flex; align-items: center; gap: 4px; }
.demo-symbols { margin: 0; padding: 4px 8px 8px; border: 1px solid #87958c; border-radius: 6px; display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px; }
.demo-symbols legend { font-size: 12px; }
.demo-table { overflow-x: auto; }
.demo-table th, .demo-table td { white-space: nowrap; padding: 5px 8px; text-align: left; }
@media (max-width: 950px) {
  .demo-grid, .demo-ledger { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 560px) {
  .demo-desk, .demo-header { padding-left: 12px; padding-right: 12px; }
  .demo-desk .page-heading { align-items: flex-start; flex-direction: column; gap: 10px; margin-bottom: 14px; }
  .demo-header .brand-mark { display: none; }
}
</style>
