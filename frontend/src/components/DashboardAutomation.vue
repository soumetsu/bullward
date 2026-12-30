<script setup>
// Prompt 97: the Dashboard's view of paper automation. One row per run that is not stopped: its state, today's finished
// trades, results since it started, return beside SPY and the newest AI headline, with a link to its Performance page.
// Read-only; every number comes from the server's report cards (GET /api/performance/runs).
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AutomationBadge from './AutomationBadge.vue'
import { requestJson } from '../api'
import { routeHref } from '../routes'
import { dashboardRuns, money, percent, rMultiple, tone } from '../performance'

const props = defineProps({ profile: { type: Object, default: null } })
const runs = ref([])
const loaded = ref(false)
const failed = ref('')
const updatedAt = ref(null)
let ticket = 0, timer = null, controller = null

const active = computed(() => dashboardRuns(runs.value))
const performanceHref = routeHref('performance')
const automationHref = routeHref('automation')
const runHref = run => routeHref('performance', { run: run.id })
const badge = run => ({ state: run.state })
const updatedText = computed(() => updatedAt.value
  ? updatedAt.value.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' }) : '')

// One request at a time; a profile switch or unmount aborts it and fences out its answer.
function cancel() {
  ticket += 1
  controller?.abort()
  controller = null
}
async function load() {
  const id = props.profile?.id
  if (!id) return
  cancel()
  const mine = ticket
  const own = controller = new AbortController()
  try {
    // active=true: every run that is not stopped (one per portfolio), however many newer stopped runs exist.
    const data = await requestJson('/api/performance/runs?' + new URLSearchParams({ profile: id, active: 'true' }),
      { signal: own.signal })
    if (mine !== ticket) return
    runs.value = data.runs ?? []
    failed.value = ''
    updatedAt.value = new Date()
  } catch (cause) {
    if (mine === ticket && cause?.name !== 'AbortError') failed.value = cause.message
  } finally {
    if (mine === ticket) { loaded.value = true; controller = null }
  }
}
const visible = () => { if (!document.hidden) load() }

watch(() => props.profile?.id, () => {
  cancel()
  runs.value = []
  loaded.value = false
  failed.value = ''
  updatedAt.value = null
  load()
})
onMounted(() => {
  load()
  timer = setInterval(() => { if (!document.hidden) load() }, 60000)
  document.addEventListener('visibilitychange', visible)
})
onBeforeUnmount(() => {
  clearInterval(timer)
  document.removeEventListener('visibilitychange', visible)
  cancel()
})
</script>

<template>
  <section class="panel dash-auto" data-testid="dashboard-automation" aria-labelledby="dash-auto-heading">
    <div class="line">
      <h2 id="dash-auto-heading">Paper automation <small v-if="active.length">{{ active.length }} active</small></h2>
      <a class="primary-link" :href="performanceHref">Open Performance</a>
    </div>
    <p v-if="failed && runs.length" class="dash-auto-note dash-auto-stale" role="status">Refresh failed; showing results
      from {{ updatedText }}. Status may have changed since.</p>
    <p v-if="failed && !runs.length" class="dash-auto-note" role="status">Automation results are unavailable right now.</p>
    <p v-else-if="loaded && !active.length" class="dash-auto-note">No automation is running. Start one in
      <a :href="automationHref">Paper Trade automation</a>.</p>
    <div v-else-if="active.length" class="table-scroll">
      <table class="dash-auto-table">
        <thead><tr>
          <th scope="col" class="text">Strategy</th><th scope="col" class="text">Portfolio</th><th scope="col" class="text">Status</th>
          <th scope="col">Today</th><th scope="col">Net since start</th><th scope="col">Trades</th><th scope="col">Win rate</th>
          <th scope="col">Expectancy</th><th scope="col">Return / SPY</th>
        </tr></thead>
        <tbody>
          <template v-for="run in active" :key="run.id">
            <tr data-testid="dashboard-automation-run">
              <th scope="row" class="text"><a :href="runHref(run)">{{ run.label }}</a>
                <small>{{ run.interval }}{{ run.tier ? ' · ' + run.tier.replace('_', ' ') : '' }}</small></th>
              <td class="text">{{ run.portfolio_symbol }} {{ run.portfolio || '—' }}</td>
              <td class="text"><AutomationBadge :automation="badge(run)" strong /></td>
              <template v-if="run.card">
                <td :class="tone(run.today?.net_pnl)">{{ run.today ? money(run.today.net_pnl, true) : '—' }}
                  <small v-if="run.today">{{ run.today.trades }} closed</small></td>
                <td :class="tone(run.card.net_pnl)">{{ money(run.card.net_pnl, true) }}
                  <small v-if="run.sample">newest {{ run.sample.toLocaleString('en-US') }} trades</small></td>
                <td>{{ run.card.trades }}<small v-if="run.card.open"> +{{ run.card.open }} open</small></td>
                <td>{{ percent(run.card.win_rate, { rate: true, signed: false, places: 1 }) }}</td>
                <td :class="tone(run.card.expectancy_r)">{{ rMultiple(run.card.expectancy_r) }}</td>
              </template>
              <td v-else colspan="5" class="text">Large run: results are computed in the background.</td>
              <td><span :class="tone(run.days?.return_pct)">{{ percent(run.days?.return_pct) }}</span>
                <small> / {{ percent(run.days?.spy_return_pct) }}</small></td>
            </tr>
            <tr v-if="run.headline" class="dash-auto-headline">
              <td colspan="9"><span>AI · {{ run.headline.session }}</span> <q>{{ run.headline.text }}</q></td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
    <p v-if="active.length" class="dash-auto-note">Paper money. Today counts finished trades only; return compounds finished
      sessions. Figures are computed by the app; AI headlines are suggestions and change nothing.</p>
  </section>
</template>

<style>
.dash-auto .line { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.dash-auto h2 small { margin-left: 6px; font-size: .72rem; font-weight: 600; color: var(--term-text-muted, #52606d); }
.dash-auto-table { width: 100%; border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; }
.dash-auto-table th, .dash-auto-table td { padding: 6px 8px; border-bottom: 1px solid var(--term-border); text-align: right; white-space: nowrap; }
.dash-auto-table thead th { font-size: 10.5px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; color: var(--term-text-muted, #52606d); }
.dash-auto-table .text { text-align: left; }
.dash-auto-table tbody th a { font-weight: 650; }
.dash-auto-table small { display: block; font-size: 11px; font-weight: 500; color: var(--term-text-muted, #52606d); }
.dash-auto-table td > span + small { display: inline; }
.dash-auto-headline td { padding-top: 0; text-align: left; white-space: normal; color: var(--term-text-muted, #52606d); font-size: 12px; }
.dash-auto-headline span { font: 650 10.5px/1 var(--term-mono, monospace); letter-spacing: .04em; }
.dash-auto-stale { color: var(--term-warn, #8a5a00); }
.dash-auto-note { margin: 8px 0 0; font-size: 12px; color: var(--term-text-muted, #52606d); }
</style>
