<script setup>
import { onMounted, ref, shallowRef } from 'vue'
import { postJson, requestJson } from '../api'

const recordings = ref([])
const recording = ref(null)
const start = ref('')
const end = ref('')
const short = ref(2)
const long = ref(3)
const busy = ref(false)
const error = ref('')
const result = shallowRef(null)
const money = value => Number(value).toLocaleString('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 })
const utc = value => value?.slice(0, 23).replace('T', ' ') ?? '—'
function dates() {
  start.value = recording.value.first_receipt.slice(0, 10)
  end.value = recording.value.last_receipt.slice(0, 10)
}
onMounted(async () => {
  try {
    recordings.value = (await requestJson('/api/replay/symbols')).symbols
    recording.value = recordings.value[0]
    if (recording.value) dates()
    else error.value = 'Record a session before running a backtest.'
  } catch (cause) { error.value = cause.message }
})
async function run() {
  error.value = ''
  result.value = null
  if (start.value > end.value || short.value >= long.value) {
    error.value = 'Check the dates and use a shorter first SMA window.'
    return
  }
  busy.value = true
  try {
    const until = new Date(end.value + 'T00:00:00Z')
    until.setUTCDate(until.getUTCDate() + 1)
    result.value = await postJson('/api/backtest', {
      symbol: recording.value.symbol, source: recording.value.source,
      start: start.value + 'T00:00:00Z', end: until.toISOString(), short: short.value, long: long.value,
    })
  } catch (cause) { error.value = cause.message }
  finally { busy.value = false }
}
</script>

<template>
  <div class="page-heading"><div><p class="eyebrow">HISTORICAL SIMULATION</p><h1>SMA crossover backtest</h1></div></div>
  <section class="panel tool-panel">
    <form v-if="recording" class="tool-form" @submit.prevent="run" @input="result = null">
      <label>Recording<select v-model="recording" :disabled="busy" @change="dates">
        <option v-for="r in recordings" :key="r.symbol + r.source" :value="r">{{ r.symbol }} · {{ r.label }}</option>
      </select></label>
      <label>Start (UTC)<input v-model="start" type="date" required :disabled="busy"></label>
      <label>Through (UTC)<input v-model="end" type="date" required :disabled="busy"></label>
      <label>Short SMA<input v-model.number="short" type="number" min="1" required :disabled="busy"></label>
      <label>Long SMA<input v-model.number="long" type="number" min="2" required :disabled="busy"></label>
      <button class="primary-action" :disabled="busy">{{ busy ? 'Running…' : 'Run backtest' }}</button>
    </form>
    <p>Start with $1,000 in a separate simulation. Buy one share on an upward crossover when flat. Sell on a downward crossover when holding. Only completed one-minute candles count.</p>
    <p class="muted">Orders use the first eligible later receipt in the session. No AI, fees, spread or slippage. Open shares keep their last observed value. Your portfolios stay unchanged.</p>
    <p v-if="error" role="alert">{{ error }}</p>
  </section>
  <section v-if="result" class="panel tool-panel backtest-result" aria-live="polite">
    <h2>{{ result.symbol }} · SMA {{ result.short }} / {{ result.long }}</h2>
    <p>{{ result.receipts.toLocaleString() }} receipts · {{ result.candles.length }} completed candles · {{ result.signals.length }} crossovers · {{ result.orders }} orders · {{ result.fills }} fills</p>
    <dl class="paper-balances">
      <div v-for="(value, label) in {
        'Ending equity': money(result.equity), 'Return': Number(result.return_percent).toFixed(4) + '%',
        Cash: money(result.cash), Shares: result.shares, 'Realized P&L': money(result.realized),
        'Unrealized P&L': money(result.unrealized), 'Total P&L': money(result.profit),
      }" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div>
    </dl>
    <p class="muted">Last mark {{ money(result.mark) }} at {{ utc(result.mark_time) }} UTC · {{ result.source }} through receipt #{{ result.through_id }} · {{ result.ignored }} excluded receipts</p>
    <p>This run shows how the rule behaved on these recorded prices. Gaps, late data, execution costs and a different period can change the result. It cannot establish future profitability.</p>
    <h3>Signals and trades · UTC</h3>
    <p v-if="!result.signals.length">No crossover after warm-up. Try a longer recording or shorter windows.</p>
    <div v-else class="table-scroll">
      <table aria-label="Backtest trades">
        <thead><tr><th>Decision time</th><th>Cross</th><th>Order</th><th>Outcome</th><th>Fill time</th><th>Cash</th><th>Shares</th><th>Realized P&amp;L</th></tr></thead>
        <tbody><tr v-for="s in result.signals" :key="s.minute">
          <td>{{ utc(s.decided_at) }}</td><td>{{ s.crossover }}</td><td>{{ s.side ? s.side + ' 1' : '—' }}</td>
          <td>{{ s.status }} {{ s.fill_price ? 'at ' + money(s.fill_price) : s.reason }}</td><td>{{ utc(s.filled_at) }}</td>
          <td>{{ s.cash != null ? money(s.cash) : '—' }}</td><td>{{ s.shares ?? '—' }}</td><td>{{ s.realized != null ? money(s.realized) : '—' }}</td>
        </tr></tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
input[type=number] { width: 6rem; }
.table-scroll { max-height: 30rem; }
.backtest-result dd { font-size: 1.25rem; }
</style>
