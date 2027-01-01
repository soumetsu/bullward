<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { routeHref } from '../routes'
import { ACTIVE_VARIANTS, formatMoney, formatPct, points, toneOf } from '../simLab'

const props = defineProps({ profile: { type: Object, required: true }, expanded: Boolean })
defineEmits(['inspect'])
const scenarios = { screen: 'Main comparison', early: 'Earlier years', small: '$5,000', large: '$100,000',
  friction: 'Double friction', delay: 'Delayed entries', without_metals: 'Exclude metals' }
const scene = ref('screen')
const data = ref(null)
const error = ref('')
const opened = ref(props.expanded)
const rows = computed(() => data.value?.history.filter(r => r.scenario === scene.value) || [])
const books = computed(() => data.value?.arena.books || [])
const progress = computed(() => books.value.length ? Math.min(data.value.arena.valid_sessions ?? 0, ...books.value.map(b => b.benchmark.sessions || 0)) : 0)
const gaps = computed(() => Object.entries(data.value?.arena.incomplete_sessions || {}))
const ready = computed(() => books.value.filter(b => b.review.ready_for_human_review))
let controller, timer
async function load() {
  clearTimeout(timer)
  controller?.abort()
  const request = new AbortController()
  controller = request
  try {
    const value = await requestJson('/api/spy/overview?profile_id=' + encodeURIComponent(props.profile.id), {signal:request.signal})
    if (!request.signal.aborted) {
      data.value = value
      error.value = ''
    }
  } catch (e) {
    if (!request.signal.aborted) error.value = e.message
  } finally {
    if (!request.signal.aborted) timer = setTimeout(load, 120000)
  }
}
watch(() => props.profile.id, () => { data.value = null; load() })
onMounted(load)
onBeforeUnmount(() => { clearTimeout(timer); controller?.abort() })
function failed(row) {
  return Object.entries(row.checks).filter(([,ok]) => !ok).map(([key]) => key.replaceAll('_',' ')).join(' · ')
}
</script>
<template>
  <section v-if="expanded || data?.history.length || books.length" class="panel comparison" data-testid="spy-comparison">
    <header>
      <button class="reveal" type="button" :aria-expanded="opened" @click="opened=!opened">
        <span class="arrow">{{ opened ? '▾' : '▸' }}</span> Beat SPY <span>· Multi-Sleeve</span>
      </button>
      <span v-if="error" role="alert">{{ error }}</span>
      <span v-else-if="!data">Loading comparisons…</span>
      <span v-else-if="books.length">Shadow Arena · {{ data.arena.status }} · {{ progress }} matched sessions</span>
      <span v-else>Shadow Arena · No active comparison</span>
      <button v-if="expanded" type="button" @click="load">Refresh</button>
      <a v-else :href="routeHref('lab')">Open Lab →</a>
    </header>
    <div v-if="opened && data" class="body">
      <div class="targets">
        <div><b>+1 pp</b>Annual lead after costs</div>
        <div><b>70%</b>Rolling 3-year wins</div>
        <div><b>≤ 20%</b>Drawdown no worse than SPY</div>
        <div><b>{{ Math.min(126,progress) }} / 126</b>Forward sessions for review</div>
      </div>
      <div class="line">
        <h3>Historical research · {{ data.history.length }} / {{ data.expected_trials }} completed</h3>
        <select v-model="scene" aria-label="Research scenario">
          <option v-for="(label, key) in scenarios" :value="key" :key="key">{{ label }}</option>
        </select>
      </div>
      <template v-if="rows.length">
        <p>{{ rows[0].benchmark.start_date }} – {{ rows[0].benchmark.end_date }} · {{ formatMoney(rows[0].starting_equity) }} starting capital · SPY with distributions</p>
        <div class="scroll">
          <table>
            <thead><tr><th>Strategy</th><th>Return</th><th>SPY</th><th>Annualized</th><th>Annual lead</th><th>3-year wins</th><th>Drawdown</th><th>Trading costs</th><th>Evidence</th></tr></thead>
            <tbody><tr v-for="r in rows" :key="r.variant">
              <td><button v-if="expanded" type="button" :title="ACTIVE_VARIANTS[r.variant]" @click="$emit('inspect',r.experiment_id)">{{ r.variant }} ↘</button><b v-else>{{ r.variant }}</b></td>
              <td>{{ formatPct(r.benchmark.return_pct) }}</td><td>{{ formatPct(r.benchmark.spy_return_pct) }}</td>
              <td>{{ formatPct(r.benchmark.cagr_pct) }}</td>
              <td :class="toneOf(r.benchmark.excess_cagr_pp)">{{ points(r.benchmark.excess_cagr_pp) }}</td>
              <td>{{ r.benchmark.rolling_win_pct == null ? '—' : r.benchmark.rolling_win_pct.toFixed(1) + '%' }}</td>
              <td>{{ formatPct(-r.benchmark.drawdown_pct) }}</td><td>{{ formatMoney(r.costs) }}</td>
              <td>{{ !r.current_code ? 'Previous version' : r.benchmark.blockers.length ? 'Coverage gaps' : r.benchmark.status.replaceAll('_',' ') }}</td>
            </tr></tbody>
          </table>
        </div>
        <details>
          <summary>Strategy definitions and failed checks</summary>
          <p v-for="r in rows" :key="r.variant"><b>{{ ACTIVE_VARIANTS[r.variant] }}</b> · {{ failed(r) || 'Strategy screen cleared' }}
            <br v-if="r.benchmark.blockers.length">{{ r.benchmark.blockers.slice(0,2).join(' · ') }}</p>
        </details>
      </template>
      <p v-else>No completed trials in this scenario.</p>
      <div v-if="books.length" class="arena">
        <div class="line"><h3>Forward comparison · Attempt {{ data.arena.attempts }}</h3><span>Virtual books · Orders disabled</span></div>
        <p v-if="data.arena.health">Feed and coverage · {{ data.arena.health }} {{ data.arena.detail }}</p>
        <p v-if="data.arena.limitation">{{ data.arena.limitation }}</p>
        <details v-if="gaps.length" data-testid="incomplete-sessions">
          <summary>Incomplete sessions · {{ gaps.length }} of {{ data.arena.allowed_incomplete }} allowed. Not counted, but part of the returns.</summary>
          <p v-for="[day, reasons] in gaps" :key="day"><b>{{ day }}</b> · {{ reasons.join(' ') }}</p>
        </details>
        <progress :value="Math.min(progress,126)" max="126" aria-label="Matched forward sessions"></progress>
        <p v-if="!data.arena.current_code">Comparison stopped or strategy changed. These results cannot qualify the current version.</p>
        <p v-if="progress < 20">First assessment at 20 matched sessions. Review starts at 126 sessions and repeats every 63 sessions. All performance checks must pass.</p>
        <p v-else>{{ ready.length ? ready.map(b=>b.variant).join(', ') + ' eligible for human review.' : 'No challenger has passed all checks.' }}</p>
        <div class="forward" v-for="b in books" :key="b.variant"><b>{{ b.variant }}</b>
          <span>Return {{ formatPct(b.benchmark.return_pct) }}</span>
          <span>SPY {{ formatPct(b.benchmark.spy_return_pct) }}</span>
          <span>Drawdown {{ formatPct(-b.benchmark.drawdown_pct) }}</span>
          <span>{{ b.benchmark.blockers?.[0] }}</span>
        </div>
      </div>
    </div>
  </section>
</template>
<style scoped>
.comparison { margin:0 0 12px; font-variant-numeric:tabular-nums; font-size:13px; min-width:0 }
header,.line,.forward { display:flex; align-items:center; flex-wrap:wrap; gap:10px 18px; justify-content:space-between }
header { padding:12px 16px; color:var(--term-text-muted) }
header a { color:var(--term-accent) }
button.reveal { border:0; background:none; padding:4px 0; font-size:16px; color:var(--term-text) }
.reveal span { color:var(--term-text-muted); font-weight:400 }
.reveal .arrow { color:var(--term-accent) }
.body { padding:0 18px 15px }
.targets { display:grid; grid-template-columns:repeat(auto-fit,minmax(144px,1fr)); gap:12px; padding:16px; border-radius:7px; background:var(--term-surface-alt); font-size:12px; color:var(--term-text-muted); margin-bottom:16px }
.targets b { display:block; font-size:21px; margin-bottom:4px; color:var(--term-text) }
p,.forward,summary { font-size:12px; color:var(--term-text-muted); line-height:1.6; overflow-wrap:anywhere }
.forward b { min-width:65px; color:var(--term-text) }
.forward { justify-content:flex-start }
h3 { font-size:14px; margin:0 }
.scroll { overflow-x:auto }
table { width:100%; border-collapse:collapse }
td,th { padding:7px 9px; text-align:right; white-space:nowrap; font-size:12px; border-bottom:1px solid var(--term-border) }
td:first-child,th:first-child,td:last-child,th:last-child { text-align:left }
td button { padding:4px 9px; min-width:50px; color:var(--term-accent) }
summary { cursor:pointer; margin:10px 0 }
.arena { border-top:1px solid var(--term-border); margin-top:10px; padding-top:12px }
progress { width:100%; height:8px; accent-color:var(--term-accent) }
</style>
