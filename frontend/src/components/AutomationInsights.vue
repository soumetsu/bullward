<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { collectRunInsights, flattenCountdown, formatScore, riskLabel, signalTone } from '../automationOptions'

const props = defineProps({
  state: Object,
  symbols: { type: Array, default: () => [] },
})

const insights = computed(() => collectRunInsights(props.state, props.symbols))
const now = ref(Date.now())
const flattenTimes = computed(() => [...new Set([insights.value.flattenAt, ...insights.value.rows.map(r => r.flattenAt)].filter(Boolean))])
let clock = null
watch(() => flattenTimes.value.length, count => {
  clearInterval(clock)
  clock = count ? setInterval(() => { now.value = Date.now() }, 1000) : null
}, { immediate: true })
onBeforeUnmount(() => clearInterval(clock))

const runCountdown = computed(() => flattenCountdown(insights.value.flattenAt, now.value))
const overrides = computed(() => Object.entries(insights.value.riskOverrides))
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
const price = n => n == null ? '—' : usd.format(n)
</script>

<template>
  <div class="engine-insights" data-testid="automation-insights">
    <div class="run-chips">
      <span v-if="insights.strategy" class="chip">Strategy {{ insights.strategy }}</span>
      <span v-if="insights.ignoreNews !== null" class="chip" data-testid="run-ignore-news">{{ insights.ignoreNews ? 'Ignoring news' : 'News-aware' }}</span>
      <span v-if="insights.supervisor !== null" class="chip">AI supervisor {{ insights.supervisor ? 'on' : 'off' }}</span>
      <span v-if="overrides.length" class="chip" :title="overrides.map(([k, v]) => riskLabel(k) + ' = ' + v).join('\n')">{{ overrides.length }} risk override{{ overrides.length === 1 ? '' : 's' }}</span>
      <strong v-if="runCountdown" class="chip flatten" :class="{ urgent: runCountdown.urgent }" role="timer" data-testid="flatten-countdown">{{ runCountdown.label }}</strong>
    </div>
    <p v-if="!insights.hasEngineDetail">Engine signal, gate and exit detail appears here after the backend evaluates a completed candle.</p>
    <div v-else class="table-scroll">
      <table aria-label="Engine state by symbol">
        <thead><tr><th>Stock</th><th>Signal</th><th>Votes</th><th>Gates</th><th>Sizing</th><th>Exit plan</th></tr></thead>
        <tbody>
          <tr v-for="row in insights.rows" :key="row.symbol" :data-symbol="row.symbol">
            <td><strong>{{ row.symbol }}</strong></td>
            <td>
              <template v-if="row.signal">
                <strong :class="signalTone(row.signal.signal)">{{ row.signal.signal.toUpperCase() }}</strong>
                <small>Score {{ formatScore(row.signal.score) }}<template v-if="row.signal.regime"> · {{ row.signal.regime }}</template></small>
                <small v-if="!row.signal.ready">Warming up</small>
                <details v-if="row.signal.reasons.length"><summary>Reasons</summary><ul><li v-for="(r, i) in row.signal.reasons" :key="i">{{ r }}</li></ul></details>
              </template>
              <template v-else>—</template>
            </td>
            <td>
              <span v-for="vote in row.signal?.votes ?? []" :key="vote.name" class="vote" :class="signalTone(vote.signal)"
                    :title="vote.reason">{{ vote.name }} {{ vote.ready ? vote.signal : 'warming' }}<template v-if="vote.weight != null && vote.weight !== 1"> ×{{ vote.weight }}</template></span>
              <template v-if="!row.signal?.votes.length">—</template>
            </td>
            <td>
              <template v-if="row.gates">
                <strong :class="row.gates.ok ? 'positive-change' : 'negative-change'">{{ row.gates.ok ? 'Pass' : 'Blocked' }}</strong>
                <small v-for="(reason, i) in row.gates.reasons" :key="i" class="gate-reason"><code v-if="reason.code">{{ reason.code }}</code> {{ reason.message }}</small>
              </template>
              <template v-else>—</template>
            </td>
            <td>
              <template v-if="row.sizing">
                {{ row.sizing.riskQuantity ?? '—' }} qty<small>Max loss {{ price(row.sizing.maxLoss) }}</small>
              </template>
              <template v-else>—</template>
            </td>
            <td>
              <div v-for="p in row.positions" :key="p.symbol" class="exit-plan">
                <small v-if="p.symbol !== row.symbol" :title="p.symbol">{{ p.symbol }}<template v-if="p.quantity != null"> · {{ p.quantity }}</template></small>
                <template v-if="p.exitPlan">
                  Stop {{ price(p.exitPlan.stopLoss) }} · Target {{ price(p.exitPlan.takeProfit) }}
                  <small>Trail {{ price(p.exitPlan.trailDistance) }}<template v-if="p.exitPlan.timeCutoff"> · Cutoff {{ p.exitPlan.timeCutoff }}</template><template v-if="p.exitPlan.zeroDte"> · 0DTE</template></small>
                </template>
                <small v-if="p.sizing">Risk qty {{ p.sizing.riskQuantity ?? '—' }} · Max loss {{ price(p.sizing.maxLoss) }}</small>
                <small v-if="p.flattenAt && p.flattenAt !== insights.flattenAt" :class="{ 'negative-change': flattenCountdown(p.flattenAt, now)?.urgent }">{{ flattenCountdown(p.flattenAt, now)?.label }}</small>
              </div>
              <small v-if="row.flattenAt && !row.positions.length && row.flattenAt !== insights.flattenAt">{{ flattenCountdown(row.flattenAt, now)?.label }}</small>
              <template v-if="!row.positions.length && !(row.flattenAt && row.flattenAt !== insights.flattenAt)">—</template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <small>Read-only view of the backend engine. Signals, gates, sizing, exits and the 0DTE flatten run server-side. Vote weights appear only when they differ from 1.</small>
  </div>
</template>

<style scoped>
.engine-insights { margin-top:12px; }
.run-chips { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:10px; }
.chip { font-size:12px; padding:4px 9px; border:1px solid #c9d6cd; border-radius:999px; }
.chip.flatten { font-weight:700; font-variant-numeric:tabular-nums; }
.chip.flatten.urgent { border-color:#b91c1c; color:#b91c1c; }
td { vertical-align:top; text-align:left; white-space:normal; min-width:90px; }
th { text-align:left; }
td small { display:block; margin-top:3px; }
.vote { display:inline-block; font-size:11px; margin:0 6px 4px 0; padding:2px 6px; border:1px solid #d3ded5; border-radius:4px; white-space:nowrap; }
.gate-reason code { font-size:11px; }
.exit-plan + .exit-plan { margin-top:8px; padding-top:8px; border-top:1px dashed #d3ded5; }
details ul { margin:4px 0 0; padding-left:18px; font-size:12px; }
</style>
